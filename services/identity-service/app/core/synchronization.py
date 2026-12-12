from typing import Any, Protocol

from app.core.types import PendingEvent
from app.infrastructure.unit_of_work import UnitOfWork


class JwksCache(Protocol):
    async def set_current(self, snapshot: dict[str, Any]) -> None: ...


class EventPublisher(Protocol):
    async def publish(self, events: list[PendingEvent]) -> None: ...


class SynchronizationService:
    def __init__(self, unit_of_work: UnitOfWork, issuer: str, cache: JwksCache, publisher: EventPublisher) -> None:
        self._uow = unit_of_work
        self._issuer = issuer
        self._cache = cache
        self._publisher = publisher

    async def synchronize(self) -> None:
        async with self._uow.transaction():
            # Keep the existing shared rotation lock until cache/publication finish:
            # an older snapshot must not overwrite JWKS after a concurrent rotation.
            # Broker confirms precede the DB commit; retries can therefore duplicate
            # events, and consumers still deduplicate by event id (at least once).
            await self._uow.keys.lock_rotation()
            await self._uow.keys.archive_expired()
            snapshot = {'keys': await self._uow.keys.active_public_keys(self._issuer)}
            await self._cache.set_current(snapshot)
            events = await self._uow.outbox.pending_rotations_for_update()
            if events:
                await self._publisher.publish(events)
                await self._uow.outbox.mark_published(events)
