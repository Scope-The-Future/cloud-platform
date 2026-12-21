"""store the local point order id returned by place_online_order"""

from alembic import op
import sqlalchemy as sa

revision = "0003_order_local_id"
down_revision = "0002_order_details"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "online_orders",
        sa.Column("local_order_id", sa.String(128), nullable=True),
    )
    op.create_index(
        "ix_online_orders_point_local",
        "online_orders",
        ["point_id", "local_order_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_online_orders_point_local", table_name="online_orders")
    op.drop_column("online_orders", "local_order_id")
