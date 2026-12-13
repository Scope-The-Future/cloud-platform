import ssl
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine


def tls_options(query: dict[str, Any]) -> ssl.SSLContext | str | bool | None:
    """Consume libpq TLS parameters instead of forwarding unsupported asyncpg kwargs."""
    mode = query.pop('sslmode', None)
    root = query.pop('sslrootcert', None)
    cert = query.pop('sslcert', None)
    key = query.pop('sslkey', None)
    if bool(cert) != bool(key):
        raise ValueError('sslcert and sslkey must be supplied together')
    if mode is None and not any((root, cert, key)):
        return None
    mode = mode or 'verify-full'
    if mode not in {'disable', 'allow', 'prefer', 'require', 'verify-ca', 'verify-full'}:
        raise ValueError('Unsupported sslmode')
    if mode in {'disable', 'allow', 'prefer'}:
        if any((root, cert, key)):
            raise ValueError('Certificate parameters require sslmode=require, verify-ca or verify-full')
        return False if mode == 'disable' else mode
    if mode == 'require' and root is None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    else:
        context = ssl.create_default_context(cafile=root)
        context.check_hostname = mode == 'verify-full'
    if cert:
        context.load_cert_chain(certfile=cert, keyfile=key)
    return context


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
    tls = tls_options(query)
    if tls is not None:
        connect_args['ssl'] = tls
    url = url.set(drivername='postgresql+asyncpg', query=query)
    return create_async_engine(
        url, pool_pre_ping=True, hide_parameters=True, connect_args=connect_args,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
