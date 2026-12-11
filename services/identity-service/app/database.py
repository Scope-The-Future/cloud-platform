"""SQLAlchemy Core engine shared by the service and bootstrap."""
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


def build_engine(dsn):
    url = make_url(dsn)
    if url.drivername in ('postgres', 'postgresql'):
        url = url.set(drivername='postgresql+psycopg')
    if url.drivername != 'postgresql+psycopg':
        raise ValueError('PostgreSQL with psycopg is required')
    return create_engine(url, pool_pre_ping=True, connect_args={
        'connect_timeout': 5,
        'options': '-c search_path=identity,pg_catalog -c lock_timeout=15000 -c statement_timeout=30000',
    })
