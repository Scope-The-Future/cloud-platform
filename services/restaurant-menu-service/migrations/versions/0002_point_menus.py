"""Store the menu snapshot pushed by each point.

Revision ID: 0002_point_menus
Revises: 0001_menu_images
Create Date: 2026-12-15
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002_point_menus"
down_revision = "0001_menu_images"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "point_menus",
        sa.Column(
            "point_id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
        ),
        sa.Column(
            "version",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "accepts_online_orders",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "payload",
            postgresql.JSONB(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("point_menus")
