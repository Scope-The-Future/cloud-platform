from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    internal_token: str
    dev_mode: bool
    min_reservation_hours: int
    max_reservation_hours: int
    gateway_url: str
    gateway_token: str
    gateway_timeout_seconds: float
    rabbitmq_url: str
    point_events_consumer: bool

    @classmethod
    def from_env(cls) -> "Settings":
        internal_token = os.getenv("INTERNAL_TOKEN", "")
        return cls(
            database_url=os.getenv(
                "DATABASE_URL",
                "postgresql+asyncpg://postgres:postgres@localhost:5432/restaurant_booking",
            ),
            internal_token=internal_token,
            dev_mode=os.getenv("DEV_MODE", "0") == "1",
            min_reservation_hours=int(os.getenv("MIN_RESERVATION_HOURS", "1")),
            max_reservation_hours=int(os.getenv("MAX_RESERVATION_HOURS", "12")),
            # gateway-ws is the only path to the local point: reservations made
            # in the cloud are pushed down through its /internal/v1 API.
            gateway_url=os.getenv("GATEWAY_URL", "").rstrip("/"),
            gateway_token=os.getenv("GATEWAY_INTERNAL_TOKEN") or internal_token,
            gateway_timeout_seconds=float(os.getenv("GATEWAY_TIMEOUT_SECONDS", "10")),
            # point.* events from platform.events keep cloud reservations in sync
            # with the point (seated/completed/no_show/cancelled).
            rabbitmq_url=os.getenv("RABBITMQ_URL", ""),
            point_events_consumer=os.getenv("POINT_EVENTS_CONSUMER", "1") == "1",
        )

    def validate(self) -> None:
        if not self.dev_mode and not self.internal_token:
            raise RuntimeError("INTERNAL_TOKEN is required unless DEV_MODE=1")
        if not 1 <= self.min_reservation_hours <= 24:
            raise RuntimeError("MIN_RESERVATION_HOURS must be between 1 and 24")
        if not 1 <= self.max_reservation_hours <= 24:
            raise RuntimeError("MAX_RESERVATION_HOURS must be between 1 and 24")
        if self.max_reservation_hours < self.min_reservation_hours:
            raise RuntimeError(
                "MAX_RESERVATION_HOURS must be greater than or equal to MIN_RESERVATION_HOURS"
            )
        if self.gateway_timeout_seconds <= 0:
            raise RuntimeError("GATEWAY_TIMEOUT_SECONDS must be > 0")


settings = Settings.from_env()
