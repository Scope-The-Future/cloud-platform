"""Configuration supplied by infrastructure; no environment files are loaded."""

import os
from pathlib import Path
from dataclasses import dataclass, field
from urllib.parse import quote

from sqlalchemy.engine import URL


def read_secret(name: str) -> str:
    """Accept a secret-manager environment value or a mounted secret file."""
    value, filename = os.getenv(name), os.getenv(f'{name}_FILE')
    if value and filename:
        raise ValueError(f'Set only {name} or {name}_FILE')
    if filename:
        value = Path(filename).read_text().rstrip('\r\n')
    if not value:
        raise ValueError(f'{name} or {name}_FILE is required')
    return value


def read_database_url() -> str:
    """Use an explicit DSN or the existing infra PostgreSQL connection settings."""
    if os.getenv('DATABASE_URL') or os.getenv('DATABASE_URL_FILE'):
        return read_secret('DATABASE_URL')
    return URL.create(
        'postgresql+asyncpg', username=read_secret('POSTGRES_USER'),
        password=read_secret('POSTGRES_PASSWORD'), host=os.getenv('POSTGRES_HOST', 'postgres'),
        port=int(os.getenv('POSTGRES_PORT', '5432')), database=read_secret('POSTGRES_DB'),
    ).render_as_string(hide_password=False)


def read_rabbitmq_url() -> str:
    """Percent-encode the credentials and vhost from infra's existing RabbitMQ."""
    if os.getenv('RABBITMQ_URL') or os.getenv('RABBITMQ_URL_FILE'):
        return read_secret('RABBITMQ_URL')
    username = quote(read_secret('RABBITMQ_USER'), safe='')
    password = quote(read_secret('RABBITMQ_PASSWORD'), safe='')
    host = os.getenv('RABBITMQ_HOST', 'rabbitmq')
    port = int(os.getenv('RABBITMQ_PORT', '5672'))
    vhost = quote(os.getenv('RABBITMQ_VHOST', '/'), safe='')
    return f'amqp://{username}:{password}@{host}:{port}/{vhost}'


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    issuer: str
    audience: str
    encryption_id: str
    encryption_key: str = field(repr=False)
    redis_url: str = field(repr=False)
    rabbitmq_url: str = field(repr=False)
    grace_days: int = 7

    def __post_init__(self) -> None:
        if self.grace_days < 1:
            raise ValueError('KEY_GRACE_DAYS must be positive')

    @classmethod
    def from_environment(cls) -> 'Settings':
        names = (
            'JWT_ISSUER', 'JWT_AUDIENCE', 'KEY_ENCRYPTION_ID',
            'KEY_ENCRYPTION_KEY', 'REDIS_URL',
        )
        values = {name: read_secret(name) for name in names}
        for name, value in values.items():
            if not value:
                raise ValueError(f'{name} is required')
        return cls(
            database_url=read_database_url(), issuer=values['JWT_ISSUER'],
            audience=values['JWT_AUDIENCE'], encryption_id=values['KEY_ENCRYPTION_ID'],
            encryption_key=values['KEY_ENCRYPTION_KEY'], redis_url=values['REDIS_URL'],
            rabbitmq_url=read_rabbitmq_url(), grace_days=int(os.getenv('KEY_GRACE_DAYS', '7')),
        )
