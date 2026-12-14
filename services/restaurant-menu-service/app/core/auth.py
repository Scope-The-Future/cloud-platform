from __future__ import annotations

import hmac

from fastapi import Header

from .config import settings
from .errors import ApiError


async def require_internal(x_internal_token: str = Header(default="")) -> None:
    """Protect /internal/* with the shared service token."""
    if settings.dev_mode and not settings.internal_token:
        return
    if not hmac.compare_digest(x_internal_token, settings.internal_token):
        raise ApiError(401, "unauthorized", "A valid X-Internal-Token is required")
