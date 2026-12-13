"""Online migrations use one transaction and a database-wide migration lock."""
import asyncio
from alembic import context
from sqlalchemy import text
from app.config import read_secret, read_database_url
from app.db.database import build_engine
from app.db.models import Base


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata,
                      version_table='identity_alembic_version',
                      version_table_schema='public', include_schemas=True,
                      include_name=lambda name, kind, parent: kind != 'schema' or name == 'identity',
                      compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run():
    engine = build_engine(read_database_url())
    try:
        async with engine.begin() as connection:
            await connection.execute(text('SELECT pg_advisory_xact_lock(:lock)'), {'lock': 8182050})
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError('Online migrations are required to safely adopt legacy identity databases')
asyncio.run(run())
