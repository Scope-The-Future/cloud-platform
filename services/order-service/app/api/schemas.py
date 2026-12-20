from __future__ import annotations

from datetime import datetime

from pydantic import AliasChoices, BaseModel, Field, field_validator


class OrderItemRequest(BaseModel):
    dish_id: str = Field(min_length=1, max_length=128)
    quantity: int = Field(gt=0, le=1000)
    modifier_option_ids: list[str] = Field(default_factory=list, max_length=20)
    course: int | None = Field(default=None, ge=1, le=20)
    seat: int | None = Field(default=None, ge=1, le=1000)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("modifier_option_ids")
    @classmethod
    def _validate_modifiers(cls, value: list[str]) -> list[str]:
        for option_id in value:
            if not option_id or len(option_id) > 128:
                raise ValueError("modifier option id is invalid")
        if len(value) != len(set(value)):
            raise ValueError("modifier_option_ids must be unique")
        return value


class CreateOrderRequest(BaseModel):
    point_id: str = Field(min_length=1, max_length=128)
    table_number: str | None = Field(default=None, max_length=64)
    covers: int | None = Field(default=None, ge=1, le=1000)
    items: list[OrderItemRequest] = Field(min_length=1, max_length=100)


class RestaurantCreateOrderItemRequest(BaseModel):
    """DTO used by the local Restaurant.Contracts order API."""

    menu_item_id: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("menuItemId", "menu_item_id"),
    )
    qty: int = Field(gt=0, le=1000)
    course: int | None = Field(default=None, ge=1, le=20)
    seat: int | None = Field(default=None, ge=1, le=1000)
    notes: str | None = Field(default=None, max_length=1000)


class RestaurantCreateOrderRequest(BaseModel):
    """Adapter input for the DTO sent by the point application."""

    point_id: str = Field(min_length=1, max_length=128)
    operation_id: str = Field(
        validation_alias=AliasChoices("operationId", "operation_id")
    )
    table_number: str | None = Field(
        default=None,
        validation_alias=AliasChoices("tableNumber", "table_number"),
    )
    covers: int | None = Field(default=None, ge=1, le=1000)
    items: list[RestaurantCreateOrderItemRequest] = Field(min_length=1, max_length=100)


class PaymentEventRequest(BaseModel):
    message_id: str = Field(min_length=1, max_length=128)
    order_id: str
    event_type: str = Field(min_length=1, max_length=64)
    transaction_id: str | None = Field(default=None, max_length=128)
    amount: float | None = Field(default=None, ge=0)
    reason: str | None = Field(default=None, max_length=256)


class PointEventRequest(BaseModel):
    point_id: str = Field(min_length=1, max_length=128)
    event_id: str = Field(min_length=1, max_length=128)
    order_id: str
    status: str = Field(min_length=1, max_length=24)
    reason: str | None = Field(default=None, max_length=256)
    occurred_at: datetime | None = None
