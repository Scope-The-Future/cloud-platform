import hashlib
import hmac
import secrets
from ipaddress import IPv4Address, IPv6Address
from uuid import UUID

from app.core.settings import Settings


def hash_point_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_point_token() -> str:
    return secrets.token_urlsafe(32)


def create_push_token(secret: str, point_id: UUID) -> str:
    return hmac.new(secret.encode("utf-8"), str(point_id).encode("utf-8"), hashlib.sha256).hexdigest()


def token_matches(token: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_point_token(token), expected_hash)


def internal_token_matches(token: str | None, expected: str) -> bool:
    return bool(token) and hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))


def source_is_allowed(
    source: IPv4Address | IPv6Address | None,
    settings: Settings,
) -> bool:
    return ip_is_allowed(source, settings)


def ip_is_allowed(
    address: IPv4Address | IPv6Address | None,
    settings: Settings,
) -> bool:
    if settings.dev_mode and not settings.allowed_point_nets:
        return True
    return address is not None and any(
        address in network for network in settings.allowed_point_nets
    )
