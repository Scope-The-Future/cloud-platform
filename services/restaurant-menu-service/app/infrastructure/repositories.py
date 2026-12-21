from __future__ import annotations

import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import MenuImage, PointMenu


class MenuImageRepository:
    async def get(
        self,
        session: AsyncSession,
        point_id: uuid.UUID,
        image_key: str,
    ) -> MenuImage | None:
        result = await session.execute(
            select(MenuImage).where(
                MenuImage.point_id == point_id,
                MenuImage.image_key == image_key,
            )
        )
        return result.scalar_one_or_none()

    async def _get_for_update(
        self,
        session: AsyncSession,
        point_id: uuid.UUID,
        image_key: str,
    ) -> MenuImage | None:
        result = await session.execute(
            select(MenuImage)
            .where(MenuImage.point_id == point_id, MenuImage.image_key == image_key)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        session: AsyncSession,
        *,
        image_id: uuid.UUID,
        asset_id: uuid.UUID,
        point_id: uuid.UUID,
        image_key: str,
        dish_id: uuid.UUID,
        bucket: str,
        object_key: str,
        content_type: str,
        size_bytes: int,
        sha256: str,
    ) -> str | None:
        """Store the binding and return the previous object key, if any."""
        # ``SELECT ... FOR UPDATE`` does not lock a row that does not exist yet,
        # so two first-time uploads for the same key could both insert and one
        # would hit the unique constraint. A transaction-scoped advisory lock
        # serialises them without a separate locks table.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"{point_id}:{image_key}"},
        )
        current = await self._get_for_update(session, point_id, image_key)
        previous_key = current.object_key if current is not None else None

        if current is None:
            current = MenuImage(
                image_id=image_id,
                point_id=point_id,
                image_key=image_key,
            )
            session.add(current)

        current.asset_id = asset_id
        current.dish_id = dish_id
        current.bucket = bucket
        current.object_key = object_key
        current.content_type = content_type
        current.size_bytes = size_bytes
        current.sha256 = sha256
        await session.commit()
        return previous_key

    async def delete(
        self,
        session: AsyncSession,
        point_id: uuid.UUID,
        image_key: str,
    ) -> MenuImage | None:
        current = await self._get_for_update(session, point_id, image_key)
        if current is None:
            return None
        await session.delete(current)
        await session.commit()
        return current

    async def get_many(
        self,
        session: AsyncSession,
        point_id: uuid.UUID,
        image_keys: list[str],
    ) -> dict[str, MenuImage]:
        if not image_keys:
            return {}
        result = await session.execute(
            select(MenuImage).where(
                MenuImage.point_id == point_id,
                MenuImage.image_key.in_(image_keys),
            )
        )
        return {row.image_key: row for row in result.scalars()}


class PointMenuRepository:
    async def list_points(self, session: AsyncSession) -> list[PointMenu]:
        result = await session.execute(select(PointMenu).order_by(PointMenu.point_id).limit(1000))
        return list(result.scalars())

    async def get(
        self,
        session: AsyncSession,
        point_id: uuid.UUID,
    ) -> PointMenu | None:
        result = await session.execute(
            select(PointMenu).where(PointMenu.point_id == point_id)
        )
        return result.scalar_one_or_none()

    async def get_for_update(
        self,
        session: AsyncSession,
        point_id: uuid.UUID,
    ) -> PointMenu | None:
        result = await session.execute(
            select(PointMenu)
            .where(PointMenu.point_id == point_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def store(
        self,
        session: AsyncSession,
        *,
        point_id: uuid.UUID,
        version: int,
        accepts_online_orders: bool,
        payload: dict,
    ) -> PointMenu:
        # A row that does not exist yet cannot be locked, so serialise
        # concurrent first snapshots for the same point.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"menu:{point_id}"},
        )
        current = await self.get_for_update(session, point_id)
        if current is None:
            current = PointMenu(point_id=point_id)
            session.add(current)
        current.version = version
        current.accepts_online_orders = accepts_online_orders
        current.payload = payload
        await session.commit()
        await session.refresh(current)
        return current
