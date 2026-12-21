"""Redis-backed cache for resolved point menus.

The cache stores the complete response of ``GET /api/v1/points/{id}/menu``
together with presigned image URLs. Its TTL is capped below the presign TTL so
a cached response never hands out a URL that is about to expire. Redis is
optional for correctness: every operation fails open to PostgreSQL.
"""

from __future__ import annotations

import json
import logging
import uuid
from functools import lru_cache
from typing import Any

from redis.asyncio import Redis

from app.core.config import settings

log = logging.getLogger("restaurant-menu-service")

KEY_PREFIX = "restaurant-menu:point:"


class MenuCache:
    def __init__(
        self,
        *,
        url: str | None = None,
        ttl_seconds: int | None = None,
        presign_ttl_seconds: int | None = None,
    ) -> None:
        self._url = (settings.redis_url if url is None else url).strip()
        self._ttl_seconds = (
            settings.menu_cache_ttl_seconds if ttl_seconds is None else ttl_seconds
        )
        self._presign_ttl_seconds = (
            settings.presign_ttl_seconds
            if presign_ttl_seconds is None
            else presign_ttl_seconds
        )
        self._client_instance: Redis | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._url)

    @property
    def ttl_seconds(self) -> int:
        # Leave a safety margin before the presigned URL expires so clients
        # always receive a link that remains valid for a meaningful time.
        margin = min(60, max(0, self._presign_ttl_seconds // 4))
        ceiling = max(1, self._presign_ttl_seconds - margin)
        return max(1, min(self._ttl_seconds, ceiling))

    @staticmethod
    def key(point_id: uuid.UUID) -> str:
        return f"{KEY_PREFIX}{point_id}"

    def _client(self) -> Redis:
        if self._client_instance is None:
            self._client_instance = Redis.from_url(
                self._url,
                socket_timeout=1.0,
                socket_connect_timeout=1.0,
                decode_responses=True,
            )
        return self._client_instance

    async def get(self, point_id: uuid.UUID) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        try:
            raw = await self._client().get(self.key(point_id))
        except Exception as error:  # fail open: PostgreSQL remains authoritative
            log.warning("menu cache read failed for %s: %s", point_id, error)
            return None
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError) as error:
            log.warning("menu cache decode failed for %s: %s", point_id, error)
            return None
        return value if isinstance(value, dict) else None

    async def set(self, point_id: uuid.UUID, value: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            await self._client().set(
                self.key(point_id),
                json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                ex=self.ttl_seconds,
            )
        except Exception as error:
            log.warning("menu cache write failed for %s: %s", point_id, error)

    async def invalidate(self, point_id: uuid.UUID) -> None:
        if not self.enabled:
            return
        try:
            await self._client().delete(self.key(point_id))
        except Exception as error:
            log.warning("menu cache invalidate failed for %s: %s", point_id, error)

    async def close(self) -> None:
        client = self._client_instance
        self._client_instance = None
        if client is None:
            return
        try:
            await client.aclose()
        except Exception as error:
            log.warning("menu cache close failed: %s", error)


@lru_cache(maxsize=1)
def get_menu_cache() -> MenuCache:
    return MenuCache()


async def close_menu_cache() -> None:
    if get_menu_cache.cache_info().currsize:
        await get_menu_cache().close()
