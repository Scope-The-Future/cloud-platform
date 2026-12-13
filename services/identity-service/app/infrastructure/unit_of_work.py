from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, StorageError
from app.infrastructure.repositories import (
    AccessRepository, AuditRepository, BootstrapRepository, OutboxRepository, SigningKeyRepository,
)


class UnitOfWork:
    """Give use-cases transaction boundaries without exposing the SQLAlchemy session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.keys = SigningKeyRepository(session)
        self.outbox = OutboxRepository(session)
        self.audit = AuditRepository(session)
        self.access = AccessRepository(session)
        self.bootstrap = BootstrapRepository(session)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        try:
            async with self._session.begin():
                yield
        except IntegrityError as error:
            raise ConflictError('Database constraint violation') from error
        except (SQLAlchemyError, OSError, TimeoutError) as error:
            raise StorageError('Database operation failed') from error
