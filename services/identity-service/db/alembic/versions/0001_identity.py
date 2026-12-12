"""Create the original identity schema, or adopt an already migrated database."""
from pathlib import Path
import sqlparse
from alembic import op
from sqlalchemy import inspect, text

revision = '0001_identity'
down_revision = None
branch_labels = depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    if inspect(connection).has_table('schema_migrations', schema='identity'):
        if connection.scalar(text('SELECT 1 FROM identity.schema_migrations WHERE version=1')):
            required = {'users', 'restaurants', 'contexts', 'role_groups', 'roles', 'permissions',
                        'role_permissions', 'user_assignments', 'sessions', 'refresh_tokens',
                        'mfa_factors', 'mfa_recovery_codes', 'auth_challenges', 'signing_keys',
                        'revoked_access_tokens', 'devices', 'audit_events', 'outbox', 'schema_migrations'}
            if not required.issubset(inspect(connection).get_table_names(schema='identity')):
                raise RuntimeError('Legacy migration marker exists but identity tables are missing')
            return
        raise RuntimeError('Existing identity schema has no migration 001 marker')
    source = Path(__file__).resolve().parents[2] / 'migrations/001_identity.sql'
    for statement in sqlparse.split(source.read_text()):
        if statement.strip().upper() not in {'BEGIN;', 'COMMIT;'}:
            connection.execute(text(statement))


def downgrade() -> None:
    raise RuntimeError('Identity schema contains credentials and audit; destructive downgrade is disabled')
