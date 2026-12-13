"""Manage runtime permissions and retire the former SQL migration ledger."""
from alembic import op
import sqlalchemy as sa

revision = '0004_runtime_permissions'
down_revision = '0003_outbox_delivery'
branch_labels = depends_on = None


def upgrade() -> None:
    # Exists only in databases deployed with the earlier SQL-backed revisions.
    # Alembic's public.identity_alembic_version is the sole version ledger.
    op.drop_table('schema_migrations', schema='identity', if_exists=True)
    # identity_app is provisioned externally, never by the service.
    # PostgreSQL GRANT/REVOKE require DDL; all permissions are versioned here.
    for statement in (
        'REVOKE ALL ON SCHEMA identity FROM PUBLIC',
        'GRANT USAGE ON SCHEMA identity TO identity_app',
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA identity TO identity_app',
        'REVOKE UPDATE, DELETE ON identity.audit_events FROM identity_app',
        'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA identity TO identity_app',
    ):
        op.execute(sa.DDL(statement))


def downgrade() -> None:
    raise RuntimeError('Runtime permissions are required by the service; downgrade is disabled')
