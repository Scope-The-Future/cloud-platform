from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from urllib.parse import quote

from app.core.service import ImageService
from app.db.database import get_database_session
from app.api.routes import get_image_service
from app.main import app

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
POINT_ID = "11111111-1111-4111-8111-111111111111"
DISH_ID = "22222222-2222-4222-8222-222222222222"
IMAGE_KEY = "Точка 1_Борщ"


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted: list[str] = []

    async def put_file(self, key, fileobj, content_type, size_bytes) -> None:
        data = fileobj.read(size_bytes)
        assert len(data) == size_bytes
        self.objects[key] = (data, content_type)

    async def delete(self, key) -> None:
        self.deleted.append(key)
        self.objects.pop(key, None)

    async def head_bucket(self) -> None:
        return None

    async def exists(self, key: str) -> bool:
        return key in self.objects

    def presign_get(self, key: str, ttl: int | None = None) -> str:
        return f"https://storage.test/{key}?X-Amz-Signature=test"


class FakeRepository:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], SimpleNamespace] = {}

    async def get(self, session, point_id, image_key):
        return self.rows.get((str(point_id), image_key))

    async def upsert(self, session, **values):
        key = (str(values["point_id"]), values["image_key"])
        previous = self.rows.get(key)
        previous_key = previous.object_key if previous is not None else None
        payload = dict(values)
        payload["image_id"] = previous.image_id if previous is not None else values["image_id"]
        self.rows[key] = SimpleNamespace(**payload)
        return previous_key

    async def delete(self, session, point_id, image_key):
        return self.rows.pop((str(point_id), image_key), None)

    async def get_many(self, session, point_id, image_keys):
        return {
            key: self.rows[(str(point_id), key)]
            for key in image_keys
            if (str(point_id), key) in self.rows
        }


@pytest.fixture()
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture()
def repository() -> FakeRepository:
    return FakeRepository()


@pytest.fixture()
def client(storage: FakeStorage, repository: FakeRepository):
    async def session():
        yield None

    service = ImageService(storage, repository, catalog_id=str(uuid.uuid4()))
    app.dependency_overrides[get_database_session] = session
    app.dependency_overrides[get_image_service] = lambda: service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def upload_url(image_key: str = IMAGE_KEY) -> str:
    return f"/internal/v1/points/{POINT_ID}/images/{quote(image_key, safe='')}"


def put_image(client: TestClient, data: bytes = PNG, **headers) -> object:
    base_headers = {
        "Content-Type": "image/png",
        "X-Dish-Id": DISH_ID,
        "X-Internal-Token": "test-internal-token",
    }
    base_headers.update(headers)
    return client.put(upload_url(), content=data, headers=base_headers)


