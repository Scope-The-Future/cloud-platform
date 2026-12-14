"""Create menu image bindings.

Revision ID: 0001_menu_images
Revises:
Create Date: 2026-12-14
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_menu_images"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "menu_images",
        sa.Column("image_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("asset_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("point_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("image_key", sa.String(length=255), nullable=False),
        sa.Column("dish_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("bucket", sa.String(length=63), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column("content_type", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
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
            "point_id",
            "image_key",
            name="menu_images_point_key_uq",
        ),
    )
    op.create_index("ix_menu_images_point_id", "menu_images", ["point_id"])
    op.create_index("ix_menu_images_dish_id", "menu_images", ["dish_id"])


def downgrade() -> None:
    op.drop_index("ix_menu_images_dish_id", table_name="menu_images")
    op.drop_index("ix_menu_images_point_id", table_name="menu_images")
    op.drop_table("menu_images")
