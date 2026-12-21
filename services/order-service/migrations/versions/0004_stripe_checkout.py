"""Persist the Stripe Checkout session associated with an order."""
from alembic import op
import sqlalchemy as sa

revision = '0004_stripe_checkout'
down_revision = '0003_order_local_id'
branch_labels = depends_on = None


def upgrade():
    op.add_column('online_orders', sa.Column('stripe_session_id', sa.String(255), nullable=True))
    op.add_column('online_orders', sa.Column('stripe_checkout_url', sa.Text(), nullable=True))
    op.create_unique_constraint('uq_online_orders_stripe_session', 'online_orders', ['stripe_session_id'])


def downgrade():
    op.drop_constraint('uq_online_orders_stripe_session', 'online_orders', type_='unique')
    op.drop_column('online_orders', 'stripe_checkout_url')
    op.drop_column('online_orders', 'stripe_session_id')
