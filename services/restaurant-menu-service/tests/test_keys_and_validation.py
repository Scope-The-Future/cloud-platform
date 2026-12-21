from __future__ import annotations

import pytest

from app.core.keys import build_object_key, validate_image_key
from app.core.validation import sniff_content_type, validate_image_bytes
from app.core.errors import ApiError


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 64


def test_build_object_key_uses_uuid_path_and_extension() -> None:
    key = build_object_key(
        "00000000-0000-4000-8000-000000000001",
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
        "image/png",
    )
    assert key == (
        "catalog/00000000-0000-4000-8000-000000000001/"
        "dishes/11111111-1111-4111-8111-111111111111/"
        "assets/22222222-2222-4222-8222-222222222222/original.png"
    )


@pytest.mark.parametrize("value", ["", "   ", "/a", "a/", "a//b", "a/./b", "a\\b", "../x", "a" * 256, "x\x00y"])
def test_validate_image_key_rejects_unsafe_values(value: str) -> None:
    with pytest.raises(ApiError) as error:
        validate_image_key(value)
    assert error.value.error_code == "invalid_request"


def test_validate_image_key_accepts_point_dish_format() -> None:
    assert validate_image_key("Точка 1_Борщ") == "Точка 1_Борщ"
    assert validate_image_key("seed/borsch.jpg") == "seed/borsch.jpg"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [(PNG, "image/png"), (JPEG, "image/jpeg"), (WEBP, "image/webp")],
)
def test_sniff_content_type(payload: bytes, expected: str) -> None:
    assert sniff_content_type(payload) == expected
    assert validate_image_bytes(payload, expected) == expected


def test_validate_image_bytes_rejects_mismatch() -> None:
    with pytest.raises(ApiError) as error:
        validate_image_bytes(PNG, "image/jpeg")
    assert error.value.error_code == "content_type_mismatch"


def test_validate_image_bytes_rejects_unknown_signature() -> None:
    with pytest.raises(ApiError) as error:
        validate_image_bytes(b"not-an-image", "image/png")
    assert error.value.error_code == "invalid_magic_bytes"
