"""Internal HTTP client for ``gateway-ws`` (cloud -> point business requests).

The cloud never talks to a local point directly: ``gateway-ws`` keeps the
WebSocket connection and exposes ``/internal/v1/points/{point_id}/...`` for
business frames such as ``place_online_order``.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx

POINT_ORDER_ID_KEYS = (
    "order_id",
    "orderId",
    "OrderId",
    "id",
)


class GatewayError(RuntimeError):
    """gateway-ws rejected the call or is not reachable."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        error_code: str = "gateway_error",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code


def enabled() -> bool:
    return bool(os.getenv("GATEWAY_URL", "").strip())


def _gateway_url() -> str:
    return os.getenv("GATEWAY_URL", "").strip().rstrip("/")


def _internal_token() -> str:
    return os.getenv("GATEWAY_INTERNAL_TOKEN") or os.getenv("INTERNAL_TOKEN", "")


def _timeout_seconds() -> float:
    try:
        return float(os.getenv("GATEWAY_TIMEOUT_SECONDS", "12"))
    except ValueError:
        return 12.0


def point_order_id(payload: dict[str, Any] | None) -> str | None:
    """Extract the point-side order id from a gateway response payload.

    The local .NET application serializes DTOs to snake_case, but the payload
    is a protobuf ``Struct`` forwarded as-is, so accept the usual spellings.
    """
    if not payload:
        return None
    for key in POINT_ORDER_ID_KEYS:
        value = payload.get(key)
        if value:
            return str(value)
    return None


async def place_online_order(
    point_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Send ``place_online_order`` to the point and return its BusinessResponse payload."""
    base_url = _gateway_url()
    if not base_url:
        return {}
    url = (
        f"{base_url}/internal/v1/points/"
        f"{quote(point_id, safe='')}/orders"
    )
    token = _internal_token()
    headers = {"X-Internal-Token": token} if token else {}
    try:
        async with httpx.AsyncClient(timeout=_timeout_seconds()) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as error:
        raise GatewayError(
            f"gateway-ws is unavailable: {error}",
            status_code=503,
            error_code="gateway_unavailable",
        ) from error
    if response.status_code >= 400:
        error_code = "gateway_error"
        message = response.text or "gateway-ws rejected the request"
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            error_code = str(body.get("error_code") or error_code)
            message = str(body.get("message") or message)
        status_code = (
            response.status_code
            if 400 <= response.status_code < 600
            else 502
        )
        raise GatewayError(
            message,
            status_code=status_code,
            error_code=error_code,
        )
    if not response.content:
        return {}
    try:
        body = response.json()
    except ValueError as error:
        raise GatewayError(
            "gateway-ws returned non-JSON body",
            status_code=502,
            error_code="gateway_bad_response",
        ) from error
    return body if isinstance(body, dict) else {}
