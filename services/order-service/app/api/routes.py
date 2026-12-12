from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    CreateOrderRequest,
    PaymentEventRequest,
    PointEventRequest,
)
from app.core.errors import ApiError
from app.core.service import OrderService
from app.db.database import get_database_session


router = APIRouter()


def guest_id_from_headers(
    authorization: str | None,
    x_guest_id: str | None,
) -> str:
    if x_guest_id:
        return x_guest_id
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(None, 1)[1].strip()
        if token:
            return token
    raise ApiError(
        401,
        "unauthorized",
        "Bearer token is missing or invalid",
    )


@router.post("/api/v1/orders")
async def create_order(
    payload: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> Any:
    if not idempotency_key:
        raise ApiError(
            400,
            "invalid_body",
            "Idempotency-Key is required",
        )
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    request_hash = hashlib.sha256(
        payload.model_dump_json().encode("utf-8")
    ).hexdigest()
    result, status_code = await OrderService(session).create_order(
        guest_id,
        idempotency_key,
        payload,
        request_hash,
    )
    return JSONResponse(status_code=status_code, content=result)


@router.post("/api/v1/orders/{order_id}/pay")
async def start_payment(
    order_id: UUID,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    return await OrderService(session).start_payment(order_id, guest_id)


@router.get("/api/v1/orders/{order_id}")
async def get_order(
    order_id: UUID,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    return await OrderService(session).get_order(order_id, guest_id)


@router.get("/api/v1/orders")
async def list_orders(
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = None,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    offset = int(cursor) if cursor and cursor.isdigit() else 0
    return await OrderService(session).list_orders(
        guest_id,
        limit,
        offset,
    )


@router.post("/api/v1/orders/{order_id}/cancel")
async def cancel_order(
    order_id: UUID,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    return await OrderService(session).cancel_order(order_id, guest_id)


@router.post("/internal/v1/payment-events")
async def payment_event(
    payload: PaymentEventRequest,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, bool]:
    try:
        order_id = UUID(payload.order_id)
    except ValueError:
        return {"accepted": True}
    await OrderService(session).handle_payment_event(
        payload.message_id,
        payload.event_type,
        order_id,
    )
    return {"accepted": True}


@router.post("/internal/v1/point-events")
async def point_event(
    payload: PointEventRequest,
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, bool]:
    try:
        UUID(payload.order_id)
    except ValueError:
        return {"accepted": True}
    await OrderService(session).handle_point_event(payload.model_dump())
    return {"accepted": True}


@router.post("/internal/v1/timers/run")
async def run_timers(
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, int]:
    return {"processed": await OrderService(session).run_timers()}


@router.get("/internal/v1/outbox")
async def list_outbox(
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    return {"messages": await OrderService(session).list_outbox()}
