from __future__ import annotations

import asyncio
import hashlib
import tempfile
import uuid
from pathlib import Path

import pytest

from app.infrastructure.menu_images import (
    ImageUploadConfig,
    ImageUploadManager,
    UploadError,
)

POINT_ID = "11111111-1111-4111-8111-111111111111"
DISH_ID = "22222222-2222-4222-8222-222222222222"
REQUEST_ID = "33333333-3333-4333-8333-333333333333"


class Forwarder:
    def __init__(self) -> None:
        self.data = b""
        self.calls = 0

    async def __call__(self, point_id: str, session) -> dict:
        self.calls += 1
        self.data = session.path.read_bytes()
        return {
            "assetId": str(uuid.uuid4()),
            "imageKey": session.image_key,
            "dishId": session.dish_id,
            "contentType": session.content_type,
            "sizeBytes": session.received,
            "sha256": hashlib.sha256(self.data).hexdigest(),
            "imageUrl": "https://storage.test/catalog/x",
        }


@pytest.fixture()
def tmp_root(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture()
def forwarder() -> Forwarder:
    return Forwarder()


def make_manager(tmp_root: Path, forwarder: Forwarder, **overrides) -> ImageUploadManager:
    values = {
        "max_bytes": 1024,
        "chunk_bytes": 48,
        "max_active_per_point": 2,
        "idle_timeout_sec": 60,
        "tmp_dir": str(tmp_root),
    }
    values.update(overrides)
    config = ImageUploadConfig(**values)
    return ImageUploadManager(config, forwarder)


def start(manager: ImageUploadManager, **overrides):
    values = {
        "request_id": REQUEST_ID,
        "dish_id": DISH_ID,
        "image_key": "Точка 1_Борщ",
        "content_type": "image/png",
        "total_size": 100,
        "sha256": "",
    }
    values.update(overrides)
    return asyncio.run(manager.start(POINT_ID, **values))


def test_upload_flow_buffers_chunks_and_forwards(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    data = bytes(range(100))

    async def scenario() -> dict:
        await manager.start(
            POINT_ID,
            request_id=REQUEST_ID,
            dish_id=DISH_ID,
            image_key="Точка 1_Борщ",
            content_type="image/png",
            total_size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
        await manager.chunk(POINT_ID, request_id=REQUEST_ID, index=0, data=data[:48])
        await manager.chunk(POINT_ID, request_id=REQUEST_ID, index=1, data=data[48:96])
        await manager.chunk(POINT_ID, request_id=REQUEST_ID, index=2, data=data[96:])
        return await manager.complete(POINT_ID, request_id=REQUEST_ID)

    result = asyncio.run(scenario())

    assert forwarder.calls == 1
    assert forwarder.data == data
    assert result["sizeBytes"] == len(data)
    assert manager.active_count(POINT_ID) == 0
    assert list(tmp_root.iterdir()) == []


def test_chunk_out_of_order_discards_session(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    start(manager)

    with pytest.raises(UploadError) as error:
        asyncio.run(manager.chunk(POINT_ID, request_id=REQUEST_ID, index=1, data=b"x"))
    assert error.value.error_code == "chunk_out_of_order"
    assert manager.active_count() == 0


def test_complete_rejects_short_upload(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    start(manager)
    asyncio.run(manager.chunk(POINT_ID, request_id=REQUEST_ID, index=0, data=b"x" * 10))

    with pytest.raises(UploadError) as error:
        asyncio.run(manager.complete(POINT_ID, request_id=REQUEST_ID))
    assert error.value.error_code == "upload_incomplete"
    assert manager.active_count() == 0


def test_complete_rejects_checksum_mismatch(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    data = b"payload"
    start(manager, total_size=len(data), sha256="0" * 64)
    asyncio.run(manager.chunk(POINT_ID, request_id=REQUEST_ID, index=0, data=data))

    with pytest.raises(UploadError) as error:
        asyncio.run(manager.complete(POINT_ID, request_id=REQUEST_ID))
    assert error.value.error_code == "checksum_mismatch"
    assert forwarder.calls == 0


def test_rejects_unsafe_image_key(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    with pytest.raises(UploadError) as error:
        start(manager, image_key="../../etc/passwd")
    assert error.value.error_code == "invalid_request"


def test_rejects_unsupported_content_type(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    with pytest.raises(UploadError) as error:
        start(manager, content_type="image/gif")
    assert error.value.error_code == "invalid_content_type"


def test_rejects_oversized_declared_size(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    with pytest.raises(UploadError) as error:
        start(manager, total_size=2048)
    assert error.value.error_code == "too_large"


def test_limits_concurrent_uploads_per_point(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder, max_active_per_point=1)
    start(manager)
    with pytest.raises(UploadError) as error:
        start(manager, request_id=str(uuid.uuid4()))
    assert error.value.error_code == "too_many_uploads"


def test_limits_total_concurrent_uploads(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder, max_active_per_point=1, max_active_total=1)
    start(manager)
    with pytest.raises(UploadError) as error:
        asyncio.run(
            manager.start(
                "44444444-4444-4444-8444-444444444444",
                request_id=str(uuid.uuid4()),
                dish_id=DISH_ID,
                image_key="Другая точка_Борщ",
                content_type="image/png",
                total_size=10,
            )
        )
    assert error.value.error_code == "gateway_busy"


def test_chunk_without_start_is_rejected(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    with pytest.raises(UploadError) as error:
        asyncio.run(manager.chunk(POINT_ID, request_id=REQUEST_ID, index=0, data=b"x"))
    assert error.value.error_code == "unknown_upload"


def test_disconnect_discards_unfinished_uploads(tmp_root: Path, forwarder: Forwarder) -> None:
    manager = make_manager(tmp_root, forwarder)
    start(manager)
    assert manager.discard_all(POINT_ID) == 1
    assert manager.active_count() == 0
    assert list(tmp_root.iterdir()) == []


def test_disconnect_of_old_connection_keeps_new_uploads(
    tmp_root: Path, forwarder: Forwarder
) -> None:
    manager = make_manager(tmp_root, forwarder)
    start(manager, owner="old-connection")
    assert manager.discard_all(POINT_ID, owner="new-connection") == 0
    assert manager.active_count() == 1
    assert manager.discard_all(POINT_ID, owner="old-connection") == 1
    assert manager.active_count() == 0
