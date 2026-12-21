"""Seed menu image objects and bindings from the local menu export.

The export contains image keys but no image files. When a file is not found in
``--image-dir``, this script stores a small valid PNG placeholder. Existing
objects are left untouched, so real images can be uploaded later without the
seed replacing them.

Pass ``--point-id`` to also create ``menu_images`` rows. This is required for
the menu API to resolve image URLs: it looks them up through that table rather
than reading MinIO objects by the menu's image key directly. Without a point,
the script only fills MinIO.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import mimetypes
import os
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


# A valid 1x1 transparent PNG used only when the export has no image file.
PLACEHOLDER_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000000020001e221bc330000000049454e44ae426082"
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed_file", type=Path, help="seed_data.json export")
    parser.add_argument("--point-id", help="point UUID; enables menu_images bindings")
    parser.add_argument(
        "--image-dir",
        type=Path,
        help="directory containing files named by ImageKey basename",
    )
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL"))
    parser.add_argument("--minio-endpoint", default=os.getenv("MINIO_ENDPOINT", "http://localhost:9000"))
    parser.add_argument("--access-key", default=os.getenv("MINIO_ACCESS_KEY", ""))
    parser.add_argument("--secret-key", default=os.getenv("MINIO_SECRET_KEY", ""))
    parser.add_argument("--bucket", default=os.getenv("MINIO_BUCKET", "menu-assets"))
    parser.add_argument("--region", default=os.getenv("MINIO_REGION", "us-east-1"))
    return parser.parse_args()


def image_keys(seed_file: Path) -> list[tuple[uuid.UUID, str]]:
    data: dict[str, Any] = json.loads(seed_file.read_text(encoding="utf-8"))
    result: list[tuple[uuid.UUID, str]] = []
    for dish in data.get("Dishes", []):
        key = str(dish.get("ImageKey") or "").strip()
        if not key:
            continue
        result.append((uuid.UUID(str(dish["DishId"])), key))
    return result


def make_client(args: argparse.Namespace):
    return boto3.client(
        "s3",
        endpoint_url=args.minio_endpoint,
        aws_access_key_id=args.access_key,
        aws_secret_access_key=args.secret_key,
        region_name=args.region,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def put_if_missing(client, bucket: str, key: str, body: bytes, content_type: str) -> bool:
    try:
        client.head_object(Bucket=bucket, Key=key)
        return False
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") not in {"404", "NoSuchKey", "NotFound"}:
            raise
    client.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
    return True


async def seed_database(
    args: argparse.Namespace,
    rows: list[tuple[uuid.UUID, str, uuid.UUID, str, str, int, str]],
) -> int:
    if not args.database_url:
        raise SystemExit("DATABASE_URL is required for menu_images bindings")
    connection = await asyncpg.connect(args.database_url)
    try:
        inserted = 0
        for dish_id, image_key, asset_id, object_key, content_type, size, sha256 in rows:
            result = await connection.execute(
                """
                INSERT INTO menu_images
                    (image_id, asset_id, point_id, image_key, dish_id, bucket,
                     object_key, content_type, size_bytes, sha256)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (point_id, image_key) DO NOTHING
                """,
                uuid.uuid4(), asset_id, uuid.UUID(args.point_id), image_key,
                dish_id, args.bucket, object_key, content_type, size, sha256,
            )
            inserted += int(result.rsplit(" ", 1)[-1])
        return inserted
    finally:
        await connection.close()


def main() -> None:
    args = parse_args()
    if args.point_id:
        uuid.UUID(args.point_id)
    keys = image_keys(args.seed_file)
    client = make_client(args)
    rows = []
    created = 0
    for dish_id, image_key in keys:
        source = args.image_dir / Path(image_key).name if args.image_dir else None
        body = source.read_bytes() if source and source.is_file() else PLACEHOLDER_PNG
        content_type = mimetypes.guess_type(str(source or image_key))[0] or "image/png"
        if content_type not in {"image/jpeg", "image/png", "image/webp"}:
            content_type = "image/png"
        asset_id = uuid.uuid5(
            uuid.NAMESPACE_URL, f"menu-seed:{args.point_id or ''}:{image_key}"
        )
        # Keep the object key equal to the ImageKey from the export. This is
        # useful for existing point data whose image references already use
        # keys such as ``dishes/borscht.jpg``.
        object_key = image_key
        if put_if_missing(client, args.bucket, object_key, body, content_type):
            created += 1
        rows.append((
            dish_id,
            image_key,
            asset_id,
            object_key,
            content_type,
            len(body),
            hashlib.sha256(body).hexdigest(),
        ))
    bound = 0
    if args.point_id:
        bound = asyncio.run(seed_database(args, rows))
    print(f"image keys: {len(keys)}, objects created: {created}, bindings inserted: {bound}")


if __name__ == "__main__":
    main()
