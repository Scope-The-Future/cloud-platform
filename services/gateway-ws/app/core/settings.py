import json
import os
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_network
from typing import Union

Network = Union[IPv4Network, IPv6Network]


@dataclass(frozen=True)
class Settings:
    database_url: str
    rabbitmq_host: str
    rabbitmq_port: int
    rabbitmq_user: str
    rabbitmq_password: str
    rabbitmq_vhost: str
    internal_token: str
    push_secret: str
    allowed_point_nets: tuple[Network, ...]
    gateway_urls: dict[str, str]
    point_sync_port: int
    point_sync_scheme: str
    point_sync_path: str
    dev_mode: bool
    max_outbox_body_bytes: int
    max_outbox_events: int
    retention_days: int
    worker_interval_seconds: float
    gateway_reconcile_interval_seconds: float
    publish_timeout_seconds: float

    @classmethod
    def from_env(cls) -> "Settings":
        gateway_urls_raw = os.getenv("GATEWAY_URLS_JSON", "{}")
        gateway_urls = json.loads(gateway_urls_raw)
        if not isinstance(gateway_urls, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in gateway_urls.items()
        ):
            raise RuntimeError("GATEWAY_URLS_JSON must be a JSON object of gateway_id to URL")

        networks = tuple(
            ip_network(item.strip())
            for item in os.getenv("ALLOWED_POINT_NETS", "").split(",")
            if item.strip()
        )
        return cls(
            database_url=os.getenv(
                "DATABASE_URL",
                "postgresql+asyncpg://postgres:postgres@localhost:5432/fleet_sync",
            ),
            rabbitmq_host=os.getenv("RABBITMQ_HOST", "localhost"),
            rabbitmq_port=int(os.getenv("RABBITMQ_PORT", "5672")),
            rabbitmq_user=os.getenv("RABBITMQ_USER", "guest"),
            rabbitmq_password=os.getenv("RABBITMQ_PASSWORD", "guest"),
            rabbitmq_vhost=os.getenv("RABBITMQ_VHOST", "/"),
            internal_token=os.getenv("INTERNAL_TOKEN", ""),
            push_secret=os.getenv("PUSH_SECRET", ""),
            allowed_point_nets=networks,
            gateway_urls=gateway_urls,
            point_sync_port=int(os.getenv("POINT_SYNC_PORT", "8080")),
            point_sync_scheme=os.getenv("POINT_SYNC_SCHEME", "http"),
            point_sync_path=os.getenv("POINT_SYNC_PATH", "/sync/v1/updates"),
            dev_mode=os.getenv("DEV_MODE", "0") == "1",
            max_outbox_body_bytes=int(os.getenv("MAX_OUTBOX_BODY_BYTES", "1048576")),
            max_outbox_events=int(os.getenv("MAX_OUTBOX_EVENTS", "100")),
            retention_days=int(os.getenv("RETENTION_DAYS", "30")),
            worker_interval_seconds=float(os.getenv("WORKER_INTERVAL_SECONDS", "1")),
            gateway_reconcile_interval_seconds=float(
                os.getenv("GATEWAY_RECONCILE_INTERVAL_SECONDS", "30")
            ),
            publish_timeout_seconds=float(os.getenv("PUBLISH_TIMEOUT_SECONDS", "5")),
        )

    def validate(self) -> None:
        if not self.internal_token and not self.dev_mode:
            raise RuntimeError("INTERNAL_TOKEN is required unless DEV_MODE=1")
        if not self.push_secret and not self.dev_mode:
            raise RuntimeError("PUSH_SECRET is required unless DEV_MODE=1")
        if not self.allowed_point_nets and not self.dev_mode:
            raise RuntimeError("ALLOWED_POINT_NETS is required unless DEV_MODE=1")
        if not self.dev_mode and len(self.push_secret.encode("utf-8")) < 32:
            raise RuntimeError("PUSH_SECRET must contain at least 32 bytes")
        if self.point_sync_scheme not in {"http", "https"}:
            raise RuntimeError("POINT_SYNC_SCHEME must be http or https")
        if not self.point_sync_path.startswith("/"):
            raise RuntimeError("POINT_SYNC_PATH must start with /")
        if self.point_sync_port < 1 or self.point_sync_port > 65535:
            raise RuntimeError("POINT_SYNC_PORT must be between 1 and 65535")
        if self.max_outbox_body_bytes <= 0 or self.max_outbox_events <= 0:
            raise RuntimeError("outbox size limits must be positive")
        if self.retention_days <= 0:
            raise RuntimeError("RETENTION_DAYS must be positive")
        if (
            self.worker_interval_seconds <= 0
            or self.gateway_reconcile_interval_seconds <= 0
            or self.publish_timeout_seconds <= 0
        ):
            raise RuntimeError("worker and publisher timeouts must be positive")
