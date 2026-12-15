from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

# Unit tests must not open a RabbitMQ connection in the app lifespan.
os.environ.setdefault("POINT_EVENTS_CONSUMER", "0")
