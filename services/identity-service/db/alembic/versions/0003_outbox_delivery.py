"""Durable outbox leases, dead letters and ordered JWKS cache snapshots."""
from alembic import op
import sqlalchemy as sa

revision = '0003_outbox_delivery'
down_revision = '0002_roles'
branch_labels = depends_on = None


def upgrade() -> None:
    op.add_column('outbox', sa.Column('lease_token', sa.Uuid(), nullable=True), schema='identity')
    op.add_column('outbox', sa.Column('dead_lettered_at', sa.DateTime(timezone=True), nullable=True), schema='identity')
    op.execute(sa.schema.CreateSequence(sa.Sequence('jwks_cache_revision', schema='identity', data_type=sa.BigInteger())))


def downgrade() -> None:
    op.execute(sa.schema.DropSequence(sa.Sequence('jwks_cache_revision', schema='identity')))
    op.drop_column('outbox', 'dead_lettered_at', schema='identity')
    op.drop_column('outbox', 'lease_token', schema='identity')
