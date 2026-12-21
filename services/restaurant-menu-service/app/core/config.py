from __future__ import annotations

import os
from dataclasses import dataclass
from uuid import UUID

DEFAULT_CATALOG_ID = "00000000-0000-4000-8000-000000000001"


@dataclass(frozen=True)
class Settings:
    database_url: str
    internal_token: str
    dev_mode: bool
    minio_endpoint: str
    minio_public_endpoint: str
    minio_access_key: str
    minio_secret_key: str
    minio_bucket: str
    minio_region: str
    presign_ttl_seconds: int
    max_upload_bytes: int
    catalog_id: str
    redis_url: str
    menu_cache_ttl_seconds: int

    @classmethod
    def from_env(cls) -> "Settings":
        endpoint = os.getenv("MINIO_ENDPOINT", "http://localhost:9000")
        return cls(
            database_url=os.getenv(
                "DATABASE_URL",
                "postgresql+asyncpg://postgres:postgres@localhost:5432/restaurant",
            ),
            internal_token=os.getenv("INTERNAL_TOKEN", ""),
            dev_mode=os.getenv("DEV_MODE", "0") == "1",
            minio_endpoint=endpoint,
            minio_public_endpoint=os.getenv("MINIO_PUBLIC_ENDPOINT", endpoint),
            minio_access_key=os.getenv("MINIO_ACCESS_KEY", ""),
            minio_secret_key=os.getenv("MINIO_SECRET_KEY", ""),
            minio_bucket=os.getenv("MINIO_BUCKET", "menu-assets"),
            minio_region=os.getenv("MINIO_REGION", "us-east-1"),
            presign_ttl_seconds=int(os.getenv("MINIO_PRESIGN_TTL_SECONDS", "900")),
            max_upload_bytes=int(os.getenv("MINIO_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))),
            catalog_id=os.getenv("MENU_CATALOG_ID", DEFAULT_CATALOG_ID),
            redis_url=os.getenv("REDIS_URL", ""),
            menu_cache_ttl_seconds=int(os.getenv("MENU_CACHE_TTL_SECONDS", "300")),
        )

    def validate(self) -> None:
        if not self.dev_mode and not self.internal_token:
            raise RuntimeError("INTERNAL_TOKEN is required unless DEV_MODE=1")
        if not self.dev_mode and (not self.minio_access_key or not self.minio_secret_key):
            raise RuntimeError("MINIO_ACCESS_KEY and MINIO_SECRET_KEY are required")
        if not 60 <= self.presign_ttl_seconds <= 3600:
            raise RuntimeError("MINIO_PRESIGN_TTL_SECONDS must be between 60 and 3600")
        if not 1 <= self.max_upload_bytes <= 64 * 1024 * 1024:
            raise RuntimeError("MINIO_MAX_UPLOAD_BYTES must be between 1 and 64 MiB")
        if not 1 <= self.menu_cache_ttl_seconds <= 3600:
            raise RuntimeError("MENU_CACHE_TTL_SECONDS must be between 1 and 3600")
        try:
            UUID(self.catalog_id)
        except ValueError as error:
            raise RuntimeError("MENU_CATALOG_ID must be a UUID") from error


settings = Settings.from_env()
