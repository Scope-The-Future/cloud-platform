from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_gateway_fleet_sync"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "points",
        sa.Column("point_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column("point_token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("vpn_ip", sa.String(length=45), nullable=False),
        sa.Column("gateway_id", sa.String(length=128), nullable=False),
        sa.Column("is_online", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_online_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivery_lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    op.create_table(
        "inbox_events",
        sa.Column("event_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "point_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("points.point_id"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "inbox_events_unpublished",
        "inbox_events",
        ["received_at"],
        postgresql_where=sa.text("published_at IS NULL"),
    )

    op.create_table(
        "masterdata_messages",
        sa.Column("message_id", sa.String(length=128), primary_key=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    op.create_table(
        "point_updates",
        sa.Column("update_id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "point_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("points.point_id"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("priority", sa.SmallInteger(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "source_message_id",
            sa.String(length=128),
            sa.ForeignKey("masterdata_messages.message_id"),
            nullable=False,
        ),
        sa.Column("source_item_index", sa.SmallInteger(), nullable=False),
        sa.UniqueConstraint(
            "source_message_id",
            "point_id",
            "source_item_index",
            name="uq_point_updates_source_item",
        ),
    )
    op.create_index(
        "point_updates_due",
        "point_updates",
        ["next_attempt_at", "point_id", "priority", "update_id"],
        postgresql_where=sa.text("acked_at IS NULL AND failed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("point_updates_due", table_name="point_updates")
    op.drop_table("point_updates")
    op.drop_table("masterdata_messages")
    op.drop_index("inbox_events_unpublished", table_name="inbox_events")
    op.drop_table("inbox_events")
    op.drop_table("points")
