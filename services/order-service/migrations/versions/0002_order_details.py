"""carry table, covers and per-item serving details of a point order"""

from alembic import op
import sqlalchemy as sa

revision = "0002_order_details"
down_revision = "0001_order_service"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "online_orders",
        sa.Column("table_number", sa.String(64), nullable=True),
    )
    op.add_column(
        "online_orders",
        sa.Column("covers", sa.Integer(), nullable=True),
    )
    op.add_column(
        "online_order_items",
        sa.Column("course", sa.Integer(), nullable=True),
    )
    op.add_column(
        "online_order_items",
        sa.Column("seat", sa.Integer(), nullable=True),
    )
    op.add_column(
        "online_order_items",
        sa.Column("notes", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("online_order_items", "notes")
    op.drop_column("online_order_items", "seat")
    op.drop_column("online_order_items", "course")
    op.drop_column("online_orders", "covers")
    op.drop_column("online_orders", "table_number")
