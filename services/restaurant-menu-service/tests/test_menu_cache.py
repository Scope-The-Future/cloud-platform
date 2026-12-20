from __future__ import annotations

import asyncio
import hashlib
import io
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from app.core.menu import MenuService
from app.core.service import ImageService
from app.infrastructure.cache import MenuCache

POINT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
DISH_ID = "22222222-2222-4222-8222-222222222222"
IMAGE_KEY = "Точка 1_Борщ"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def menu_payload(name: str = "Борщ") -> dict:
    return {
        "accepts_online_orders": True,
        "items": [
            {
                "dish_id": DISH_ID,
                "name": name,
                "price": "350.00",
                "image_key": IMAGE_KEY,
            }
        ],
    }


class FakeMenuRepository:
    def __init__(self, row: SimpleNamespace | None = None) -> None:
        self.row = row
        self.get_calls = 0

    async def get(self, session, point_id):
        self.get_calls += 1
        return self.row

    async def store(
        self,
        session,
        *,
        point_id,
        version,
        accepts_online_orders,
        payload,
    ):
        self.row = SimpleNamespace(
            point_id=point_id,
            version=version,
            accepts_online_orders=accepts_online_orders,
            payload=payload,
            updated_at=datetime.now(timezone.utc),
        )
        return self.row


class FakeImageService:
    def __init__(self) -> None:
        self.calls = 0

    async def resolve_many(self, session, *, point_id, image_keys, ttl=None):
        self.calls += 1
        return {
            "urls": {
                key: f"https://storage.test/{key}?X-Amz-Signature=test"
                for key in image_keys
            },
            "missing": [],
        }


class FakeMenuCache:
    def __init__(self) -> None:
        self.values: dict[uuid.UUID, dict] = {}
        self.invalidated: list[uuid.UUID] = []
        self.set_calls = 0

    async def get(self, point_id):
        return self.values.get(point_id)

    async def set(self, point_id, value):
        self.set_calls += 1
        self.values[point_id] = value

    async def invalidate(self, point_id):
        self.invalidated.append(point_id)
        self.values.pop(point_id, None)


def stored_row(version: int = 1, name: str = "Борщ") -> SimpleNamespace:
    return SimpleNamespace(
        point_id=POINT_ID,
        version=version,
        accepts_online_orders=True,
        payload={"accepts_online_orders": True, "items": menu_payload(name)["items"]},
        updated_at=datetime.now(timezone.utc),
    )


def test_menu_get_uses_cache_on_repeat_reads() -> None:
    repository = FakeMenuRepository(stored_row())
    images = FakeImageService()
    cache = FakeMenuCache()
    service = MenuService(repository, cache)

    first = asyncio.run(
        service.get(None, point_id=POINT_ID, image_service=images)
    )
    second = asyncio.run(
        service.get(None, point_id=POINT_ID, image_service=images)
    )

    assert second == first
    assert repository.get_calls == 1
    assert images.calls == 1
    assert cache.set_calls == 1
    assert first["items"][0]["image_url"].startswith("https://storage.test/")


def test_menu_store_invalidates_cache() -> None:
    repository = FakeMenuRepository(stored_row())
    images = FakeImageService()
    cache = FakeMenuCache()
    service = MenuService(repository, cache)

    asyncio.run(
        service.store(
            None,
            point_id=POINT_ID,
            version=1,
            payload=menu_payload(),
        )
    )
    assert cache.invalidated == [POINT_ID]

    asyncio.run(service.get(None, point_id=POINT_ID, image_service=images))
    assert images.calls == 1

    asyncio.run(
        service.store(
            None,
            point_id=POINT_ID,
            version=2,
            payload=menu_payload("Суп"),
        )
    )
    assert cache.invalidated == [POINT_ID, POINT_ID]
    assert cache.values == {}

    refreshed = asyncio.run(
        service.get(None, point_id=POINT_ID, image_service=images)
    )
    assert refreshed["version"] == 2
    assert refreshed["items"][0]["name"] == "Суп"
    assert images.calls == 2


