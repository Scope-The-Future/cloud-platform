from __future__ import annotations

import hashlib
import tempfile
import uuid
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_internal
from app.core.config import settings
from app.core.errors import ApiError
from app.core.keys import validate_image_key
from app.core.menu import MenuService
from app.core.service import ImageService
from app.db.database import get_database_session
from app.infrastructure.cache import get_menu_cache
from app.infrastructure.repositories import (
    MenuImageRepository,
    PointMenuRepository,
)
from app.infrastructure.storage import Storage

router = APIRouter()


@lru_cache(maxsize=1)
def get_image_service() -> ImageService:
    return ImageService(Storage(), MenuImageRepository(), cache=get_menu_cache())


@lru_cache(maxsize=1)
def get_menu_service() -> MenuService:
    return MenuService(PointMenuRepository(), get_menu_cache())


class ResolveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    point_id: uuid.UUID = Field(alias="pointId")
    image_keys: list[str] = Field(alias="imageKeys", min_length=1, max_length=200)


async def _read_limited(request: Request, max_bytes: int):
    """Buffer the raw body in a spooled file, enforcing the size limit."""
    spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    digest = hashlib.sha256()
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise ApiError(413, "too_large", f"File exceeds {max_bytes} bytes")
            digest.update(chunk)
            spool.write(chunk)
        if total == 0:
            raise ApiError(400, "invalid_request", "Request body is empty")
        spool.seek(0)
        head = spool.read(32)
        spool.seek(0)
        return spool, total, digest.hexdigest(), head
    except Exception:
        spool.close()
        raise


@router.put(
    "/internal/v1/points/{point_id}/images/{image_key:path}",
    dependencies=[Depends(require_internal)],
)
async def upload_image(
    point_id: uuid.UUID,
    image_key: str,
    request: Request,
    x_dish_id: str = Header(default=""),
    x_content_sha256: str = Header(default=""),
    session: AsyncSession = Depends(get_database_session),
    service: ImageService = Depends(get_image_service),
) -> dict:
    key = validate_image_key(image_key)
    try:
        dish_id = uuid.UUID(x_dish_id)
    except (ValueError, AttributeError) as error:
        raise ApiError(400, "invalid_request", "X-Dish-Id must be a UUID") from error

    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise ApiError(
            400,
            "invalid_content_type",
            "Content-Type must be image/jpeg, image/png or image/webp",
        )

    spool, size, digest, head = await _read_limited(request, settings.max_upload_bytes)
    try:
        return await service.store(
            session,
            point_id=point_id,
            dish_id=dish_id,
            image_key=key,
            content_type=content_type,
            size_bytes=size,
            sha256=digest,
            declared_sha256=x_content_sha256,
            head=head,
            fileobj=spool,
        )
    finally:
        spool.close()


@router.get(
    "/internal/v1/points/{point_id}/images/{image_key:path}",
    dependencies=[Depends(require_internal)],
)
async def resolve_image(
    point_id: uuid.UUID,
    image_key: str,
    ttl: int | None = Query(default=None, ge=60, le=3600),
    session: AsyncSession = Depends(get_database_session),
    service: ImageService = Depends(get_image_service),
) -> dict:
    return await service.resolve(
        session,
        point_id=point_id,
        image_key=validate_image_key(image_key),
        ttl=ttl,
    )


@router.post(
    "/internal/v1/menu/assets/resolve",
    dependencies=[Depends(require_internal)],
)
async def resolve_images(
    body: ResolveRequest,
    session: AsyncSession = Depends(get_database_session),
    service: ImageService = Depends(get_image_service),
) -> dict:
    keys = [validate_image_key(key) for key in body.image_keys]
    return await service.resolve_many(
        session,
        point_id=body.point_id,
        image_keys=keys,
    )


@router.delete(
    "/internal/v1/points/{point_id}/images/{image_key:path}",
    dependencies=[Depends(require_internal)],
)
async def delete_image(
    point_id: uuid.UUID,
    image_key: str,
    session: AsyncSession = Depends(get_database_session),
    service: ImageService = Depends(get_image_service),
) -> dict:
    return await service.delete(
        session,
        point_id=point_id,
        image_key=validate_image_key(image_key),
    )


class MenuSnapshotRequest(BaseModel):
    version: int = Field(default=0, ge=0)
    payload: dict[str, Any]


@router.put(
    "/internal/v1/points/{point_id}/menu",
    dependencies=[Depends(require_internal)],
)
async def store_menu(
    point_id: uuid.UUID,
    body: MenuSnapshotRequest,
    session: AsyncSession = Depends(get_database_session),
    service: MenuService = Depends(get_menu_service),
) -> dict:
    return await service.store(
        session,
        point_id=point_id,
        version=body.version,
        payload=body.payload,
    )


@router.get("/api/v1/points", dependencies=[Depends(require_internal)])
async def list_points(session: AsyncSession = Depends(get_database_session)) -> dict:
    points = await PointMenuRepository().list_points(session)
    return {"points": [{"id": str(point.point_id),
                        "accepts_online_orders": point.accepts_online_orders}
                       for point in points]}


@router.get(
    "/api/v1/points/{point_id}/menu",
    dependencies=[Depends(require_internal)],
)
async def get_menu(
    point_id: uuid.UUID,
    session: AsyncSession = Depends(get_database_session),
    service: MenuService = Depends(get_menu_service),
    image_service: ImageService = Depends(get_image_service),
) -> dict:
    # The point is the source of truth for the menu. Image URLs are resolved
    # here so consumers do not need MinIO credentials.
    return await service.get(
        session,
        point_id=point_id,
        image_service=image_service,
    )
