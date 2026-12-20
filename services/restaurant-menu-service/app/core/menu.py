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
from app.infrastructure.cache import MenuCache
from app.infrastructure.repositories import PointMenuRepository
from app.db.models import PointMenu

MAX_ITEMS = 1000


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def _first_present(raw: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def normalize_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_menu", "payload must be an object")
    items = payload.get("items")
    if items is None:
        items = payload.get("dishes")
    if not isinstance(items, list) or not items:
        raise ApiError(400, "invalid_menu", "payload.items must be a non-empty list")
    if len(items) > MAX_ITEMS:
        raise ApiError(400, "invalid_menu", f"at most {MAX_ITEMS} dishes are allowed")

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise ApiError(400, "invalid_menu", "each dish must be an object")
        dish_id = str(
            _first_present(raw, "dish_id", "dishId", "id") or ""
        ).strip()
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

        availability = raw.get("availability")
        if not isinstance(availability, dict):
            availability = {}

        image_key = _first_present(raw, "image_key", "imageKey")
        if image_key is not None:
            image_key = str(image_key).strip()
            item["image_key"] = (
                validate_image_key(image_key) if image_key else None
            )

        # The local application (MenuDto/DishFullDto/DishAvailabilityDto)
        # uses camelCase and different names for several fields. Keep the
        # original keys and add the snake_case aliases used by consumers.
        base_price = _first_present(raw, "base_price", "price", "basePrice")
        if base_price is not None and "base_price" not in item:
            item["base_price"] = base_price
        local_price = _first_present(
            raw, "local_price", "localPrice"
        )
        if local_price is None:
            local_price = _first_present(
                availability, "local_price", "localPrice"
            )
        if local_price is None and "price" in raw:
            local_price = raw["price"]
        if local_price is not None and "local_price" not in item:
            item["local_price"] = local_price

        for canonical, aliases in (
            ("can_deliver", ("can_deliver", "canDeliver")),
            ("stop_list", ("stop_list", "stopList")),
            ("is_available", ("is_available", "isAvailable")),
        ):
            value = _first_present(raw, *aliases)
            if value is None:
                value = _first_present(availability, *aliases)
            if value is not None and canonical not in item:
                item[canonical] = value

        modifiers = _first_present(raw, "modifier_options", "modifierOptions")
        if isinstance(modifiers, list):
            normalized_modifiers: list[dict[str, Any]] = []
            for modifier in modifiers:
                if not isinstance(modifier, dict):
                    continue
                option = dict(modifier)
                option_id = _first_present(
                    modifier, "option_id", "optionId", "id"
                )
                if option_id is not None:
                    option["option_id"] = str(option_id)
                    option.setdefault("id", str(option_id))
                price_delta = _first_present(
                    modifier, "price_delta", "priceDelta"
                )
                if price_delta is not None:
                    option["price_delta"] = price_delta
                normalized_modifiers.append(option)
            item["modifier_options"] = normalized_modifiers

        normalized.append(item)

    result = dict(payload)
    result["items"] = normalized
    accepts_online_orders = _first_present(
        payload, "accepts_online_orders", "acceptsOnlineOrders"
    )
    result["accepts_online_orders"] = bool(
        True if accepts_online_orders is None else accepts_online_orders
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
    def __init__(
        self,
        repository: PointMenuRepository,
        cache: MenuCache | None = None,
    ) -> None:
        self._repository = repository
        self._cache = cache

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
        await self._invalidate(point_id)
        return _summary(row, len(normalized["items"]), stored=True)

    async def get(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        image_service: ImageService,
    ) -> dict[str, Any]:
        if self._cache is not None:
            cached = await self._cache.get(point_id)
            if cached is not None:
                return cached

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
        response = {
            "point_id": str(row.point_id),
            "version": row.version,
            "accepts_online_orders": row.accepts_online_orders,
            "updated_at": _iso(row.updated_at),
            "items": items,
        }
        if self._cache is not None:
            await self._cache.set(point_id, response)
        return response

    async def _invalidate(self, point_id: uuid.UUID) -> None:
        if self._cache is not None:
            await self._cache.invalidate(point_id)