def test_disabled_cache_is_a_no_op() -> None:
    cache = MenuCache(url="", ttl_seconds=300, presign_ttl_seconds=900)

    assert cache.enabled is False
    assert cache.ttl_seconds == 300
    assert asyncio.run(cache.get(POINT_ID)) is None
    asyncio.run(cache.set(POINT_ID, {"point_id": str(POINT_ID)}))
    asyncio.run(cache.invalidate(POINT_ID))
    asyncio.run(cache.close())


def test_cache_ttl_is_capped_below_presign_ttl() -> None:
    assert MenuCache(
        url="redis://unused", ttl_seconds=300, presign_ttl_seconds=120
    ).ttl_seconds == 90
    assert MenuCache(
        url="redis://unused", ttl_seconds=120, presign_ttl_seconds=900
    ).ttl_seconds == 120


def test_cache_roundtrip_and_expiry_configuration() -> None:
    class MemoryRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.ttl: int | None = None
            self.closed = False

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, ex=None):
            self.values[key] = value
            self.ttl = ex

        async def delete(self, key):
            self.values.pop(key, None)

        async def aclose(self):
            self.closed = True

    client = MemoryRedis()
    cache = MenuCache(url="redis://unused", ttl_seconds=300, presign_ttl_seconds=900)
    cache._client_instance = client  # type: ignore[assignment]
    value = {"point_id": str(POINT_ID), "version": 1, "items": [{"name": "Борщ"}]}

    asyncio.run(cache.set(POINT_ID, value))
    assert client.ttl == 300
    assert asyncio.run(cache.get(POINT_ID)) == value

    asyncio.run(cache.invalidate(POINT_ID))
    assert asyncio.run(cache.get(POINT_ID)) is None

    asyncio.run(cache.close())
    assert client.closed is True


def test_cache_failures_fall_back_to_database() -> None:
    class BrokenRedis:
        async def get(self, key):
            raise OSError("redis is down")

        async def set(self, key, value, ex=None):
            raise OSError("redis is down")

        async def delete(self, key):
            raise OSError("redis is down")

        async def aclose(self):
            pass

    cache = MenuCache(url="redis://unused", ttl_seconds=300, presign_ttl_seconds=900)
    cache._client_instance = BrokenRedis()  # type: ignore[assignment]
    repository = FakeMenuRepository(stored_row())
    images = FakeImageService()
    service = MenuService(repository, cache)

    first = asyncio.run(service.get(None, point_id=POINT_ID, image_service=images))
    second = asyncio.run(service.get(None, point_id=POINT_ID, image_service=images))

    assert first["items"][0]["dish_id"] == DISH_ID
    assert second["version"] == first["version"]
    assert second["items"][0]["dish_id"] == DISH_ID
    # Cache reads fail open, so both calls read PostgreSQL.
    assert repository.get_calls == 2
    assert images.calls == 2

    asyncio.run(cache.invalidate(POINT_ID))
    asyncio.run(cache.close())


def test_image_changes_invalidate_menu_cache() -> None:
    class FakeStorage:
        async def put_file(self, key, fileobj, content_type, size_bytes) -> None:
            fileobj.read(size_bytes)

        async def delete(self, key) -> None:
            return None

        def presign_get(self, key: str, ttl: int | None = None) -> str:
            return f"https://storage.test/{key}"

    class FakeImageRepository:
        async def upsert(self, session, **values):
            return None

        async def delete(self, session, point_id, image_key):
            return SimpleNamespace(image_key=image_key, object_key="old-key")

    cache = FakeMenuCache()
    service = ImageService(
        FakeStorage(),
        FakeImageRepository(),
        catalog_id=str(uuid.uuid4()),
        cache=cache,
    )
    data = PNG
    asyncio.run(
        service.store(
            None,
            point_id=POINT_ID,
            dish_id=uuid.UUID(DISH_ID),
            image_key=IMAGE_KEY,
            content_type="image/png",
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            declared_sha256="",
            head=data[:32],
            fileobj=io.BytesIO(data),
        )
    )
    assert cache.invalidated == [POINT_ID]

    asyncio.run(service.delete(None, point_id=POINT_ID, image_key=IMAGE_KEY))
    assert cache.invalidated == [POINT_ID, POINT_ID]
