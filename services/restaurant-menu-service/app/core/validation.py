from __future__ import annotations

from .errors import ApiError

ALLOWED_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
RIFF_SIGNATURE = b"RIFF"
WEBP_SIGNATURE = b"WEBP"


def sniff_content_type(head: bytes) -> str | None:
    """Detect an image type by magic bytes, ignoring the declared MIME type."""
    if head.startswith(PNG_SIGNATURE):
        return "image/png"
    if head.startswith(JPEG_SIGNATURE):
        return "image/jpeg"
    if head.startswith(RIFF_SIGNATURE) and head[8:12] == WEBP_SIGNATURE:
        return "image/webp"
    return None


def validate_image_bytes(head: bytes, declared_content_type: str) -> str:
    if declared_content_type not in ALLOWED_CONTENT_TYPES:
        raise ApiError(
            400,
            "invalid_content_type",
            "contentType must be image/jpeg, image/png or image/webp",
        )
    detected = sniff_content_type(head)
    if detected is None:
        raise ApiError(409, "invalid_magic_bytes", "File signature is not a supported image")
    if detected != declared_content_type:
        raise ApiError(
            409,
            "content_type_mismatch",
            f"Declared {declared_content_type}, detected {detected}",
        )
    return detected
