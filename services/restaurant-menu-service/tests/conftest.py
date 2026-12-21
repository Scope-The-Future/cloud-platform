from __future__ import annotations

import os
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

# Settings are read at import time. Tests never talk to MinIO or Postgres,
# but the app must pass its startup validation.
os.environ.setdefault("DEV_MODE", "1")
os.environ.setdefault("INTERNAL_TOKEN", "test-internal-token")
os.environ.setdefault("MINIO_ACCESS_KEY", "test-access-key")
os.environ.setdefault("MINIO_SECRET_KEY", "test-secret-key")
os.environ.setdefault("MINIO_MAX_UPLOAD_BYTES", "1024")
# Tests must not depend on a running Redis; cache behaviour is covered with
# in-memory fakes.
os.environ.setdefault("REDIS_URL", "")
