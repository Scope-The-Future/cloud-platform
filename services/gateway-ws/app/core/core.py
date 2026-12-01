"""Чистые функции без БД и сети (их проверяет test_core.py)."""
import base64
import binascii
import hashlib
import hmac
import ipaddress
import re
import secrets
import uuid

CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"          # 2–9, A–Z без I, L, O
CODE_RE = re.compile(r"^[2-9A-HJKMNP-Z]{4}-[2-9A-HJKMNP-Z]{4}$")


def generate_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_code(code: str) -> str:
    return code.strip().upper()


def valid_code(code: str) -> bool:
    return bool(CODE_RE.match(code))


def hash_secret(value: str, pepper: str) -> str:
    return hmac.new(pepper.encode(), value.encode(), hashlib.sha256).hexdigest()


def secrets_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def new_activation_token() -> str:
    return secrets.token_urlsafe(32)


def valid_wg_key(s: str) -> bool:
    if len(s) != 44:
        return False
    try:
        return len(base64.b64decode(s, validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


def parse_uuid(s: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(s)
    except (ValueError, AttributeError, TypeError):
        return None


def pick_free_ip(used: set[str], net, server_ip) -> str | None:
    """Первый свободный адрес подсети (с .2: .1 — сервер, .0/.255 hosts() не отдаёт)."""
    for h in net.hosts():
        if h != server_ip and str(h) not in used:
            return str(h)
    return None


def ip_in_nets(host: str | None, nets) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in n for n in nets)
