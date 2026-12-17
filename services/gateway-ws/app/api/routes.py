from fastapi import APIRouter, Header, Request

from app.api.schemas import (
    GatewayEventRequest,
    PointProvisionRequest,
    PointProvisionResponse,
)
from app.core.errors import ApiError
from app.core.security import internal_token_matches

router = APIRouter()


def _internal_auth(request: Request, token: str) -> None:
    settings = request.app.state.fleet_settings
    if settings.dev_mode and not settings.internal_token:
        return
    if not internal_token_matches(token, settings.internal_token):
        raise ApiError(401, "bad_internal_token", "токен внутреннего API некорректен")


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


