"""Online migrations use one transaction and a database-wide migration lock."""
import asyncio
from alembic import context
from sqlalchemy import text
from app.config import read_database_url, read_secret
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
            password = read_secret('IDENTITY_RUNTIME_PASSWORD')
            exists = await connection.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'identity_app')"))
            if not exists:
                await connection.execute(text('CREATE ROLE identity_app LOGIN'))
            statement = await connection.scalar(text("SELECT format('ALTER ROLE identity_app LOGIN PASSWORD %L', CAST(:password AS text))"), {'password': password})
            await connection.exec_driver_sql(statement)
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError('Run migrations online to hold the PostgreSQL deployment lock')
asyncio.run(run())
