"""Menu snapshots pushed by the point application.

The point owns its menu: it sends a snapshot over the gateway WebSocket and
the cloud stores it verbatim. Only the fields other services depend on are
validated here: dish identifiers, image keys and the online-order flag.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.keys import validate_image_key
from app.core.service import ImageService
from app.infrastructure.repositories import PointMenuRepository
from app.db.models import PointMenu

MAX_ITEMS = 1000


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def normalize_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_menu", "payload must be an object")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ApiError(400, "invalid_menu", "payload.items must be a non-empty list")
    if len(items) > MAX_ITEMS:
        raise ApiError(400, "invalid_menu", f"at most {MAX_ITEMS} dishes are allowed")

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise ApiError(400, "invalid_menu", "each dish must be an object")
        dish_id = str(raw.get("dish_id") or raw.get("id") or "").strip()
        try:
            uuid.UUID(dish_id)
        except (ValueError, AttributeError) as error:
            raise ApiError(
                400,
                "invalid_menu",
                "dish_id must be a UUID",
            ) from error
        if dish_id in seen:
            raise ApiError(400, "invalid_menu", "dish_id must be unique")
        seen.add(dish_id)

        item = dict(raw)
        item["dish_id"] = dish_id
        image_key = item.get("image_key")
        if image_key is not None:
            item["image_key"] = validate_image_key(str(image_key))

        # The local application names the price differently from the order
        # service. Keep the original key and provide both aliases.
        if "base_price" not in item and "price" in item:
            item["base_price"] = item["price"]
        if "local_price" not in item and "price" in item:
            item["local_price"] = item["price"]
        normalized.append(item)

    result = dict(payload)
    result["items"] = normalized
    result["accepts_online_orders"] = bool(
        payload.get("accepts_online_orders", True)
    )
    return result


def _summary(row: PointMenu, items: int, stored: bool) -> dict[str, Any]:
    return {
        "point_id": str(row.point_id),
        "version": row.version,
        "accepts_online_orders": row.accepts_online_orders,
        "updated_at": _iso(row.updated_at),
        "items": items,
        "stored": stored,
    }


class MenuService:
    def __init__(self, repository: PointMenuRepository) -> None:
        self._repository = repository

    async def store(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        version: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        normalized = normalize_snapshot(payload)
        current = await self._repository.get(session, point_id)
        if current is not None:
            if version and current.version > version:
                raise ApiError(
                    409,
                    "stale_menu",
                    "a newer menu version is already stored",
                )
            if current.version == version and current.payload == normalized:
                return _summary(
                    current,
                    len(normalized["items"]),
                    stored=False,
                )

        row = await self._repository.store(
            session,
            point_id=point_id,
            version=version,
            accepts_online_orders=normalized["accepts_online_orders"],
            payload=normalized,
        )
        return _summary(row, len(normalized["items"]), stored=True)

    async def get(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        image_service: ImageService,
    ) -> dict[str, Any]:
        row = await self._repository.get(session, point_id)
        if row is None:
            raise ApiError(404, "menu_not_found", "Menu is not registered for this point")

        payload = dict(row.payload or {})
        items = [
            dict(item)
            for item in payload.get("items", [])
            if isinstance(item, dict)
        ]
        image_keys = sorted(
            {
                item["image_key"]
                for item in items
                if isinstance(item.get("image_key"), str)
            }
        )
        urls: dict[str, str] = {}
        if image_keys:
            resolved = await image_service.resolve_many(
                session,
                point_id=point_id,
                image_keys=image_keys,
            )
            urls = resolved.get("urls", {})

        expires_at = _iso(
            datetime.now(timezone.utc)
            + timedelta(seconds=settings.presign_ttl_seconds)
        )
        for item in items:
            key = item.get("image_key")
            url = urls.get(key) if isinstance(key, str) else None
            item["image_url"] = url
            if url:
                item["image_url_expires_at"] = expires_at

        payload["items"] = items
        return {
            "point_id": str(row.point_id),
            "version": row.version,
            "accepts_online_orders": row.accepts_online_orders,
            "updated_at": _iso(row.updated_at),
            "items": items,
        }
