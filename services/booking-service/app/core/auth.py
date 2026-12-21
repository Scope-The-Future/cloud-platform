from __future__ import annotations

import hmac
import os
from typing import Any

from fastapi import Header

from app.core.errors import ApiError

MAX_GUEST_ID_LENGTH = 128
DEV_MODE = os.getenv("DEV_MODE", "0") == "1"
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "")
IDENTITY_JWKS_URL = os.getenv("IDENTITY_JWKS_URL", "").strip()
IDENTITY_JWT_PUBLIC_KEY = os.getenv("IDENTITY_JWT_PUBLIC_KEY", "").strip()
IDENTITY_JWT_ALGORITHM = os.getenv("IDENTITY_JWT_ALGORITHM", "RS256")
IDENTITY_JWT_AUDIENCE = os.getenv("IDENTITY_JWT_AUDIENCE") or None
IDENTITY_JWT_ISSUER = os.getenv("IDENTITY_JWT_ISSUER") or None
GUEST_ID_CLAIM = os.getenv("GUEST_ID_CLAIM", "guest_id")


async def require_internal(
    x_internal_token: str = Header(default=""),
) -> None:
    if not INTERNAL_TOKEN:
        if DEV_MODE:
            return
        raise ApiError(
            503,
            "internal_api_disabled",
            "INTERNAL_TOKEN is not configured",
        )
    if not x_internal_token or not hmac.compare_digest(
        x_internal_token,
        INTERNAL_TOKEN,
    ):
        raise ApiError(401, "unauthorized", "Invalid internal token")


def _normalize_guest_id(value: str) -> str:
    value = value.strip()
    if not value or len(value) > MAX_GUEST_ID_LENGTH:
        raise ApiError(401, "unauthorized", "Guest identity is invalid")
    return value


def _bearer_token(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(None, 1)[1].strip()
        return token or None
    return None


def _decode_token(token: str) -> dict[str, Any]:
    # PyJWT is optional at import time so development mode does not require
    # the identity integration to be installed.
    import jwt

    if IDENTITY_JWKS_URL:
        from jwt import PyJWKClient

        key: Any = PyJWKClient(IDENTITY_JWKS_URL).get_signing_key_from_jwt(token).key
    elif IDENTITY_JWT_PUBLIC_KEY:
        key = IDENTITY_JWT_PUBLIC_KEY
    else:
        raise ApiError(
            503,
            "auth_not_configured",
            "Identity token verification is not configured",
        )

    try:
        return jwt.decode(
            token,
            key,
            algorithms=[IDENTITY_JWT_ALGORITHM],
            audience=IDENTITY_JWT_AUDIENCE,
            issuer=IDENTITY_JWT_ISSUER,
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError as exc:
        raise ApiError(401, "unauthorized", "Bearer token is invalid") from exc


def _guest_id_from_payload(payload: dict[str, Any]) -> str:
    value = payload.get(GUEST_ID_CLAIM) or payload.get("sub")
    if not value:
        raise ApiError(
            401,
            "unauthorized",
            "Token has no guest identity claim",
        )
    return _normalize_guest_id(str(value))


def guest_id_from_headers(
    authorization: str | None,
    x_guest_id: str | None,
) -> str:
    """Resolve the guest identity for incoming requests.

    In development the ``X-Guest-Id`` header (or a short bearer token) is
    trusted. Outside development a signed token issued by identity-service is
    required; the identity claim is taken from ``guest_id`` and falls back to
    ``sub``.
    """
    if DEV_MODE:
        if x_guest_id:
            return _normalize_guest_id(x_guest_id)
        token = _bearer_token(authorization)
        if token:
            return _normalize_guest_id(token)
        raise ApiError(
            401,
            "unauthorized",
            "X-Guest-Id or Bearer token is required",
        )

    token = _bearer_token(authorization)
    if not token:
        raise ApiError(401, "unauthorized", "Bearer token is missing")
    return _guest_id_from_payload(_decode_token(token))
