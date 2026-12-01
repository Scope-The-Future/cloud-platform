"""Настройки Fleet Sync из окружения. Числа по умолчанию — предложение из fleet_sync_api.md."""
import ipaddress
import os


def _req(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise RuntimeError(f"{name} обязателен")
    return v


DATABASE_URL = _req("DATABASE_URL")
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
CODE_PEPPER = _req("CODE_PEPPER")        # pepper для хэшей кода и токена активации
ADMIN_TOKEN = _req("ADMIN_TOKEN")        # ЗАГЛУШКА до модуля «Идентификация и доступ»

# VPN (п. 7 документа)
VPN_NET = ipaddress.ip_network(os.getenv("VPN_NET", "10.8.0.0/24"))
VPN_SERVER_IP = ipaddress.ip_address(os.getenv("VPN_SERVER_IP", "10.8.0.1"))
WG_SERVER_PUBLIC_KEY = _req("WG_SERVER_PUBLIC_KEY")
WG_ENDPOINT_HOST = _req("WG_ENDPOINT_HOST")
WG_ENDPOINT_PORT = int(os.getenv("WG_ENDPOINT_PORT", "51820"))
WG_KEEPALIVE = int(os.getenv("WG_KEEPALIVE", "25"))
WG_AGENT_URL = _req("WG_AGENT_URL").rstrip("/")
WG_AGENT_TOKEN = _req("WG_AGENT_TOKEN")
RECONCILE_SEC = int(os.getenv("RECONCILE_SEC", "300"))   # сверка peers с wg-хостом

# /activate: источник — только VPN-подсеть
ACTIVATE_ALLOWED_NETS = [ipaddress.ip_network(n.strip()) for n in
                         os.getenv("ACTIVATE_ALLOWED_NETS", str(VPN_NET)).split(",") if n.strip()]
# 1 = источник должен совпасть с vpn_ip этой точки (ломается, если между шлюзом и сервисом NAT)
ACTIVATE_STRICT_SOURCE = os.getenv("ACTIVATE_STRICT_SOURCE", "0") == "1"

CODE_TTL_DEFAULT_H = 48
CODE_TTL_MIN_H, CODE_TTL_MAX_H = 1, 72
CODE_MAX_ATTEMPTS = 5
ACTIVATION_TTL_DAYS = 7
PROVISION_RATE_PER_MIN = 10
