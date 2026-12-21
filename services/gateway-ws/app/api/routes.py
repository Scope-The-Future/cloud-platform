import ipaddress

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    GatewayEventRequest,
    OutboxRequest,
    OutboxResponse,
    PointListItem,
    PointListResponse,
    PointProvisionRequest,
    PointProvisionResponse,
)
from app.core.errors import ApiError
from app.core.security import internal_token_matches
from app.db.database import get_database_session
from app.infrastructure.repositories import PointRepository

router = APIRouter()


def _internal_auth(request: Request, token: str) -> None:
    settings = request.app.state.fleet_settings
    if settings.dev_mode and not settings.internal_token:
        return
    if not internal_token_matches(token, settings.internal_token):
        raise ApiError(401, "bad_internal_token", "токен внутреннего API некорректен")


@router.post("/api/v1/outbox", response_model=OutboxResponse)
async def receive_outbox(
    request: Request,
    authorization: str | None = Header(default=None),
) -> OutboxResponse:
    """HTTP outbox endpoint kept for point applications on protocol v1."""
    settings = request.app.state.fleet_settings
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > settings.max_outbox_body_bytes:
                raise ApiError(413, "too_many_events", "тело запроса превышает допустимый размер")
        except ValueError as error:
            raise ApiError(400, "invalid_body", "некорректный Content-Length") from error

    chunks: list[bytes] = []
    received_bytes = 0
    async for chunk in request.stream():
        received_bytes += len(chunk)
        if received_bytes > settings.max_outbox_body_bytes:
            raise ApiError(413, "too_many_events", "тело запроса превышает допустимый размер")
        chunks.append(chunk)
    raw_body = b"".join(chunks)
    try:
        body = OutboxRequest.model_validate_json(raw_body)
    except (ValidationError, ValueError) as error:
        raise ApiError(400, "invalid_body", "тело запроса не соответствует контракту") from error

    source_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    if request.client is not None:
        try:
            source_ip = ipaddress.ip_address(request.client.host)
        except ValueError:
            source_ip = None
    results = await request.app.state.fleet_service.receive_outbox(
        body, authorization, source_ip
    )
    return OutboxResponse(results=results)


@router.get("/api/v1/points", response_model=PointListResponse)
async def list_points(
    request: Request,
    x_internal_token: str = Header(default=""),
    session: AsyncSession = Depends(get_database_session),
) -> PointListResponse:
    """Return all active points (online and offline) for the customer site."""
    _internal_auth(request, x_internal_token)
    points = await PointRepository(session).list_active()
    return PointListResponse(
        points=[
            PointListItem(id=str(point.point_id), is_online=point.is_online)
            for point in points
        ]
    )


@router.post(
    "/internal/points",
    response_model=PointProvisionResponse,
    status_code=201,
)
async def provision_point(
    body: PointProvisionRequest,
    request: Request,
    x_internal_token: str = Header(default=""),
) -> PointProvisionResponse:
    _internal_auth(request, x_internal_token)
    return await request.app.state.fleet_service.provision_point(body)


@router.post("/internal/gateway/events")
async def gateway_event_fallback(
    body: GatewayEventRequest,
    request: Request,
    x_internal_token: str = Header(default=""),
) -> dict[str, bool]:
    _internal_auth(request, x_internal_token)
    await request.app.state.fleet_service.handle_gateway_event_payload(body.model_dump())
    return {"accepted": True}


