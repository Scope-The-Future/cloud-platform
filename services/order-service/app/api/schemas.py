from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class OrderItemRequest(BaseModel):
    dish_id: str
    quantity: int = Field(gt=0)
    modifier_option_ids: list[str] = Field(default_factory=list)


class CreateOrderRequest(BaseModel):
    point_id: str
    items: list[OrderItemRequest] = Field(min_length=1)


class PaymentEventRequest(BaseModel):
    message_id: str
    order_id: str
    event_type: str
    transaction_id: str | None = None
    amount: float | None = None
    reason: str | None = None


class PointEventRequest(BaseModel):
    point_id: str
    event_id: str
    order_id: str
    status: str
    reason: str | None = None
    occurred_at: datetime | None = None
