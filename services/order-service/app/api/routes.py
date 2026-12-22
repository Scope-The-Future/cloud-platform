from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    CreateOrderRequest,
    RestaurantCreateOrderRequest,
    PaymentEventRequest,
    PointEventRequest,
)
from app.core.auth import guest_id_from_headers
from app.core.errors import ApiError
from app.core.service import OrderService
from app.core.stripe_payments import StripePaymentService
from app.db.database import get_database_session

router = APIRouter()

INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "")
DEV_MODE = os.getenv("DEV_MODE", "0") == "1"


def require_internal_token(
    x_internal_token: str | None = Header(
        default=None,
        alias="X-Internal-Token",
    ),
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
    if len(idempotency_key) > 128:
        raise ApiError(
            400,
            "invalid_body",
            "Idempotency-Key is too long",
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


@router.post(
    "/internal/v1/business/orders",
    dependencies=[Depends(require_internal_token)],
)
async def business_create_order(
    payload: RestaurantCreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> Any:
    if not x_guest_id:
        raise ApiError(400, "invalid_body", "X-Guest-Id is required")
    try:
        operation_id = UUID(payload.operation_id)
    except ValueError as error:
        raise ApiError(400, "invalid_body", "operationId must be a UUID") from error
    idempotency_key = idempotency_key or str(operation_id)
    if len(idempotency_key) > 128:
        raise ApiError(400, "invalid_body", "Idempotency-Key is too long")
    internal_payload = CreateOrderRequest(
        point_id=payload.point_id,
        table_number=payload.table_number,
        covers=payload.covers,
        items=[
            {
                "dish_id": item.menu_item_id,
                "quantity": item.qty,
                "modifier_option_ids": [],
                "course": item.course,
                "seat": item.seat,
                "notes": item.notes,
            }
            for item in payload.items
        ],
    )
    request_hash = hashlib.sha256(
        payload.model_dump_json().encode("utf-8")
    ).hexdigest()
    result, status_code = await OrderService(session).create_order(
        x_guest_id,
        idempotency_key,
        internal_payload,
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


@router.post("/api/v1/orders/{order_id}/stripe-checkout")
async def stripe_checkout(order_id: UUID, authorization: str | None = Header(default=None),
                          session: AsyncSession = Depends(get_database_session)) -> dict[str, str]:
    return await StripePaymentService(session).checkout(order_id, guest_id_from_headers(authorization, None))


class PaymentConfirmation(BaseModel):
    order_id: UUID
    session_id: str = Field(pattern=r'^cs_test_', max_length=255)
    currency: str = Field(min_length=3, max_length=3)
    amount_minor: int = Field(gt=0)
    event_id: str = Field(min_length=1, max_length=255)
    transaction_id: str = Field(max_length=255)


@router.post('/internal/v1/payment-confirmations')
async def confirm_payment(payload: PaymentConfirmation,
                          payment_token: str = Header(default='', alias='X-Payment-Token'),
                          session: AsyncSession = Depends(get_database_session)) -> dict[str, bool]:
    token = os.getenv('PAYMENT_SERVICE_TOKEN')
    if not token or not hmac.compare_digest(payment_token.encode(), token.encode()):
        raise ApiError(401, 'unauthorized', 'Invalid payment service token')
    await StripePaymentService(session).confirm(**payload.model_dump())
    return {'received': True}


@router.get("/api/v1/orders/{order_id}")
async def get_order(
    order_id: UUID,
    authorization: str | None = Header(default=None),
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    guest_id = guest_id_from_headers(authorization, x_guest_id)
    return await OrderService(session).get_order(order_id, guest_id)


@router.get(
    "/internal/v1/business/orders/{order_id}",
    dependencies=[Depends(require_internal_token)],
)
async def business_get_order(
    order_id: UUID,
    x_guest_id: str | None = Header(default=None, alias="X-Guest-Id"),
    x_point_id: str | None = Header(default=None, alias="X-Point-Id"),
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    if not x_guest_id:
        raise ApiError(400, "invalid_body", "X-Guest-Id is required")
    if not x_point_id:
        raise ApiError(400, "invalid_body", "X-Point-Id is required")
    return await OrderService(session).get_order(
        order_id,
        x_guest_id,
        point_id=x_point_id,
    )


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


@router.post(
    "/internal/v1/payment-events",
    dependencies=[Depends(require_internal_token)],
)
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
        amount=payload.amount,
        transaction_id=payload.transaction_id,
    )
    return {"accepted": True}


@router.post(
    "/internal/v1/point-events",
    dependencies=[Depends(require_internal_token)],
)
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


@router.post(
    "/internal/v1/timers/run",
    dependencies=[Depends(require_internal_token)],
)
async def run_timers(
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, int]:
    return {"processed": await OrderService(session).run_timers()}


@router.get(
    "/internal/v1/outbox",
    dependencies=[Depends(require_internal_token)],
)
async def list_outbox(
    session: AsyncSession = Depends(get_database_session),
) -> dict[str, object]:
    return {"messages": await OrderService(session).list_outbox()}
