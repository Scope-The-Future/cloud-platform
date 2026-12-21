from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    IPvAnyAddress,
    field_validator,
)


class OutboxEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    type: str = Field(max_length=100)
    occurred_at: datetime
    data: dict[str, Any]

    @field_validator("occurred_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at must include a timezone")
        return value


class OutboxRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    point_id: UUID
    events: list[OutboxEventRequest] = Field(min_length=1)

    @field_validator("events")
    @classmethod
    def require_unique_event_ids(
        cls, events: list[OutboxEventRequest]
    ) -> list[OutboxEventRequest]:
        event_ids = [event.event_id for event in events]
        if len(event_ids) != len(set(event_ids)):
            raise ValueError("events must have unique event_id values")
        return events


class OutboxResult(BaseModel):
    event_id: UUID
    status: str
    error_code: str | None = None


class OutboxResponse(BaseModel):
    results: list[OutboxResult]


class PointProvisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    point_id: UUID
    vpn_ip: IPvAnyAddress
    gateway_id: str = Field(min_length=1, max_length=128)


class PointProvisionResponse(BaseModel):
    point_id: UUID
    point_token: str
    push_token: str


class PointListItem(BaseModel):
    id: str
    is_online: bool


class PointListResponse(BaseModel):
    points: list[PointListItem]


class GatewayEventRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    gateway_id: str = Field(min_length=1, max_length=128)
    ts_unix_ms: int = Field(ge=0)


class PointUpdateResult(BaseModel):
    update_id: int
    status: str
    error_code: str | None = None


class PointUpdateResponse(BaseModel):
    results: list[PointUpdateResult]

