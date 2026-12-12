"""Seed the catalog once, preserving existing catalogs and assignments."""
from pathlib import Path
import sqlparse
from alembic import op
from sqlalchemy import text

revision = '0002_roles'
down_revision = '0001_identity'
branch_labels = depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(text('SELECT 1 FROM identity.schema_migrations WHERE version=2')):
        return
    source = Path(__file__).resolve().parents[2] / 'migrations/002_roles.sql'
    for statement in sqlparse.split(source.read_text()):
        if statement.strip().upper() not in {'BEGIN;', 'COMMIT;'}:
            connection.execute(text(statement))


def downgrade() -> None:
    raise RuntimeError('Role catalog may have live assignments; destructive downgrade is disabled')
