from __future__ import annotations

import os
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

# Settings are read at import time. Tests never talk to PostgreSQL; service
# behaviour is covered with an in-memory repository fake.
os.environ.setdefault("DEV_MODE", "1")
os.environ.setdefault("INTERNAL_TOKEN", "test-internal-token")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/restaurant_booking")
os.environ.setdefault("MIN_RESERVATION_HOURS", "1")
os.environ.setdefault("MAX_RESERVATION_HOURS", "12")
