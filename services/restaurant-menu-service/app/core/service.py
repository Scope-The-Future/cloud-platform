from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import BinaryIO

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ApiError
from app.core.keys import build_object_key, validate_image_key
from app.core.validation import validate_image_bytes
from app.infrastructure.cache import MenuCache
from app.infrastructure.repositories import MenuImageRepository
from app.infrastructure.storage import Storage

log = logging.getLogger("restaurant-menu-service")


class ImageService:
    def __init__(
        self,
        storage: Storage,
        repository: MenuImageRepository,
        *,
        catalog_id: str = settings.catalog_id,
        bucket: str = settings.minio_bucket,
        cache: MenuCache | None = None,
    ) -> None:
        self._storage = storage
        self._repository = repository
        self._catalog_id = catalog_id
        self._bucket = bucket
        self._cache = cache

    async def store(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        dish_id: uuid.UUID,
        image_key: str,
        content_type: str,
        size_bytes: int,
        sha256: str,
        declared_sha256: str,
        head: bytes,
        fileobj: BinaryIO,
    ) -> dict:
        validate_image_bytes(head, content_type)
        if declared_sha256 and declared_sha256.lower() != sha256:
            raise ApiError(409, "checksum_mismatch", "sha256 does not match the uploaded file")

        asset_id = uuid.uuid4()
        object_key = build_object_key(
            self._catalog_id, str(dish_id), str(asset_id), content_type
        )
        binding_id = uuid.uuid4()

        await self._storage.put_file(object_key, fileobj, content_type, size_bytes)
        try:
            previous_key = await self._repository.upsert(
                session,
                image_id=binding_id,
                asset_id=asset_id,
                point_id=point_id,
                image_key=image_key,
                dish_id=dish_id,
                bucket=self._bucket,
                object_key=object_key,
                content_type=content_type,
                size_bytes=size_bytes,
                sha256=sha256,
            )
        except IntegrityError as error:
            await self._safe_delete(object_key)
            raise ApiError(
                409,
                "image_key_conflict",
                "Another upload for this imageKey won the race, retry",
            ) from error
        except Exception:
            # The DB is the source of truth. Do not leave an object that no row
            # points to; cleanup would remove it later, but deleting is cheaper.
            await self._safe_delete(object_key)
            raise

        if previous_key and previous_key != object_key:
            await self._safe_delete(previous_key, warning="replaced")

        # Cached menus contain presigned URLs for the previous object key.
        await self._invalidate_menu(point_id)

        return {
            "assetId": str(asset_id),
            "imageKey": image_key,
            "dishId": str(dish_id),
            "contentType": content_type,
            "sizeBytes": size_bytes,
            "sha256": sha256,
            "imageUrl": self._storage.presign_get(object_key),
        }

    async def _safe_delete(self, object_key: str, warning: str = "orphan") -> None:
        try:
            await self._storage.delete(object_key)
        except ApiError:
            log.warning("failed to delete %s object %s", warning, object_key)

    async def delete(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        image_key: str,
    ) -> dict:
        row = await self._repository.delete(session, point_id, image_key)
        if row is None:
            raise ApiError(404, "asset_not_found", "Image is not registered for this point")
        await self._safe_delete(row.object_key, warning="deleted")
        await self._invalidate_menu(point_id)
        return {"imageKey": row.image_key, "deleted": True}

    async def _invalidate_menu(self, point_id: uuid.UUID) -> None:
        if self._cache is not None:
            await self._cache.invalidate(point_id)

    async def resolve(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        image_key: str,
        ttl: int | None = None,
    ) -> dict:
        row = await self._repository.get(session, point_id, image_key)
        if row is None:
            raise ApiError(404, "asset_not_found", "Image is not registered for this point")
        ttl = ttl or settings.presign_ttl_seconds
        return {
            "assetId": str(row.asset_id),
            "imageKey": row.image_key,
            "dishId": str(row.dish_id),
            "contentType": row.content_type,
            "sizeBytes": row.size_bytes,
            "sha256": row.sha256,
            "url": self._storage.presign_get(row.object_key, ttl),
            "expiresAt": (
                datetime.now(timezone.utc) + timedelta(seconds=ttl)
            ).isoformat().replace("+00:00", "Z"),
        }

    async def resolve_many(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        image_keys: list[str],
        ttl: int | None = None,
    ) -> dict:
        rows = await self._repository.get_many(session, point_id, image_keys)
        ttl = ttl or settings.presign_ttl_seconds
        urls = {
            key: self._storage.presign_get(row.object_key, ttl)
            for key, row in rows.items()
        }
        # Objects under seed/ are shared demo assets. All other keys require
        # a point-scoped binding and must never expose arbitrary bucket objects.
        for key in image_keys:
            if key in urls or not key.startswith("seed/"):
                continue
            try:
                validate_image_key(key)
            except ApiError:
                continue
            if await self._storage.exists(key):
                urls[key] = self._storage.presign_get(key, ttl)
        return {
            "urls": urls,
            "missing": [key for key in image_keys if key not in urls],
        }
