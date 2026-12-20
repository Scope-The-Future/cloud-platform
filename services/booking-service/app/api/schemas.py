from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class CreateReservationRequest(BaseModel):
    """Reservation creation payload.

    Accepts both the global snake_case contract and the camelCase DTO sent by
    the local .NET application (``operationId``, ``startsAt`` ...).
    """

    model_config = ConfigDict(populate_by_name=True)

    operation_id: UUID | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "operation_id",
            "operationId",
            "OperationId",
        ),
    )
    starts_at: datetime = Field(
        validation_alias=AliasChoices("starts_at", "startsAt", "StartsAt"),
    )
    duration_minutes: int = Field(
        validation_alias=AliasChoices(
            "duration_minutes",
            "durationMinutes",
            "DurationMinutes",
        ),
    )
    guest_name: str | None = Field(
        default=None,
        max_length=120,
        validation_alias=AliasChoices("guest_name", "guestName", "GuestName"),
    )
    guest_count: int | None = Field(
        default=None,
        ge=1,
        le=1000,
        validation_alias=AliasChoices(
            "guest_count",
            "guestCount",
            "GuestCount",
        ),
    )
    phone: str | None = Field(
        default=None,
        max_length=40,
        validation_alias=AliasChoices("phone", "Phone"),
    )
    notes: str | None = Field(
        default=None,
        max_length=500,
        validation_alias=AliasChoices("notes", "Notes"),
    )

    @field_validator("starts_at")
    @classmethod
    def _validate_starts_at(cls, value: datetime) -> datetime:
        return _utc(value) or value


class CancelReservationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    reason: str | None = Field(
        default=None,
        max_length=500,
        validation_alias=AliasChoices("reason", "Reason"),
    )


class SetReservationStatusRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    status: str | int = Field(
        validation_alias=AliasChoices("status", "Status"),
    )
    operation_id: UUID | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "operation_id",
            "operationId",
            "OperationId",
        ),
    )


class TableInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: UUID | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "id",
            "table_id",
            "tableId",
            "restaurant_table_id",
            "restaurantTableId",
            "RestaurantTableId",
        ),
    )
    number: str = Field(
        min_length=1,
        max_length=16,
        validation_alias=AliasChoices("number", "Number", "table_number"),
    )
    capacity: int = Field(
        gt=0,
        le=1000,
        validation_alias=AliasChoices("capacity", "Capacity"),
    )


class TableSyncRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    tables: list[TableInput] = Field(
        max_length=500,
        validation_alias=AliasChoices("tables", "Tables"),
    )
