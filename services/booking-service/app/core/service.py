from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.db.models import BookingTable, Reservation
from app.infrastructure import gateway
from app.infrastructure.repositories import BookingRepository

log = logging.getLogger(__name__)

RESERVATION_STATUSES = frozenset(
    {"confirmed", "seated", "completed", "no_show", "cancelled"}
)
ACTIVE_STATUSES = frozenset({"confirmed", "seated"})
STATUS_ALIASES = {
    "confirmed": "confirmed",
    "seated": "seated",
    "completed": "completed",
    "no_show": "no_show",
    "noshow": "no_show",
    "no-show": "no_show",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}
NUMERIC_STATUSES = {
    0: "confirmed",
    1: "seated",
    2: "completed",
    3: "no_show",
    4: "cancelled",
}
ALLOWED_TRANSITIONS = {
    ("confirmed", "seated"),
    ("seated", "completed"),
    ("confirmed", "no_show"),
}


def now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def normalize_status(value: Any) -> str:
    """Translate local ``ReservationStatus`` names to cloud statuses.

    The local application serializes enums as strings (``Confirmed``,
    ``NoShow`` ...); accept those names, snake_case and numeric enum values.
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return NUMERIC_STATUSES.get(value, "")
    key = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return STATUS_ALIASES.get(key, key)


def _request_hash(
    point_id: str,
    table_number: str,
    starts_at: datetime,
    duration_minutes: int,
    guest_name: str | None,
    guest_count: int | None,
    phone: str | None,
    notes: str | None,
) -> str:
    canonical = {
        "point_id": point_id,
        "table_number": table_number,
        "starts_at": iso(as_utc(starts_at)),
        "duration_minutes": duration_minutes,
        "guest_name": guest_name,
        "guest_count": guest_count,
        "phone": phone,
        "notes": notes,
    }
    raw = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def serialize_table(table: BookingTable) -> dict[str, Any]:
    return {
        "id": str(table.id),
        "point_id": table.point_id,
        "table_number": table.number,
        "capacity": table.capacity,
        "created_at": iso(table.created_at),
        "updated_at": iso(table.updated_at),
    }


def serialize_reservation(
    reservation: Reservation,
    table: BookingTable,
) -> dict[str, Any]:
    return {
        "id": str(reservation.id),
        "point_id": reservation.point_id,
        "restaurant_table_id": str(reservation.table_id),
        "table_number": table.number,
        "table_capacity": table.capacity,
        "starts_at": iso(reservation.starts_at),
        "ends_at": iso(reservation.ends_at),
        "duration_minutes": reservation.duration_minutes,
        "status": reservation.status,
        "guest_id": reservation.guest_id,
        "guest_name": reservation.guest_name,
        "guest_count": reservation.guest_count,
        "phone": reservation.phone,
        "notes": reservation.notes,
        "operation_id": str(reservation.operation_id),
        "point_reservation_id": getattr(reservation, "point_reservation_id", None),
        "created_at": iso(reservation.created_at),
        "updated_at": iso(reservation.updated_at),
        "ended_at": iso(reservation.ended_at),
        "cancel_reason": reservation.cancel_reason,
    }


def _occupancy(active: Reservation | None) -> str:
    if active is None:
        return "free"
    return "seated" if active.status == "seated" else "reserved"


class BookingService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = BookingRepository(session)

    async def sync_tables(
        self,
        point_id: str,
        items: Sequence[Any],
    ) -> dict[str, Any]:
        """Upsert the tables of a point (master data sync).

        Items may carry the local ``RestaurantTableId`` (``id``); otherwise a
        UUID is generated. Existing reservations keep referencing the same
        table row, so renaming or changing capacity never breaks them.
        """
        seen_numbers: set[str] = set()
        pending: list[tuple[str, int, UUID | None]] = []
        for item in items:
            number = str(getattr(item, "number", "") or "").strip()
            capacity = int(getattr(item, "capacity", 0) or 0)
            if not number or len(number) > 16:
                raise ApiError(
                    400,
                    "invalid_body",
                    "Table number must contain 1..16 characters",
                )
            if capacity <= 0:
                raise ApiError(400, "invalid_body", "Table capacity must be > 0")
            if number in seen_numbers:
                raise ApiError(
                    400,
                    "invalid_body",
                    f"Duplicate table number: {number}",
                )
            seen_numbers.add(number)
            table_id = getattr(item, "id", None)
            pending.append((number, capacity, table_id))

        async with self._session.begin():
            existing_tables = list(await self._repository.list_tables(point_id))
            by_number = {table.number: table for table in existing_tables}
            by_id = {table.id: table for table in existing_tables}
            current = now()
            result_tables: list[BookingTable] = []
            for number, capacity, table_id in pending:
                table: BookingTable | None = None
                if table_id is not None:
                    table = by_id.get(table_id)
                    if table is None:
                        other = await self._repository.get_table_by_id(table_id)
                        if other is not None:
                            raise ApiError(
                                409,
                                "table_conflict",
                                "Table id belongs to another point",
                            )
                if table is None:
                    table = by_number.get(number)
                if table is None:
                    table = BookingTable(
                        id=table_id or uuid4(),
                        point_id=point_id,
                        number=number,
                        capacity=capacity,
                        created_at=current,
                        updated_at=current,
                    )
                    self._repository.add_table(table)
                    by_id[table.id] = table
                    by_number[number] = table
                else:
                    conflict = by_number.get(number)
                    if conflict is not None and conflict.id != table.id:
                        raise ApiError(
                            409,
                            "table_conflict",
                            f"Table number {number} is already used",
                        )
                    if table.number != number:
                        by_number.pop(table.number, None)
                    table.number = number
                    table.capacity = capacity
                    table.updated_at = current
                    by_number[number] = table
                result_tables.append(table)
            await self._session.flush()

        return {
            "tables": [
                serialize_table(table)
                for table in sorted(result_tables, key=lambda table: table.number)
            ]
        }

    async def list_tables(
        self,
        point_id: str,
        at: datetime | None,
    ) -> list[dict[str, Any]]:
        moment = as_utc(at) or now()
        tables = await self._repository.list_tables(point_id)
        result: list[dict[str, Any]] = []
        for table in tables:
            active = await self._repository.find_active(table.id, moment)
            result.append(
                {
                    "table_number": table.number,
                    "capacity": table.capacity,
                    "occupancy": _occupancy(active),
                    "active_reservation": (
                        serialize_reservation(active, table)
                        if active is not None
                        else None
                    ),
                }
            )
        return result

    async def get_table_by_number(
        self,
        point_id: str,
        table_number: str,
    ) -> BookingTable:
        table = await self._repository.get_table_by_number(
            point_id, table_number
        )
        if table is None:
            raise ApiError(
                404,
                "table_not_found",
                f"Table '{table_number}' not found",
            )
        return table

    async def get_table_state(
        self,
        point_id: str,
        table_number: str,
        at: datetime | None,
    ) -> dict[str, Any]:
        table = await self.get_table_by_number(point_id, table_number)
        moment = as_utc(at) or now()
        active = await self._repository.find_active(table.id, moment)
        next_reservation = await self._repository.find_next(table.id, moment)
        return {
            "table_number": table.number,
            "capacity": table.capacity,
            "occupancy": _occupancy(active),
            "active_reservation": (
                serialize_reservation(active, table)
                if active is not None
                else None
            ),
            "next_reservation": (
                serialize_reservation(next_reservation, table)
                if next_reservation is not None
                else None
            ),
            "checked_at": iso(moment),
        }

    async def check_availability(
        self,
        point_id: str,
        table_number: str,
        starts_from: datetime,
        starts_to: datetime,
    ) -> dict[str, Any]:
        start = as_utc(starts_from)
        end = as_utc(starts_to)
        if start is None or end is None or end <= start:
            raise ApiError(
                400,
                "invalid_time_range",
                "to must be greater than from",
            )
        table = await self.get_table_by_number(point_id, table_number)
        conflict = await self._repository.find_overlap(table.id, start, end)
        return {
            "table_number": table.number,
            "from": iso(start),
            "to": iso(end),
            "available": conflict is None,
            "conflict": (
                serialize_reservation(conflict, table)
                if conflict is not None
                else None
            ),
        }

    async def list_reservations(
        self,
        point_id: str,
        table_number: str,
        starts_from: datetime | None,
        starts_to: datetime | None,
    ) -> list[dict[str, Any]]:
        table = await self.get_table_by_number(point_id, table_number)
        start = as_utc(starts_from)
        end = as_utc(starts_to)
        if start is not None and end is not None and end <= start:
            raise ApiError(
                400,
                "invalid_time_range",
                "to must be greater than from",
            )
        reservations = await self._repository.list_reservations(
            table.id, start, end
        )
        return [
            serialize_reservation(reservation, table)
            for reservation in reservations
        ]

    async def create_reservation(
        self,
        point_id: str,
        table_number: str,
        *,
        operation_id: UUID,
        starts_at: datetime,
        duration_minutes: int,
        guest_id: str | None = None,
        guest_name: str | None = None,
        guest_count: int | None = None,
        phone: str | None = None,
        notes: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        if operation_id.int == 0:
            raise ApiError(
                400,
                "invalid_body",
                "OperationId is required",
            )
        if duration_minutes <= 0:
            raise ApiError(
                400,
                "invalid_body",
                "DurationMinutes must be > 0",
            )
        min_minutes = settings.min_reservation_hours * 60
        max_minutes = settings.max_reservation_hours * 60
        if not min_minutes <= duration_minutes <= max_minutes:
            raise ApiError(
                400,
                "invalid_body",
                "Duration must be between "
                f"{settings.min_reservation_hours}h and "
                f"{settings.max_reservation_hours}h",
            )
        start = as_utc(starts_at)
        if start is None:
            raise ApiError(400, "invalid_body", "StartsAt is required")
        if start < now():
            raise ApiError(
                400,
                "invalid_body",
                "StartsAt must be in the future",
            )
        if guest_count is not None and guest_count <= 0:
            raise ApiError(
                400,
                "invalid_body",
                "GuestCount must be > 0",
            )
        request_hash = _request_hash(
            point_id,
            table_number,
            start,
            duration_minutes,
            guest_name,
            guest_count,
            phone,
            notes,
        )

        try:
            async with self._session.begin():
                table = await self._repository.get_table_by_number(
                    point_id, table_number, for_update=True
                )
                if table is None:
                    raise ApiError(
                        404,
                        "table_not_found",
                        f"Table '{table_number}' not found",
                    )
                existing = await self._repository.get_by_operation(
                    point_id, operation_id
                )
                if existing is not None:
                    existing_reservation, existing_table = existing
                    if existing_reservation.request_hash != request_hash:
                        raise ApiError(
                            409,
                            "idempotency_conflict",
                            "OperationId is already used with another request",
                        )
                    return (
                        serialize_reservation(
                            existing_reservation, existing_table
                        ),
                        200,
                    )
                if guest_count is not None and guest_count > table.capacity:
                    raise ApiError(
                        400,
                        "invalid_body",
                        f"GuestCount {guest_count} exceeds table capacity "
                        f"{table.capacity}",
                    )
                ends_at = start + timedelta(minutes=duration_minutes)
                conflict = await self._repository.find_overlap(
                    table.id, start, ends_at
                )
                if conflict is not None:
                    raise ApiError(
                        409,
                        "table_unavailable",
                        "Table is already reserved for this time window",
                        conflict=serialize_reservation(conflict, table),
                    )
                created = now()
                reservation = Reservation(
                    id=uuid4(),
                    point_id=point_id,
                    table_id=table.id,
                    guest_id=guest_id,
                    starts_at=start,
                    ends_at=ends_at,
                    duration_minutes=duration_minutes,
                    status="confirmed",
                    guest_name=guest_name,
                    guest_count=guest_count,
                    phone=phone,
                    notes=notes,
                    operation_id=operation_id,
                    request_hash=request_hash,
                    created_at=created,
                    updated_at=created,
                    ended_at=None,
                    cancel_reason=None,
                )
                self._repository.add_reservation(reservation)
                await self._session.flush()
        except IntegrityError as exc:
            existing = await self._repository.get_by_operation(
                point_id, operation_id
            )
            if (
                existing is not None
                and existing[0].request_hash == request_hash
            ):
                return serialize_reservation(existing[0], existing[1]), 200
            raise ApiError(
                409,
                "idempotency_conflict",
                "OperationId is already used with another request",
            ) from exc

        point_reservation_id = await self._push_reservation_to_point(
            reservation, table
        )
        if point_reservation_id:
            await self._attach_point_reservation_id(
                reservation, point_reservation_id
            )
        return serialize_reservation(reservation, table), 201

    async def _push_reservation_to_point(
        self,
        reservation: Reservation,
        table: BookingTable,
    ) -> str | None:
        """Forward a newly created reservation to the local point via gateway.

        The cloud stays usable when the point is offline or the gateway is not
        configured: the reservation is kept locally and the sync is skipped.
        """
        client = gateway.get_gateway_client()
        if not client.enabled:
            return None
        try:
            payload = await client.place_reservation(
                reservation.point_id,
                operation_id=str(reservation.operation_id),
                table_number=table.number,
                starts_at=iso(as_utc(reservation.starts_at)) or "",
                duration_minutes=reservation.duration_minutes,
                guest_id=reservation.guest_id or "",
                guest_name=reservation.guest_name,
                guest_count=reservation.guest_count,
                phone=reservation.phone,
                notes=reservation.notes,
            )
        except gateway.GatewayError as error:
            log.warning(
                "point=%s reservation=%s: place_reservation via gateway failed: %s",
                reservation.point_id,
                reservation.id,
                error,
            )
            return None
        return gateway.point_reservation_id(payload)

    async def _attach_point_reservation_id(
        self,
        reservation: Reservation,
        point_reservation_id: str,
    ) -> None:
        try:
            async with self._session.begin():
                reservation.point_reservation_id = point_reservation_id
                await self._session.flush()
        except IntegrityError:
            log.warning(
                "point=%s reservation=%s: point reservation id %s is already tracked",
                reservation.point_id,
                reservation.id,
                point_reservation_id,
            )
            reservation.point_reservation_id = None

    async def _cancel_point_reservation(
        self,
        reservation: Reservation,
        reason: str | None,
    ) -> None:
        point_reservation_id = getattr(reservation, "point_reservation_id", None)
        if not point_reservation_id:
            return
        client = gateway.get_gateway_client()
        if not client.enabled:
            return
        try:
            await client.cancel_reservation(
                reservation.point_id,
                point_reservation_id,
                reason=reason or "",
            )
        except gateway.GatewayError as error:
            log.warning(
                "point=%s reservation=%s: cancel_reservation via gateway failed: %s",
                reservation.point_id,
                reservation.id,
                error,
            )

    async def apply_point_reservation_status(
        self,
        *,
        point_id: str,
        point_reservation_id: str,
        status: Any,
        old_status: Any = None,
        reason: str | None = None,
        occurred_at: datetime | None = None,
    ) -> bool:
        """Apply a ``reservation.status_changed`` push from the point.

        Returns ``False`` when the reservation is not tracked by this service.
        """
        normalized = normalize_status(status)
        if normalized not in RESERVATION_STATUSES:
            raise ApiError(
                400,
                "invalid_status",
                f"Unknown reservation status: {status}",
            )
        async with self._session.begin():
            existing = await self._repository.get_by_point_reservation_id(
                point_id, point_reservation_id, for_update=True
            )
            if existing is None:
                return False
            reservation, table = existing
            if reservation.status == normalized:
                return True
            if (reservation.status, normalized) not in ALLOWED_TRANSITIONS:
                log.warning(
                    "point=%s reservation=%s: point reported transition "
                    "%s -> %s (old_status=%s)",
                    point_id,
                    reservation.id,
                    reservation.status,
                    normalized,
                    old_status,
                )
            current = as_utc(occurred_at) or now()
            reservation.status = normalized
            reservation.updated_at = current
            if normalized in {"completed", "no_show", "cancelled"}:
                reservation.ended_at = reservation.ended_at or current
            if normalized == "cancelled" and reason:
                reservation.cancel_reason = reason
            await self._session.flush()
        return True

    async def get_reservation(
        self,
        reservation_id: UUID,
        *,
        point_id: str | None = None,
        guest_id: str | None = None,
    ) -> dict[str, Any]:
        existing = await self._repository.get_reservation_with_table(
            reservation_id
        )
        if existing is None:
            raise ApiError(
                404,
                "reservation_not_found",
                "Reservation not found",
            )
        reservation, table = existing
        if point_id is not None and reservation.point_id != point_id:
            raise ApiError(
                404,
                "reservation_not_found",
                "Reservation not found",
            )
        if guest_id is not None and reservation.guest_id != guest_id:
            raise ApiError(
                403,
                "forbidden",
                "Reservation belongs to another guest",
            )
        return serialize_reservation(reservation, table)

    async def list_guest_reservations(
        self,
        guest_id: str,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        rows = await self._repository.list_guest_reservations(
            guest_id, limit, offset
        )
        has_next = len(rows) > limit
        page = rows[:limit]
        return {
            "reservations": [
                serialize_reservation(reservation, table)
                for reservation, table in page
            ],
            "next_cursor": str(offset + limit) if has_next else None,
        }

    async def cancel_reservation(
        self,
        reservation_id: UUID,
        *,
        point_id: str | None = None,
        guest_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        async with self._session.begin():
            existing = await self._repository.get_reservation_with_table(
                reservation_id, for_update=True
            )
            if existing is None:
                raise ApiError(
                    404,
                    "reservation_not_found",
                    "Reservation not found",
                )
            reservation, table = existing
            if point_id is not None and reservation.point_id != point_id:
                raise ApiError(
                    404,
                    "reservation_not_found",
                    "Reservation not found",
                )
            if guest_id is not None and reservation.guest_id != guest_id:
                raise ApiError(
                    403,
                    "forbidden",
                    "Reservation belongs to another guest",
                )
            if reservation.status == "cancelled":
                raise ApiError(
                    409,
                    "already_cancelled",
                    "Reservation already cancelled",
                )
            if reservation.status == "seated":
                raise ApiError(
                    409,
                    "invalid_state",
                    "Cannot cancel a seated reservation",
                )
            if reservation.status == "completed":
                raise ApiError(
                    409,
                    "invalid_state",
                    "Cannot cancel a completed reservation",
                )
            if reservation.status == "no_show":
                raise ApiError(
                    409,
                    "invalid_state",
                    "Cannot cancel a no-show reservation",
                )
            current = now()
            reservation.status = "cancelled"
            reservation.ended_at = current
            reservation.cancel_reason = reason
            reservation.updated_at = current
            await self._session.flush()
        await self._cancel_point_reservation(reservation, reason)
        return serialize_reservation(reservation, table)

    async def set_status(
        self,
        reservation_id: UUID,
        status: Any,
        *,
        point_id: str | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_status(status)
        if normalized not in RESERVATION_STATUSES:
            raise ApiError(
                400,
                "invalid_status",
                f"Unknown reservation status: {status}",
            )
        async with self._session.begin():
            existing = await self._repository.get_reservation_with_table(
                reservation_id, for_update=True
            )
            if existing is None:
                raise ApiError(
                    404,
                    "reservation_not_found",
                    "Reservation not found",
                )
            reservation, table = existing
            if point_id is not None and reservation.point_id != point_id:
                raise ApiError(
                    404,
                    "reservation_not_found",
                    "Reservation not found",
                )
            if reservation.status == "cancelled":
                raise ApiError(
                    409,
                    "invalid_state",
                    "Cancelled reservation status cannot be changed",
                )
            if reservation.status == normalized:
                return serialize_reservation(reservation, table)
            if (reservation.status, normalized) not in ALLOWED_TRANSITIONS:
                raise ApiError(
                    409,
                    "invalid_state",
                    f"Transition {reservation.status} -> {normalized} "
                    "is not allowed",
                )
            current = now()
            reservation.status = normalized
            reservation.updated_at = current
            if normalized in {"completed", "no_show"}:
                reservation.ended_at = reservation.ended_at or current
            await self._session.flush()
        return serialize_reservation(reservation, table)
