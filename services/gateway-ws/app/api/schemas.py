"""Pydantic request and response schemas."""

from pydantic import BaseModel, ConfigDict, Field


class PointCreateRequest(BaseModel):
    """Input for creating a restaurant point."""

    model_config = ConfigDict(json_schema_extra={"example": {"name": "Точка №1", "address": "ул. Примерная, 1"}})

    name: str = Field(min_length=1)
    address: str = Field(min_length=1)


class PointCreateResponse(BaseModel):
    """Created point response."""

    point_id: str
    status: str


class CodeRequest(BaseModel):
    """Optional provisioning-code lifetime."""

    ttl_hours: int | None = Field(default=None, ge=1, le=72)


class CodeResponse(BaseModel):
    """One-time provisioning code."""

    code: str
    expires_at: str


class ProvisionRequest(BaseModel):
    """Input for preparing a point."""

    point_id: str
    code: str
    wg_public_key: str


class ActivateRequest(BaseModel):
    """Input for activating a point through the VPN."""

    point_id: str
    activation_token: str
