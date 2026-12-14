from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from app import main as gateway
from app.infrastructure.menu_images import UploadError, UploadSession

POINT_ID = "11111111-1111-4111-8111-111111111111"
DISH_ID = "22222222-2222-4222-8222-222222222222"
IMAGE_KEY = "Точка 1_Борщ"


class FakeResponse:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self._body = body
        self.reason_phrase = "error"

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> dict:
        return self._body


class FakeHttp:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.url = ""
        self.headers: dict[str, str] = {}
        self.body = b""
        self.timeout = 0

    async def put(self, url, *, content, headers, timeout):
        self.url = url
        self.headers = headers
        self.body = content.read()
        self.timeout = timeout
        return self.response


def make_session(tmp_path: Path) -> UploadSession:
    path = tmp_path / "image.part"
    handle = open(path, "wb")
    handle.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    handle.close()
    return UploadSession(
        point_id=POINT_ID,
        request_id=str(uuid.uuid4()),
        dish_id=DISH_ID,
        image_key=IMAGE_KEY,
        content_type="image/png",
        total_size=24,
        expected_sha256="a" * 64,
        path=path,
        handle=open(path, "rb"),
    )


def test_forward_encodes_key_and_passes_metadata(tmp_path: Path) -> None:
    fake = FakeHttp(
        FakeResponse(
            200,
            {
                "assetId": "33333333-3333-4333-8333-333333333333",
                "imageKey": IMAGE_KEY,
                "dishId": DISH_ID,
                "contentType": "image/png",
                "sizeBytes": 24,
                "sha256": "a" * 64,
                "imageUrl": "https://storage.example/menu-assets/x",
            },
        )
    )
    gateway.http = fake
    session = make_session(tmp_path)
    try:
        result = asyncio.run(gateway._forward_image_upload(POINT_ID, session))
    finally:
        session.close()

    assert result["assetId"] == "33333333-3333-4333-8333-333333333333"
    assert fake.body.startswith(b"\x89PNG")
    assert fake.headers["X-Internal-Token"] == gateway.INTERNAL_TOKEN
    assert fake.headers["X-Dish-Id"] == DISH_ID
    assert fake.headers["Content-Type"] == "image/png"
    assert fake.headers["X-Content-SHA256"] == "a" * 64

    split = urlsplit(fake.url)
    assert unquote(split.path) == f"/internal/v1/points/{POINT_ID}/images/{IMAGE_KEY}"


def test_forward_maps_menu_error_to_upload_error(tmp_path: Path) -> None:
    gateway.http = FakeHttp(
        FakeResponse(413, {"error_code": "too_large", "message": "File is too large"})
    )
    session = make_session(tmp_path)
    try:
        with pytest.raises(UploadError) as error:
            asyncio.run(gateway._forward_image_upload(POINT_ID, session))
    finally:
        session.close()

    assert error.value.error_code == "too_large"
