"""create order service tables"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_order_service"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "online_orders",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("guest_id", sa.String(128), nullable=False),
        sa.Column("point_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("payment_status", sa.String(16), nullable=False),
        sa.Column("total", sa.Numeric(10, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("cancel_reason", sa.String(24)),
        sa.Column("idempotency_key", sa.Text),
        sa.Column("request_hash", sa.Text),
        sa.Column("transaction_id", sa.String(128)),
        sa.Column("pay_deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirm_deadline", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('new','sent_to_kitchen','cooking','ready','served','closed','cancelled','closed_cancelled')", name="online_orders_status_check"),
        sa.CheckConstraint("payment_status IN ('pending','failed','paid','refund_pending','refunded')", name="online_orders_payment_status_check"),
        sa.UniqueConstraint("guest_id", "idempotency_key", name="uq_online_orders_guest_idempotency"),
    )
    op.create_index("ix_online_orders_guest_created", "online_orders", ["guest_id", "created_at"])
    op.create_table(
        "online_order_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("online_orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("dish_id", sa.String(128), nullable=False),
        sa.Column("quantity", sa.Integer, nullable=False),
        sa.Column("unit_price", sa.Numeric(10, 2), nullable=False),
        sa.Column("line_total", sa.Numeric(10, 2), nullable=False),
        sa.CheckConstraint("quantity > 0", name="online_order_items_quantity_check"),
    )
    op.create_table(
        "online_order_item_modifiers",
        sa.Column("item_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("online_order_items.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("option_id", sa.String(128), primary_key=True),
        sa.Column("price_delta", sa.Numeric(10, 2), nullable=False),
    )
    op.create_table(
        "order_status_history",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("online_orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("payment_status", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("event_id", sa.String(128)),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("event_id", name="uq_order_status_history_event"),
    )
    op.create_table(
        "order_outbox",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("online_orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("exchange", sa.String(128), nullable=False),
        sa.Column("routing_key", sa.String(128), nullable=False),
        sa.Column("message_id", sa.String(128), nullable=False, unique=True),
        sa.Column("body", postgresql.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("order_outbox")
    op.drop_table("order_status_history")
    op.drop_table("online_order_item_modifiers")
    op.drop_table("online_order_items")
    op.drop_index("ix_online_orders_guest_created", table_name="online_orders")
    op.drop_table("online_orders")
