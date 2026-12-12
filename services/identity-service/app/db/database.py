from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine


def build_engine(dsn: str) -> AsyncEngine:
    """Use asyncpg while accepting the previously supported PostgreSQL URLs."""
    url = make_url(dsn)
    if url.drivername not in {'postgres', 'postgresql', 'postgresql+psycopg', 'postgresql+asyncpg'}:
        raise ValueError('PostgreSQL is required')
    query = dict(url.query)
    connect_args = {
        'timeout': float(query.pop('connect_timeout', '5')),
        'server_settings': {
            'search_path': 'identity,pg_catalog',
            'lock_timeout': '15000',
            'statement_timeout': '30000',
        },
    }
    if 'sslmode' in query:
        connect_args['ssl'] = query.pop('sslmode')
    url = url.set(drivername='postgresql+asyncpg', query=query)
    return create_async_engine(
        url, pool_pre_ping=True, hide_parameters=True, connect_args=connect_args,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
