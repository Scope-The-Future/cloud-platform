from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class BookingTable(Base):
    __tablename__ = "booking_tables"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    point_id: Mapped[str] = mapped_column(String(128), nullable=False)
    number: Mapped[str] = mapped_column(String(16), nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "point_id", "number", name="uq_booking_tables_point_number"
        ),
        CheckConstraint("capacity > 0", name="booking_tables_capacity_check"),
    )


class Reservation(Base):
    __tablename__ = "reservations"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    point_id: Mapped[str] = mapped_column(String(128), nullable=False)
    table_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("booking_tables.id", ondelete="RESTRICT"),
        nullable=False,
    )
    guest_id: Mapped[str | None] = mapped_column(String(128))
    starts_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="confirmed"
    )
    guest_name: Mapped[str | None] = mapped_column(String(120))
    guest_count: Mapped[int | None] = mapped_column(Integer)
    phone: Mapped[str | None] = mapped_column(String(40))
    notes: Mapped[str | None] = mapped_column(String(500))
    operation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    request_hash: Mapped[str | None] = mapped_column(String(64))
    # Reservation id assigned by the local point (booking-service -> gateway ->
    # point). Used to correlate ``point.reservation.status_changed`` events.
    point_reservation_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(String(500))

    __table_args__ = (
        UniqueConstraint(
            "point_id",
            "operation_id",
            name="uq_reservations_point_operation",
        ),
        UniqueConstraint(
            "point_id",
            "point_reservation_id",
            name="uq_reservations_point_point_reservation",
        ),
        CheckConstraint(
            "duration_minutes > 0", name="reservations_duration_check"
        ),
        CheckConstraint(
            "guest_count IS NULL OR guest_count > 0",
            name="reservations_guest_count_check",
        ),
        CheckConstraint(
            "status IN ('confirmed','seated','completed','no_show','cancelled')",
            name="reservations_status_check",
        ),
        Index("ix_reservations_table_starts_at", "table_id", "starts_at"),
        Index("ix_reservations_point_starts_at", "point_id", "starts_at"),
        Index("ix_reservations_guest_created", "guest_id", "created_at"),
    )
