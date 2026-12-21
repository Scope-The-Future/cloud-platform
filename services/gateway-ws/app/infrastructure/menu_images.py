"""Chunked image upload from a point over the Protobuf WebSocket.

A point cannot send a 1-10 MiB photo in one frame: the gateway enforces
``MAX_WS_FRAME_BYTES = 65536``. The point therefore sends
``DishImageUploadStart``, then ordered ``DishImageChunk`` frames, then
``DishImageUploadComplete``.

Bytes are buffered in a per-upload temporary file and forwarded to
``restaurant-menu-service`` as one raw PUT after the last chunk. MinIO
credentials never leave the menu service.

All validation that can be done before touching disk is done here. The
menu service re-validates size, MIME and magic bytes because the gateway
is not the trust boundary.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_CHUNK_BYTES = 48 * 1024
ALLOWED_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

log = logging.getLogger("gateway-ws.image-uploads")


class UploadError(Exception):
    """A client-visible upload failure with a stable error code."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


@dataclass(frozen=True)
class ImageUploadConfig:
    max_bytes: int = DEFAULT_MAX_BYTES
    chunk_bytes: int = DEFAULT_CHUNK_BYTES
    max_active_per_point: int = 2
    max_active_total: int = 64
    idle_timeout_sec: float = 300.0
    tmp_dir: str = ""

    @classmethod
    def from_env(cls) -> "ImageUploadConfig":
        return cls(
            max_bytes=int(os.getenv("IMAGE_UPLOAD_MAX_BYTES", str(DEFAULT_MAX_BYTES))),
            chunk_bytes=int(os.getenv("IMAGE_CHUNK_MAX_BYTES", str(DEFAULT_CHUNK_BYTES))),
            max_active_per_point=int(os.getenv("IMAGE_UPLOAD_MAX_ACTIVE", "2")),
            max_active_total=int(os.getenv("IMAGE_UPLOAD_MAX_TOTAL", "64")),
            idle_timeout_sec=float(os.getenv("IMAGE_UPLOAD_IDLE_SEC", "300")),
            tmp_dir=os.getenv("IMAGE_UPLOAD_TMP_DIR", ""),
        )

    def validate(self) -> None:
        if self.max_bytes <= 0 or self.max_bytes > 64 * 1024 * 1024:
            raise RuntimeError("IMAGE_UPLOAD_MAX_BYTES must be between 1 and 64 MiB")
        if self.chunk_bytes <= 0 or self.chunk_bytes > 60 * 1024:
            raise RuntimeError("IMAGE_CHUNK_MAX_BYTES must be between 1 and 60 KiB")
        if self.max_active_per_point <= 0:
            raise RuntimeError("IMAGE_UPLOAD_MAX_ACTIVE must be positive")
        if self.max_active_total < self.max_active_per_point:
            raise RuntimeError("IMAGE_UPLOAD_MAX_TOTAL must be >= IMAGE_UPLOAD_MAX_ACTIVE")
        if self.idle_timeout_sec <= 0:
            raise RuntimeError("IMAGE_UPLOAD_IDLE_SEC must be positive")


@dataclass
class UploadSession:
    point_id: str
    request_id: str
    dish_id: str
    image_key: str
    content_type: str
    total_size: int
    expected_sha256: str
    path: Path
    handle: IO[bytes]
    received: int = 0
    next_index: int = 0
    created_at: float = field(default_factory=time.monotonic)
    owner: str = ""

    def close(self) -> None:
        try:
            self.handle.close()
        except Exception:
            pass

    def remove(self) -> None:
        self.close()
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


Forwarder = Callable[[str, UploadSession], Awaitable[dict]]


def validate_image_key(value: str) -> str:
    key = value.strip()
    if not key or len(key) > 255:
        raise UploadError("invalid_request", "imageKey must contain 1..255 characters")
    if CONTROL_RE.search(key) or "/" in key or "\\" in key or ".." in key:
        raise UploadError("invalid_request", "imageKey contains forbidden characters")
    return key


def validate_uuid(value: str, field_name: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError) as error:
        raise UploadError("invalid_request", f"{field_name} must be a UUID") from error


