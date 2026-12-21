from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)

POINT_RESERVATION_ID_KEYS = (
    "reservation_id",
    "reservationId",
    "ReservationId",
)


class GatewayError(RuntimeError):
    """gateway-ws rejected the call or is not reachable."""

    def __init__(self, message: str, *, error_code: str = "gateway_error") -> None:
        super().__init__(message)
        self.error_code = error_code


def point_reservation_id(payload: dict[str, Any] | None) -> str | None:
    """Extract the point-side reservation id from a gateway payload.

    The local .NET application serializes DTOs to snake_case, but the payload
    is a protobuf ``Struct`` forwarded as-is, so accept the usual spellings.
    """
    if not payload:
        return None
    for key in POINT_RESERVATION_ID_KEYS:
        value = payload.get(key)
        if value:
            return str(value)
    return None


class GatewayClient:
    """Thin client for the gateway-ws internal API (cloud -> point)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 10.0,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=timeout)

    @property
    def enabled(self) -> bool:
        return bool(self._base_url)

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        return {"X-Internal-Token": self._token} if self._token else {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        try:
            response = await self._http.request(
                method, url, json=json, headers=self._headers()
            )
        except httpx.HTTPError as error:
            raise GatewayError(f"{method} {url} failed: {error}") from error
        if response.status_code >= 400:
            error_code = "gateway_error"
            message = response.text
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                error_code = str(body.get("error_code") or error_code)
                message = str(body.get("message") or message)
            raise GatewayError(
                f"{method} {path} -> {response.status_code}: {message}",
                error_code=error_code,
            )
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError as error:
            raise GatewayError(f"{method} {path} returned non-JSON body") from error
        return payload if isinstance(payload, dict) else {}

    async def place_reservation(
        self,
        point_id: str,
        *,
        operation_id: str,
        table_number: str,
        starts_at: str,
        duration_minutes: int,
        guest_id: str = "",
        guest_name: str | None = None,
        guest_count: int | None = None,
        phone: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "operation_id": operation_id,
            "table_number": table_number,
            "starts_at": starts_at,
            "duration_minutes": duration_minutes,
            "guest_id": guest_id,
        }
        for key, value in (
            ("guest_name", guest_name),
            ("guest_count", guest_count),
            ("phone", phone),
            ("notes", notes),
        ):
            if value is not None:
                body[key] = value
        return await self._request(
            "POST",
            f"/internal/v1/points/{quote(point_id, safe='')}/reservations",
            json=body,
        )

    async def cancel_reservation(
        self,
        point_id: str,
        reservation_id: str,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/internal/v1/points/{point}/reservations/{reservation}/cancel".format(
                point=quote(point_id, safe=""),
                reservation=quote(reservation_id, safe=""),
            ),
            json={"reason": reason or ""},
        )

    async def reservation_status(
        self,
        point_id: str,
        reservation_id: str,
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/internal/v1/points/{point}/reservations/{reservation}".format(
                point=quote(point_id, safe=""),
                reservation=quote(reservation_id, safe=""),
            ),
        )


_client: GatewayClient | None = None


def get_gateway_client() -> GatewayClient:
    global _client
    if _client is None:
        _client = GatewayClient(
            settings.gateway_url,
            settings.gateway_token,
            timeout=settings.gateway_timeout_seconds,
        )
    return _client


async def close_gateway_client() -> None:
    global _client
    if _client is not None:
        client, _client = _client, None
        await client.aclose()
