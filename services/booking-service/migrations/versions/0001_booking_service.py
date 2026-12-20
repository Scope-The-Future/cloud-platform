"""create booking service tables

Revision ID: 0001_booking_service
Revises:
Create Date: 2026-12-20
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_booking_service"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_tables",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("point_id", sa.String(128), nullable=False),
        sa.Column("number", sa.String(16), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "point_id", "number", name="uq_booking_tables_point_number"
        ),
        sa.CheckConstraint(
            "capacity > 0", name="booking_tables_capacity_check"
        ),
    )
    op.create_table(
        "reservations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("point_id", sa.String(128), nullable=False),
        sa.Column(
            "table_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("booking_tables.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("guest_id", sa.String(128)),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            server_default="confirmed",
        ),
        sa.Column("guest_name", sa.String(120)),
        sa.Column("guest_count", sa.Integer()),
        sa.Column("phone", sa.String(40)),
        sa.Column("notes", sa.String(500)),
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("request_hash", sa.String(64)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_reason", sa.String(500)),
        sa.UniqueConstraint(
            "point_id",
            "operation_id",
            name="uq_reservations_point_operation",
        ),
        sa.CheckConstraint(
            "duration_minutes > 0", name="reservations_duration_check"
        ),
        sa.CheckConstraint(
            "guest_count IS NULL OR guest_count > 0",
            name="reservations_guest_count_check",
        ),
        sa.CheckConstraint(
            "status IN ('confirmed','seated','completed','no_show','cancelled')",
            name="reservations_status_check",
        ),
    )
    op.create_index(
        "ix_reservations_table_starts_at",
        "reservations",
        ["table_id", "starts_at"],
    )
    op.create_index(
        "ix_reservations_point_starts_at",
        "reservations",
        ["point_id", "starts_at"],
    )
    op.create_index(
        "ix_reservations_guest_created",
        "reservations",
        ["guest_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_reservations_guest_created", table_name="reservations"
    )
    op.drop_index(
        "ix_reservations_point_starts_at", table_name="reservations"
    )
    op.drop_index(
        "ix_reservations_table_starts_at", table_name="reservations"
    )
    op.drop_table("reservations")
    op.drop_table("booking_tables")
