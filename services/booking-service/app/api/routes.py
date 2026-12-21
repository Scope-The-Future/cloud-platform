from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    CancelReservationRequest,
    CreateReservationRequest,
    SetReservationStatusRequest,
    TableSyncRequest,
)
from app.core.auth import guest_id_from_headers, require_internal
from app.core.errors import ApiError
from app.core.service import BookingService
from app.db.database import get_database_session

router = APIRouter()


def _resolve_operation_id(
    payload_operation_id: UUID | None,
    idempotency_key: str | None,
) -> UUID:
    operation_id = payload_operation_id
    if idempotency_key:
        try:
            header_operation_id = UUID(idempotency_key)
        except ValueError as error:
            raise ApiError(
                400,
                "invalid_body",
                "Idempotency-Key must be a UUID",
            ) from error
        if operation_id is not None and operation_id != header_operation_id:
            raise ApiError(
                400,
                "invalid_body",
                "Idempotency-Key does not match operationId",
            )
        operation_id = header_operation_id
    if operation_id is None or operation_id.int == 0:
        raise ApiError(
            400,
            "invalid_body",
            "OperationId or Idempotency-Key is required",
        )
    return operation_id


@router.get("/api/v1/points/{point_id}/tables")
async def list_tables(
    point_id: str,
    at: datetime | None = None,
    session: AsyncSession = Depends(get_database_session),
) -> list[dict[str, Any]]:
    return await BookingService(session).list_tables(point_id, at)


@router.get("/api/v1/points/{point_id}/tables/{table_number}/state")
async def get_table_state(
    point_id: str,
    table_number: str,
    at: datetime | None = None,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    return await BookingService(session).get_table_state(
        point_id, table_number, at
    )


@router.get("/api/v1/points/{point_id}/tables/{table_number}/availability")
async def check_availability(
    point_id: str,
    table_number: str,
    starts_from: datetime = Query(alias="from"),
    starts_to: datetime = Query(alias="to"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    return await BookingService(session).check_availability(
        point_id, table_number, starts_from, starts_to
    )


@router.get("/api/v1/points/{point_id}/tables/{table_number}/reservations")
async def list_reservations(
    point_id: str,
    table_number: str,
    starts_from: datetime | None = Query(default=None, alias="from"),
    starts_to: datetime | None = Query(default=None, alias="to"),
    session: AsyncSession = Depends(get_database_session),
) -> list[dict[str, Any]]:
    return await BookingService(session).list_reservations(
        point_id, table_number, starts_from, starts_to
    )


@router.post("/api/v1/points/{point_id}/tables/{table_number}/reservations")
async def create_reservation(
    point_id: str,
    table_number: str,
    payload: CreateReservationRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> Any:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    operation_id = _resolve_operation_id(
        payload.operation_id, idempotency_key
    )
    result, status_code = await BookingService(session).create_reservation(
        point_id,
        table_number,
        operation_id=operation_id,
        starts_at=payload.starts_at,
        duration_minutes=payload.duration_minutes,
        guest_id=guest_id,
        guest_name=payload.guest_name,
        guest_count=payload.guest_count,
        phone=payload.phone,
        notes=payload.notes,
    )
    return JSONResponse(status_code=status_code, content=result)


@router.get("/api/v1/reservations")
async def list_guest_reservations(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = None,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    offset = int(cursor) if cursor and cursor.isdigit() else 0
    return await BookingService(session).list_guest_reservations(
        guest_id, limit, offset
    )


@router.get("/api/v1/reservations/{reservation_id}")
async def get_reservation(
    reservation_id: UUID,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    return await BookingService(session).get_reservation(
        reservation_id, guest_id=guest_id
    )


@router.post("/api/v1/reservations/{reservation_id}/cancel")
async def cancel_reservation(
    reservation_id: UUID,
    payload: CancelReservationRequest | None = None,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    return await BookingService(session).cancel_reservation(
        reservation_id,
        guest_id=guest_id,
        reason=payload.reason if payload else None,
    )


@router.put(
    "/internal/v1/points/{point_id}/tables",
    dependencies=[Depends(require_internal)],
)
async def sync_tables(
    point_id: str,
    payload: TableSyncRequest,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    return await BookingService(session).sync_tables(
        point_id, payload.tables
    )


@router.post(
    "/internal/v1/points/{point_id}/tables/{table_number}/reservations",
    dependencies=[Depends(require_internal)],
)
async def internal_create_reservation(
    point_id: str,
    table_number: str,
    payload: CreateReservationRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> Any:
    operation_id = _resolve_operation_id(
        payload.operation_id, idempotency_key
    )
    guest_id = x_guest_id.strip() if x_guest_id else None
    if guest_id is not None and (not guest_id or len(guest_id) > 128):
        raise ApiError(400, "invalid_body", "X-Guest-Id is invalid")
    result, status_code = await BookingService(session).create_reservation(
        point_id,
        table_number,
        operation_id=operation_id,
        starts_at=payload.starts_at,
        duration_minutes=payload.duration_minutes,
        guest_id=guest_id,
        guest_name=payload.guest_name,
        guest_count=payload.guest_count,
        phone=payload.phone,
        notes=payload.notes,
    )
    return JSONResponse(status_code=status_code, content=result)


@router.get(
    "/internal/v1/points/{point_id}/reservations/{reservation_id}",
    dependencies=[Depends(require_internal)],
)
async def internal_get_reservation(
    point_id: str,
    reservation_id: UUID,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    return await BookingService(session).get_reservation(
        reservation_id, point_id=point_id
    )


@router.post(
    "/internal/v1/points/{point_id}/reservations/{reservation_id}/cancel",
    dependencies=[Depends(require_internal)],
)
async def internal_cancel_reservation(
    point_id: str,
    reservation_id: UUID,
    payload: CancelReservationRequest | None = None,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    return await BookingService(session).cancel_reservation(
        reservation_id,
        point_id=point_id,
        reason=payload.reason if payload else None,
    )


@router.post(
    "/internal/v1/points/{point_id}/reservations/{reservation_id}/status",
    dependencies=[Depends(require_internal)],
)
async def internal_set_status(
    point_id: str,
    reservation_id: UUID,
    payload: SetReservationStatusRequest,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, Any]:
    if payload.operation_id is not None and payload.operation_id.int == 0:
        raise ApiError(
            400,
            "invalid_body",
            "OperationId must not be empty when provided",
        )
    return await BookingService(session).set_status(
        reservation_id, payload.status, point_id=point_id
    )
