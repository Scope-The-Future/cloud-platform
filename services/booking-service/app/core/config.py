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

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.getenv(
                "DATABASE_URL",
                "postgresql+asyncpg://postgres:postgres@localhost:5432/restaurant_booking",
            ),
            internal_token=os.getenv("INTERNAL_TOKEN", ""),
            dev_mode=os.getenv("DEV_MODE", "0") == "1",
            min_reservation_hours=int(os.getenv("MIN_RESERVATION_HOURS", "1")),
            max_reservation_hours=int(os.getenv("MAX_RESERVATION_HOURS", "10")),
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


settings = Settings.from_env()
