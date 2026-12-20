"""track point reservation id

Revision ID: 0002_point_reservation_id
Revises: 0001_booking_service
Create Date: 2026-12-20
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_point_reservation_id"
down_revision = "0001_booking_service"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "reservations",
        sa.Column("point_reservation_id", sa.String(64), nullable=True),
    )
    op.create_unique_constraint(
        "uq_reservations_point_point_reservation",
        "reservations",
        ["point_id", "point_reservation_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_reservations_point_point_reservation",
        "reservations",
        type_="unique",
    )
    op.drop_column("reservations", "point_reservation_id")
