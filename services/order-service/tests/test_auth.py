from __future__ import annotations

import pytest

from app.core import auth
from app.core.errors import ApiError


def test_dev_guest_header_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "DEV_MODE", True)
    assert auth.guest_id_from_headers(None, " guest-1 ") == "guest-1"


def test_production_requires_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "DEV_MODE", False)
    with pytest.raises(ApiError) as error:
        auth.guest_id_from_headers(None, "guest-1")
    assert error.value.error_code == "unauthorized"


def test_guest_id_length_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "DEV_MODE", True)
    with pytest.raises(ApiError):
        auth.guest_id_from_headers(None, "x" * 129)
