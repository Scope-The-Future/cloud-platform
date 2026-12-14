import logging
from typing import Any, Protocol

from app.core.types import PendingEvent
from app.infrastructure.unit_of_work import UnitOfWork

log = logging.getLogger(__name__)


class JwksCache(Protocol):
    async def set_current(self, issuer: str, revision: str, snapshot: dict[str, Any]) -> None: ...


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
            await self._uow.keys.archive_expired()
            revision = await self._uow.keys.next_cache_revision()
            snapshot = {'keys': await self._uow.keys.active_public_keys(self._issuer)}
            exhausted = await self._uow.outbox.quarantine_exhausted(self._issuer)
        for event_id in exhausted:
            log.error('Outbox event dead-lettered: %s', event_id)
        # Cache outages do not block event delivery or key rotation.
        try:
            await self._cache.set_current(self._issuer, revision, snapshot)
        except Exception as error:
            log.warning('JWKS cache refresh failed (%s)', type(error).__name__)
        for _ in range(100):
            # Commit a short lease before contacting the broker. A crashed worker's
            # event is eligible again after available_at; confirms can be duplicated.
            async with self._uow.transaction():
                event = await self._uow.outbox.claim_rotation(self._issuer)
            if event is None:
                break
            try:
                await self._publisher.publish([event])
            except Exception as error:
                async with self._uow.transaction():
                    await self._uow.outbox.mark_failed(event, type(error).__name__)
                log.log(logging.ERROR if event.attempts >= 10 else logging.WARNING,
                        'Outbox event %s: attempt %s failed (%s)%s', event.id,
                        event.attempts, type(error).__name__,
                        '; dead-lettered' if event.attempts >= 10 else '')
            else:
                async with self._uow.transaction():
                    await self._uow.outbox.mark_published(event)
