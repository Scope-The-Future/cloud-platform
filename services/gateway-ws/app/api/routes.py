"""HTTP endpoints for point provisioning and activation."""

import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    ActivateRequest,
    CodeRequest,
    CodeResponse,
    PointCreateRequest,
    PointCreateResponse,
    ProvisionRequest,
)
from app.core.errors import ApiError
from app.core.point_service import PointService
from app.db.database import get_database_session
from app.infrastructure.config import ADMIN_TOKEN, PROVISION_RATE_PER_MIN
from app.core.core import secrets_equal

router = APIRouter(prefix="/api/v1")
_hits: dict[str, deque[float]] = defaultdict(deque)


async def require_admin(authorization: str = Header(default="")) -> None:
    """Authenticate the temporary static administrator token."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or not secrets_equal(token, ADMIN_TOKEN):
        raise ApiError(401, "unauthorized")


def rate_limit(ip: str) -> None:
    """Apply an in-memory provisioning rate limit to one worker."""
    now = time.monotonic()
    requests = _hits[ip]
    while requests and now - requests[0] > 60:
        requests.popleft()
    if len(requests) >= PROVISION_RATE_PER_MIN:
        raise ApiError(429, "rate_limited", "слишком много запросов, повторите позже")
    requests.append(now)


def client_ip(request: Request) -> str:
    """Return the direct peer address of the request."""
    return request.client.host if request.client else ""


@router.post(
    "/admin/points",
    status_code=201,
    response_model=PointCreateResponse,
    dependencies=[Depends(require_admin)],
    summary="Create a restaurant point",
)
async def create_point(
    body: PointCreateRequest,
    session: AsyncSession = Depends(get_database_session),
) -> PointCreateResponse:
    """Create a registered restaurant point."""
    result = await PointService(session).create_point(body.name, body.address)
    return PointCreateResponse(**result)


@router.post(
    "/admin/points/{point_id}/code",
    status_code=201,
    response_model=CodeResponse,
    dependencies=[Depends(require_admin)],
    summary="Issue a one-time provisioning code",
)
async def issue_code(
    point_id: str,
    body: CodeRequest = CodeRequest(),
    session: AsyncSession = Depends(get_database_session),
) -> CodeResponse:
    """Issue a code that is stored only by its HMAC hash."""
    result = await PointService(session).issue_code(point_id, body.ttl_hours)
    return CodeResponse(**result)


@router.post("/provision", summary="Provision a restaurant point")
async def provision(
    body: ProvisionRequest,
    request: Request,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    """Allocate VPN configuration and activate the provisioning code."""
    rate_limit(client_ip(request))
    return await PointService(session).provision(
        body.point_id,
        body.code,
        body.wg_public_key,
    )


@router.post("/activate", summary="Activate a provisioned restaurant point")
async def activate(
    body: ActivateRequest,
    request: Request,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, str]:
    """Confirm activation from an address in the VPN subnet."""
    return await PointService(session).activate(
        body.point_id,
        body.activation_token,
        client_ip(request),
    )
