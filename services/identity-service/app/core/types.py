from dataclasses import dataclass
from typing import Any
from uuid import UUID

KEY_ROTATED = 'identity.key.rotated'
KEY_ROTATION_LOCK = 8182048
BOOTSTRAP_LOCK = 8182049


@dataclass(frozen=True)
class PendingEvent:
    id: UUID
    payload: dict[str, Any]
    attempts: int = 0
    lease_token: UUID | None = None


@dataclass(frozen=True)
class BootstrapUser:
    id: UUID
    status: str