def test_upload_binds_key_and_returns_presigned_url(
    client: TestClient,
    storage: FakeStorage,
    repository: FakeRepository,
) -> None:
    response = put_image(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["imageKey"] == IMAGE_KEY
    assert body["dishId"] == DISH_ID
    assert body["contentType"] == "image/png"
    assert body["sizeBytes"] == len(PNG)
    assert body["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert body["imageUrl"].startswith("https://storage.test/catalog/")

    row = repository.rows[(POINT_ID, IMAGE_KEY)]
    assert row.object_key.startswith(f"catalog/")
    assert f"/dishes/{DISH_ID}/assets/" in row.object_key
    assert row.object_key.endswith("/original.png")
    assert row.bucket == "menu-assets"
    assert storage.objects[row.object_key][0] == PNG

    resolved = client.get(upload_url(), headers={"X-Internal-Token": "test-internal-token"})
    assert resolved.status_code == 200
    assert resolved.json()["assetId"] == body["assetId"]
    assert resolved.json()["url"].startswith("https://storage.test/")


def test_reupload_replaces_object_and_keeps_binding_id(
    client: TestClient,
    storage: FakeStorage,
    repository: FakeRepository,
) -> None:
    first = put_image(client).json()
    row_after_first = repository.rows[(POINT_ID, IMAGE_KEY)]
    binding_id = row_after_first.image_id
    first_key = row_after_first.object_key

    second = put_image(client, data=PNG + b"v2").json()
    row_after_second = repository.rows[(POINT_ID, IMAGE_KEY)]

    assert second["assetId"] != first["assetId"]
    assert row_after_second.image_id == binding_id
    assert row_after_second.object_key != first_key
    assert first_key in storage.deleted
    assert len(storage.objects) == 1


def test_image_key_with_slash_can_be_uploaded_and_read(client: TestClient) -> None:
    key = "seed/borsch.jpg"
    response = client.put(
        upload_url(key), content=PNG,
        headers={"Content-Type": "image/png", "X-Dish-Id": DISH_ID, "X-Internal-Token": "test-internal-token"},
    )
    assert response.status_code == 200, response.text
    response = client.get(upload_url(key), headers={"X-Internal-Token": "test-internal-token"})
    assert response.status_code == 200, response.text
    assert response.json()["imageKey"] == key


def test_rejects_wrong_magic_bytes(client: TestClient) -> None:
    response = put_image(client, data=b"not-an-image" * 10)
    assert response.status_code == 409
    assert response.json()["error_code"] == "invalid_magic_bytes"


def test_rejects_checksum_mismatch(client: TestClient) -> None:
    response = put_image(client, **{"X-Content-SHA256": "0" * 64})
    assert response.status_code == 409
    assert response.json()["error_code"] == "checksum_mismatch"


def test_rejects_oversized_body(client: TestClient) -> None:
    response = put_image(client, data=PNG + b"x" * 2048)
    assert response.status_code == 413
    assert response.json()["error_code"] == "too_large"


def test_requires_internal_token(client: TestClient) -> None:
    # DEV_MODE short-circuits auth only when no token is configured.
    from app.core.config import settings

    if settings.dev_mode and not settings.internal_token:
        pytest.skip("dev mode without a token disables auth")

    response = client.put(
        upload_url(),
        content=PNG,
        headers={"Content-Type": "image/png", "X-Dish-Id": DISH_ID},
    )
    assert response.status_code == 401
    assert response.json()["error_code"] == "unauthorized"


def test_batch_resolve_reports_missing(client: TestClient) -> None:
    put_image(client)
    response = client.post(
        "/internal/v1/menu/assets/resolve",
        json={"pointId": POINT_ID, "imageKeys": [IMAGE_KEY, "unknown"]},
        headers={"X-Internal-Token": "test-internal-token"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert IMAGE_KEY in body["urls"]
    assert body["missing"] == ["unknown"]


def test_batch_resolve_seed_objects_without_binding(client: TestClient, storage: FakeStorage) -> None:
    storage.objects["seed/borsch.jpg"] = (b"image", "image/jpeg")
    storage.objects["private/image.jpg"] = (b"private", "image/jpeg")
    response = client.post(
        "/internal/v1/menu/assets/resolve",
        json={"pointId": POINT_ID, "imageKeys": ["seed/borsch.jpg", "seed/missing.jpg", "private/image.jpg"]},
        headers={"X-Internal-Token": "test-internal-token"},
    )
    assert response.status_code == 200
    assert "seed/borsch.jpg" in response.json()["urls"]
    assert response.json()["missing"] == ["seed/missing.jpg", "private/image.jpg"]


def test_delete_removes_row_and_object(client: TestClient, storage: FakeStorage, repository: FakeRepository) -> None:
    put_image(client)
    response = client.delete(upload_url(), headers={"X-Internal-Token": "test-internal-token"})
    assert response.status_code == 200
    assert response.json() == {"imageKey": IMAGE_KEY, "deleted": True}
    assert repository.rows == {}
    assert storage.objects == {}

    missing = client.delete(upload_url(), headers={"X-Internal-Token": "test-internal-token"})
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "asset_not_found"
