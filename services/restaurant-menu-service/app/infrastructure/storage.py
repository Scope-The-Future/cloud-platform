from __future__ import annotations

from typing import BinaryIO

import anyio.to_thread
import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings, settings
from app.core.errors import ApiError


def _client_config() -> BotoConfig:
    return BotoConfig(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        connect_timeout=5,
        read_timeout=60,
        retries={"max_attempts": 3, "mode": "standard"},
    )


class Storage:
    """All MinIO access. Sync boto3 calls are pushed to a worker thread."""

    def __init__(self, config: Settings = settings) -> None:
        credentials = {
            "aws_access_key_id": config.minio_access_key,
            "aws_secret_access_key": config.minio_secret_key,
            "region_name": config.minio_region,
            "config": _client_config(),
        }
        self._bucket = config.minio_bucket
        self._public = boto3.client("s3", endpoint_url=config.minio_public_endpoint, **credentials)
        self._internal = boto3.client("s3", endpoint_url=config.minio_endpoint, **credentials)
        self._default_ttl = config.presign_ttl_seconds

    async def put_file(
        self,
        key: str,
        fileobj: BinaryIO,
        content_type: str,
        size_bytes: int,
    ) -> None:
        def _put() -> None:
            self._internal.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=fileobj,
                ContentType=content_type,
                ContentLength=size_bytes,
            )

        try:
            await anyio.to_thread.run_sync(_put)
        except (BotoCoreError, ClientError) as error:
            raise ApiError(503, "storage_unavailable", "MinIO upload failed") from error

    async def delete(self, key: str) -> None:
        def _delete() -> None:
            self._internal.delete_object(Bucket=self._bucket, Key=key)

        try:
            await anyio.to_thread.run_sync(_delete)
        except (BotoCoreError, ClientError) as error:
            raise ApiError(503, "storage_unavailable", "MinIO delete failed") from error

    async def head_bucket(self) -> None:
        def _head() -> None:
            self._internal.head_bucket(Bucket=self._bucket)

        try:
            await anyio.to_thread.run_sync(_head)
        except (BotoCoreError, ClientError) as error:
            raise ApiError(503, "storage_unavailable", "MinIO is unavailable") from error

    async def exists(self, key: str) -> bool:
        def _head() -> bool:
            try:
                self._internal.head_object(Bucket=self._bucket, Key=key)
                return True
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                    return False
                raise

        try:
            return await anyio.to_thread.run_sync(_head)
        except (BotoCoreError, ClientError) as error:
            raise ApiError(503, "storage_unavailable", "MinIO is unavailable") from error

    def presign_get(self, key: str, ttl: int | None = None) -> str:
        # The public client signs the public host. Never use _internal here:
        # its signature would contain minio:9000 and be unusable outside compose.
        return self._public.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=ttl or self._default_ttl,
        )
