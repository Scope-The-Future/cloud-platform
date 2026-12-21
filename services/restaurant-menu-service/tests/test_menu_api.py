from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.routes import get_image_service, get_menu_service
from app.core.menu import MenuService
from app.db.database import get_database_session
from app.main import app

POINT_ID = "11111111-1111-4111-8111-111111111111"
DISH_ID = "22222222-2222-4222-8222-222222222222"
IMAGE_KEY = "Точка 1_Борщ"
TOKEN = {"X-Internal-Token": "test-internal-token"}


class FakeMenuRepository:
    def __init__(self) -> None:
        self.rows: dict[str, SimpleNamespace] = {}

    async def get(self, session, point_id):
        return self.rows.get(str(point_id))

    async def store(
        self,
        session,
        *,
        point_id,
        version,
        accepts_online_orders,
        payload,
    ):
        row = SimpleNamespace(
            point_id=point_id,
            version=version,
            accepts_online_orders=accepts_online_orders,
            payload=payload,
            updated_at=datetime.now(timezone.utc),
        )
        self.rows[str(point_id)] = row
        return row


class FakeImageService:
    async def resolve_many(self, session, *, point_id, image_keys, ttl=None):
        return {
            "urls": {
                key: f"https://storage.test/{key}?X-Amz-Signature=test"
                for key in image_keys
            },
            "missing": [],
        }


@pytest.fixture()
def client():
    repository = FakeMenuRepository()

    async def session():
        yield None

    app.dependency_overrides[get_database_session] = session
    app.dependency_overrides[get_menu_service] = lambda: MenuService(repository)
    app.dependency_overrides[get_image_service] = lambda: FakeImageService()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def menu_payload(image_key: str | None = IMAGE_KEY) -> dict:
    item = {
        "dish_id": DISH_ID,
        "name": "Борщ",
        "price": "350.00",
        "is_available": True,
        "can_deliver": True,
        "stop_list": False,
    }
    if image_key is not None:
        item["image_key"] = image_key
    return {
        "accepts_online_orders": True,
        "items": [item],
    }


def test_store_and_read_menu_with_presigned_image(client: TestClient) -> None:
    response = client.put(
        f"/internal/v1/points/{POINT_ID}/menu",
        json={"version": 1, "payload": menu_payload()},
        headers=TOKEN,
    )
    assert response.status_code == 200, response.text
    assert response.json()["stored"] is True

    response = client.get(
        f"/api/v1/points/{POINT_ID}/menu",
        headers=TOKEN,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["point_id"] == POINT_ID
    assert body["version"] == 1
    assert body["items"][0]["dish_id"] == DISH_ID
    assert body["items"][0]["base_price"] == "350.00"
    assert body["items"][0]["image_url"].startswith("https://storage.test/")
    assert body["items"][0]["image_url_expires_at"]


def test_snapshot_accepts_seed_image_key(client: TestClient) -> None:
    response = client.put(
        f"/internal/v1/points/{POINT_ID}/menu",
        json={"version": 1, "payload": menu_payload("seed/borsch.jpg")},
        headers=TOKEN,
    )
    assert response.status_code == 200, response.text
    response = client.get(f"/api/v1/points/{POINT_ID}/menu", headers=TOKEN)
    assert response.json()["items"][0]["image_key"] == "seed/borsch.jpg"


def test_stale_menu_version_is_rejected(client: TestClient) -> None:
    url = f"/internal/v1/points/{POINT_ID}/menu"
    assert client.put(
        url,
        json={"version": 2, "payload": menu_payload()},
        headers=TOKEN,
    ).status_code == 200
    response = client.put(
        url,
        json={"version": 1, "payload": menu_payload()},
        headers=TOKEN,
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "stale_menu"


def test_invalid_dish_id_is_rejected(client: TestClient) -> None:
    payload = menu_payload()
    payload["items"][0]["dish_id"] = "not-a-uuid"
    response = client.put(
        f"/internal/v1/points/{POINT_ID}/menu",
        json={"version": 1, "payload": payload},
        headers=TOKEN,
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "invalid_menu"


def test_missing_menu_returns_404(client: TestClient) -> None:
    response = client.get(
        f"/api/v1/points/{uuid.uuid4()}/menu",
        headers=TOKEN,
    )
    assert response.status_code == 404
    assert response.json()["error_code"] == "menu_not_found"


def test_local_menu_dto_is_normalized(client: TestClient) -> None:
    payload = {
        "acceptsOnlineOrders": True,
        "dishes": [
            {
                "dishId": DISH_ID,
                "name": "Борщ",
                "basePrice": "350.00",
                "imageKey": IMAGE_KEY,
                "canDeliver": True,
                "modifierGroupIds": [],
            }
        ],
    }
    response = client.put(
        f"/internal/v1/points/{POINT_ID}/menu",
        json={"version": 1, "payload": payload},
        headers=TOKEN,
    )
    assert response.status_code == 200, response.text

    response = client.get(
        f"/api/v1/points/{POINT_ID}/menu",
        headers=TOKEN,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    item = body["items"][0]
    assert body["accepts_online_orders"] is True
    assert item["dish_id"] == DISH_ID
    assert item["base_price"] == "350.00"
    assert item["can_deliver"] is True
    assert item["image_key"] == IMAGE_KEY
    assert item["image_url"].startswith("https://storage.test/")
