"""Configuration supplied by infrastructure; no environment files are loaded."""

import os
from pathlib import Path
from dataclasses import dataclass, field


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
            'DATABASE_URL', 'JWT_ISSUER', 'JWT_AUDIENCE', 'KEY_ENCRYPTION_ID',
            'KEY_ENCRYPTION_KEY', 'REDIS_URL', 'RABBITMQ_URL',
        )
        values = {name: read_secret(name) for name in names}
        for name, value in values.items():
            if not value:
                raise ValueError(f'{name} is required')
        return cls(
            database_url=values['DATABASE_URL'], issuer=values['JWT_ISSUER'],
            audience=values['JWT_AUDIENCE'], encryption_id=values['KEY_ENCRYPTION_ID'],
            encryption_key=values['KEY_ENCRYPTION_KEY'], redis_url=values['REDIS_URL'],
            rabbitmq_url=values['RABBITMQ_URL'], grace_days=int(os.getenv('KEY_GRACE_DAYS', '7')),
        )
