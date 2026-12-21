from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import OutboxEventRequest
from app.db.models import InboxEvent, MasterdataMessage, Point, PointUpdate


class PointRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, point_id: UUID, *, for_update: bool = False) -> Point | None:
        statement = select(Point).where(Point.point_id == point_id)
        if for_update:
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def add(self, point: Point) -> None:
        self._session.add(point)
        await self._session.flush()

    async def for_gateway(self, gateway_id: str) -> list[Point]:
        statement = select(Point).where(Point.gateway_id == gateway_id)
        return list((await self._session.execute(statement)).scalars())

    async def find_by_token_hash(self, token_hash: str) -> Point | None:
        statement = select(Point).where(Point.point_token_hash == token_hash)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def active_ids(self, point_ids: list[UUID] | None = None) -> list[UUID]:
        statement = select(Point.point_id).where(Point.status == "active")
        if point_ids is not None:
            statement = statement.where(Point.point_id.in_(point_ids))
        return list((await self._session.execute(statement)).scalars())

    async def list_active(self, limit: int = 1000) -> list[Point]:
        statement = (
            select(Point)
            .where(Point.status == "active")
            .order_by(Point.point_id)
            .limit(limit)
        )
        return list((await self._session.execute(statement)).scalars())

    async def set_gateway_presence(
        self,
        gateway_id: str,
        online_point_ids: set[UUID],
        seen_at: datetime,
    ) -> None:
        points = await self.for_gateway(gateway_id)
        for point in points:
            is_online = point.point_id in online_point_ids
            point.is_online = is_online
            point.last_online_at = seen_at if is_online else None

    async def claim_delivery(self, point_id: UUID, now: datetime, lease_until: datetime) -> bool:
        statement = (
            update(Point)
            .where(
                Point.point_id == point_id,
                Point.status == "active",
                Point.is_online.is_(True),
                (Point.delivery_lease_until.is_(None))
                | (Point.delivery_lease_until <= now),
            )
            .values(delivery_lease_until=lease_until)
            .returning(Point.point_id)
        )
        return (await self._session.execute(statement)).scalar_one_or_none() is not None

    async def release_delivery(self, point_id: UUID) -> None:
        await self._session.execute(
            update(Point)
            .where(Point.point_id == point_id)
            .values(delivery_lease_until=None)
        )

    async def due_point_ids(self, now: datetime, limit: int = 100) -> list[UUID]:
        statement = (
            select(PointUpdate.point_id)
            .join(Point, Point.point_id == PointUpdate.point_id)
            .where(
                Point.status == "active",
                Point.is_online.is_(True),
                PointUpdate.acked_at.is_(None),
                PointUpdate.failed_at.is_(None),
                PointUpdate.next_attempt_at <= now,
            )
            .group_by(PointUpdate.point_id)
            .order_by(func.min(PointUpdate.next_attempt_at))
            .limit(limit)
        )
        return list((await self._session.execute(statement)).scalars())

    async def set_presence(
        self,
        point_id: UUID,
        gateway_id: str,
        *,
        online: bool,
        seen_at: datetime | None,
    ) -> bool:
        point = await self.get(point_id, for_update=True)
        if point is None or point.gateway_id != gateway_id:
            return False
        point.is_online = online
        if seen_at is not None:
            point.last_online_at = seen_at
        return True


class OutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def store_events(
        self,
        point_id: UUID,
        events: list[OutboxEventRequest],
    ) -> list[str]:
        statuses: list[str] = []
        for event in events:
            statement = (
                insert(InboxEvent)
                .values(
                    event_id=event.event_id,
                    point_id=point_id,
                    event_type=event.type,
                    occurred_at=event.occurred_at,
                    data=event.data,
                )
                .on_conflict_do_nothing(index_elements=[InboxEvent.event_id])
                .returning(InboxEvent.event_id)
            )
            inserted = (await self._session.execute(statement)).scalar_one_or_none()
            if inserted is not None:
                statuses.append("pending")
                continue

            existing = (
                await self._session.execute(
                    select(InboxEvent)
                    .where(InboxEvent.event_id == event.event_id)
                    .with_for_update()
                )
            ).scalar_one()
            if existing.point_id != point_id:
                statuses.append("invalid")
            elif existing.published_at is None:
                statuses.append("pending")
            else:
                statuses.append("duplicate")
        return statuses

    async def get_unpublished(self, event_id: UUID, *, for_update: bool = False) -> InboxEvent | None:
        statement = select(InboxEvent).where(
            InboxEvent.event_id == event_id,
            InboxEvent.published_at.is_(None),
        )
        if for_update:
            statement = statement.with_for_update()
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def unpublished(self, limit: int = 100) -> list[UUID]:
        statement = (
            select(InboxEvent.event_id)
            .where(InboxEvent.published_at.is_(None))
            .order_by(InboxEvent.received_at)
            .limit(limit)
        )
        return list((await self._session.execute(statement)).scalars())


class PointUpdateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record_masterdata_message(
        self,
        message_id: str,
        kind: str,
        version: int | None,
        payload: dict[str, Any],
        point_ids: list[UUID],
        priority: int,
    ) -> bool:
        inserted = (
            await self._session.execute(
                insert(MasterdataMessage)
                .values(message_id=message_id)
                .on_conflict_do_nothing(index_elements=[MasterdataMessage.message_id])
                .returning(MasterdataMessage.message_id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            return False

        for point_id in point_ids:
            self._session.add(
                PointUpdate(
                    point_id=point_id,
                    kind=kind,
                    priority=priority,
                    version=version,
                    payload=payload,
                    source_message_id=message_id,
                    source_item_index=0,
                )
            )
        await self._session.flush()
        return True

    async def pending_for_point(
        self,
        point_id: UUID,
        *,
        priority: int,
        limit: int = 50,
    ) -> list[PointUpdate]:
        statement = (
            select(PointUpdate)
            .where(
                PointUpdate.point_id == point_id,
                PointUpdate.priority == priority,
                PointUpdate.acked_at.is_(None),
                PointUpdate.failed_at.is_(None),
            )
            .order_by(PointUpdate.created_at, PointUpdate.update_id)
            .limit(limit)
        )
        return list((await self._session.execute(statement)).scalars())

    async def pending_event(
        self,
        update_ids: list[int],
        *,
        for_update: bool = False,
    ) -> list[PointUpdate]:
        statement = select(PointUpdate).where(PointUpdate.update_id.in_(update_ids))
        if for_update:
            statement = statement.with_for_update()
        return list((await self._session.execute(statement)).scalars())

    async def apply_delivery_results(
        self,
        results: dict[int, tuple[str, str | None]],
        now: datetime,
    ) -> None:
        for update_id, (status, error) in results.items():
            row = await self._session.get(PointUpdate, update_id, with_for_update=True)
            if row is None or row.acked_at is not None or row.failed_at is not None:
                continue
            if status in {"applied", "duplicate"}:
                row.acked_at = now
                row.last_error = None
            elif status == "rejected":
                row.failed_at = now
                row.last_error = error or "rejected by point"
            else:
                row.attempts += 1
                row.next_attempt_at = now + timedelta(
                    seconds=self._retry_delay(row.attempts)
                )
                row.last_error = error or status

    async def record_delivery_failure(
        self,
        update_ids: list[int],
        now: datetime,
        error: str,
        *,
        permanent: bool,
    ) -> None:
        rows = await self.pending_event(update_ids, for_update=True)
        for row in rows:
            row.attempts += 1
            row.last_error = error[:2000]
            if permanent:
                row.failed_at = now
            else:
                row.next_attempt_at = now + timedelta(
                    seconds=self._retry_delay(row.attempts)
                )

    async def clean_expired(self, cutoff: datetime) -> None:
        await self._session.execute(
            delete(InboxEvent).where(
                InboxEvent.published_at.is_not(None),
                InboxEvent.received_at < cutoff,
            )
        )
        await self._session.execute(
            delete(PointUpdate).where(
                or_(
                    PointUpdate.acked_at < cutoff,
                    PointUpdate.failed_at < cutoff,
                ),
            )
        )
        await self._session.execute(
            delete(MasterdataMessage).where(
                MasterdataMessage.received_at < cutoff,
                ~exists(
                    select(PointUpdate.update_id).where(
                        PointUpdate.source_message_id == MasterdataMessage.message_id
                    )
                ),
            )
        )

    @staticmethod
    def _retry_delay(attempt: int) -> int:
        return (5, 15, 60, 300)[min(max(attempt - 1, 0), 3)]
