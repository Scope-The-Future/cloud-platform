from __future__ import annotations

import re
from uuid import UUID

from .errors import ApiError

UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
KEY_RE = re.compile(
    rf"^catalog/(?P<catalog>{UUID_PATTERN})/"
    rf"dishes/(?P<dish>{UUID_PATTERN})/"
    rf"assets/(?P<asset>{UUID_PATTERN})/"
    r"(?P<variant>original|thumb-[0-9]{3,4})\.(?P<ext>jpg|jpeg|png|webp)$"
)

EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def extension_for(content_type: str) -> str:
    try:
        return EXTENSIONS[content_type]
    except KeyError as error:
        raise ApiError(400, "invalid_content_type", "Unsupported image content type") from error


def build_object_key(
    catalog_id: str,
    dish_id: str,
    asset_id: str,
    content_type: str,
) -> str:
    for name, value in (("catalog_id", catalog_id), ("dish_id", dish_id), ("asset_id", asset_id)):
        try:
            UUID(value)
        except ValueError as error:
            raise ApiError(400, "invalid_request", f"{name} must be a UUID") from error
    return (
        f"catalog/{catalog_id}/dishes/{dish_id}/assets/{asset_id}"
        f"/original.{extension_for(content_type)}"
    )


def validate_image_key(value: str) -> str:
    key = value.strip()
    if not key or len(key) > 255:
        raise ApiError(400, "invalid_request", "imageKey must contain 1..255 characters")
    if (CONTROL_RE.search(key) or "\\" in key or ".." in key
            or any(part in ("", ".") for part in key.split("/"))):
        raise ApiError(400, "invalid_request", "imageKey contains forbidden characters")
    return key
