from __future__ import annotations

from datetime import datetime
from typing import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BookingTable, Reservation

ACTIVE_STATUSES = ("confirmed", "seated")


class BookingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_table_by_number(
        self,
        point_id: str,
        number: str,
        *,
        for_update: bool = False,
    ) -> BookingTable | None:
        query = select(BookingTable).where(
            BookingTable.point_id == point_id,
            BookingTable.number == number,
        )
        if for_update:
            query = query.with_for_update()
        result = await self._session.execute(query)
        return result.scalar_one_or_none()

    async def get_table_by_id(
        self,
        table_id: UUID,
    ) -> BookingTable | None:
        result = await self._session.execute(
            select(BookingTable).where(BookingTable.id == table_id)
        )
        return result.scalar_one_or_none()

    async def list_tables(self, point_id: str) -> Sequence[BookingTable]:
        result = await self._session.execute(
            select(BookingTable)
            .where(BookingTable.point_id == point_id)
            .order_by(BookingTable.number)
        )
        return result.scalars().all()

    async def get_reservation_with_table(
        self,
        reservation_id: UUID,
        *,
        for_update: bool = False,
    ) -> tuple[Reservation, BookingTable] | None:
        query = (
            select(Reservation, BookingTable)
            .join(BookingTable, Reservation.table_id == BookingTable.id)
            .where(Reservation.id == reservation_id)
        )
        if for_update:
            # Lock only the reservation row; the table row is immutable for
            # the lifetime of the reservation.
            query = query.with_for_update(of=Reservation)
        result = await self._session.execute(query)
        row = result.first()
        return (row[0], row[1]) if row else None

    async def get_by_point_reservation_id(
        self,
        point_id: str,
        point_reservation_id: str,
        *,
        for_update: bool = False,
    ) -> tuple[Reservation, BookingTable] | None:
        query = (
            select(Reservation, BookingTable)
            .join(BookingTable, Reservation.table_id == BookingTable.id)
            .where(
                Reservation.point_id == point_id,
                Reservation.point_reservation_id == point_reservation_id,
            )
        )
        if for_update:
            query = query.with_for_update(of=Reservation)
        result = await self._session.execute(query)
        row = result.first()
        return (row[0], row[1]) if row else None

    async def get_by_operation(
        self,
        point_id: str,
        operation_id: UUID,
    ) -> tuple[Reservation, BookingTable] | None:
        result = await self._session.execute(
            select(Reservation, BookingTable)
            .join(BookingTable, Reservation.table_id == BookingTable.id)
            .where(
                Reservation.point_id == point_id,
                Reservation.operation_id == operation_id,
            )
        )
        row = result.first()
        return (row[0], row[1]) if row else None

    async def find_overlap(
        self,
        table_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
    ) -> Reservation | None:
        result = await self._session.execute(
            select(Reservation)
            .where(
                Reservation.table_id == table_id,
                Reservation.status.in_(ACTIVE_STATUSES),
                Reservation.starts_at < ends_at,
                starts_at < Reservation.ends_at,
            )
            .order_by(Reservation.starts_at)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def find_active(
        self,
        table_id: UUID,
        moment: datetime,
    ) -> Reservation | None:
        result = await self._session.execute(
            select(Reservation)
            .where(
                Reservation.table_id == table_id,
                Reservation.status.in_(ACTIVE_STATUSES),
                Reservation.starts_at <= moment,
                moment < Reservation.ends_at,
            )
            .order_by(Reservation.starts_at)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def find_next(
        self,
        table_id: UUID,
        moment: datetime,
    ) -> Reservation | None:
        result = await self._session.execute(
            select(Reservation)
            .where(
                Reservation.table_id == table_id,
                Reservation.status == "confirmed",
                Reservation.starts_at > moment,
            )
            .order_by(Reservation.starts_at)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_reservations(
        self,
        table_id: UUID,
        starts_from: datetime | None,
        starts_to: datetime | None,
    ) -> Sequence[Reservation]:
        query = select(Reservation).where(Reservation.table_id == table_id)
        if starts_from is not None:
            query = query.where(Reservation.ends_at > starts_from)
        if starts_to is not None:
            query = query.where(Reservation.starts_at < starts_to)
        query = query.order_by(Reservation.starts_at)
        result = await self._session.execute(query)
        return result.scalars().all()

    async def list_guest_reservations(
        self,
        guest_id: str,
        limit: int,
        offset: int,
    ) -> Sequence[tuple[Reservation, BookingTable]]:
        result = await self._session.execute(
            select(Reservation, BookingTable)
            .join(BookingTable, Reservation.table_id == BookingTable.id)
            .where(Reservation.guest_id == guest_id)
            .order_by(Reservation.created_at.desc(), Reservation.id.desc())
            .offset(offset)
            .limit(limit + 1)
        )
        return [(row[0], row[1]) for row in result.all()]

    def add_table(self, table: BookingTable) -> None:
        self._session.add(table)

    def add_reservation(self, reservation: Reservation) -> None:
        self._session.add(reservation)