class ImageUploadManager:
    """Per-point in-memory registry of in-flight image uploads."""

    def __init__(self, config: ImageUploadConfig, forward: Forwarder) -> None:
        config.validate()
        self._config = config
        self._forward = forward
        self._sessions: dict[tuple[str, str], UploadSession] = {}
        self._base_dir = Path(config.tmp_dir) if config.tmp_dir else Path(
            tempfile.gettempdir()
        ) / "gateway-ws-uploads"
        self._base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._sweep_stale_files()

    def _sweep_stale_files(self) -> None:
        """Remove leftovers from a previous crash; live sessions are in memory."""
        cutoff = time.time() - max(3600.0, self._config.idle_timeout_sec * 2)
        for path in self._base_dir.glob("*.part"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                log.warning("failed to remove stale upload file %s", path)

    # ---------- public API ----------

    async def start(
        self,
        point_id: str,
        *,
        request_id: str,
        dish_id: str,
        image_key: str,
        content_type: str,
        total_size: int,
        sha256: str = "",
        owner: str = "",
    ) -> UploadSession:
        await self._purge_idle()
        request_id = validate_uuid(request_id, "requestId")
        dish_id = validate_uuid(dish_id, "dishId")
        image_key = validate_image_key(image_key)

        if content_type not in ALLOWED_CONTENT_TYPES:
            raise UploadError(
                "invalid_content_type",
                "contentType must be image/jpeg, image/png or image/webp",
            )
        if total_size <= 0 or total_size > self._config.max_bytes:
            raise UploadError(
                "too_large",
                f"totalSize must be between 1 and {self._config.max_bytes} bytes",
            )
        if sha256 and not SHA256_RE.match(sha256):
            raise UploadError("invalid_request", "sha256 must be 64 hex characters")

        if (point_id, request_id) in self._sessions:
            raise UploadError("upload_already_started", "requestId is already active")

        active = sum(1 for (pid, _) in self._sessions if pid == point_id)
        if active >= self._config.max_active_per_point:
            raise UploadError(
                "too_many_uploads",
                f"at most {self._config.max_active_per_point} uploads per point",
            )
        if len(self._sessions) >= self._config.max_active_total:
            raise UploadError("gateway_busy", "too many image uploads in progress")

        path = self._base_dir / f"{uuid.uuid4()}.part"
        handle = open(path, "wb")  # noqa: SIM115 - lifetime is owned by the session
        session = UploadSession(
            point_id=point_id,
            request_id=request_id,
            dish_id=dish_id,
            image_key=image_key,
            content_type=content_type,
            total_size=total_size,
            expected_sha256=sha256.lower(),
            path=path,
            handle=handle,
            owner=owner,
        )
        self._sessions[(point_id, request_id)] = session
        return session

    async def chunk(self, point_id: str, *, request_id: str, index: int, data: bytes) -> None:
        session = self._get(point_id, request_id)
        session.created_at = time.monotonic()

        if index != session.next_index:
            self.discard(point_id, request_id)
            raise UploadError(
                "chunk_out_of_order",
                f"expected chunk {session.next_index}, got {index}",
            )
        if not data:
            self.discard(point_id, request_id)
            raise UploadError("invalid_request", "chunk data must not be empty")
        if len(data) > self._config.chunk_bytes:
            self.discard(point_id, request_id)
            raise UploadError(
                "too_large",
                f"chunk must not exceed {self._config.chunk_bytes} bytes",
            )
        if session.received + len(data) > session.total_size:
            self.discard(point_id, request_id)
            raise UploadError("too_large", "upload exceeds declared totalSize")

        session.handle.write(data)
        session.received += len(data)
        session.next_index += 1

    async def complete(self, point_id: str, *, request_id: str) -> dict:
        session = self._get(point_id, request_id)
        if session.received != session.total_size:
            self.discard(point_id, request_id)
            raise UploadError(
                "upload_incomplete",
                f"received {session.received} of {session.total_size} bytes",
            )

        session.close()
        digest = _sha256_file(session.path)
        if session.expected_sha256 and digest != session.expected_sha256:
            self.discard(point_id, request_id)
            raise UploadError("checksum_mismatch", "sha256 does not match the uploaded data")

        try:
            result = await self._forward(point_id, session)
        except UploadError:
            self.discard(point_id, request_id)
            raise
        except Exception as error:  # network / unexpected storage failure
            self.discard(point_id, request_id)
            raise UploadError("storage_unavailable", str(error)) from error

        self.discard(point_id, request_id)
        return result

    def discard(self, point_id: str, request_id: str) -> None:
        session = self._sessions.pop((point_id, request_id), None)
        if session is not None:
            session.remove()

    def discard_all(self, point_id: str, owner: str | None = None) -> int:
        keys = [
            key
            for key, session in self._sessions.items()
            if key[0] == point_id and (owner is None or session.owner == owner)
        ]
        for key in keys:
            session = self._sessions.pop(key)
            session.remove()
        return len(keys)

    def active_count(self, point_id: str | None = None) -> int:
        if point_id is None:
            return len(self._sessions)
        return sum(1 for (pid, _) in self._sessions if pid == point_id)

    # ---------- internals ----------

    def _get(self, point_id: str, request_id: str) -> UploadSession:
        session = self._sessions.get((point_id, request_id))
        if session is None:
            raise UploadError("unknown_upload", "start an upload before sending chunks")
        if time.monotonic() - session.created_at > self._config.idle_timeout_sec:
            self.discard(point_id, request_id)
            raise UploadError("upload_expired", "upload session has expired")
        return session

    async def _purge_idle(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, session in self._sessions.items()
            if now - session.created_at > self._config.idle_timeout_sec
        ]
        for key in expired:
            session = self._sessions.pop(key)
            session.remove()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
