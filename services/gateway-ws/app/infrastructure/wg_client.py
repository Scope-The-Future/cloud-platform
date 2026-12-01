"""Клиент к wg-agent (на wg-хосте). Контракт агента — wg-agent/main.py."""
import logging

import httpx

from app.infrastructure.config import WG_AGENT_TOKEN, WG_AGENT_URL

log = logging.getLogger("wg-client")


class WgUnavailable(Exception):
    """Агент недоступен или wg вернул ошибку -> 503 wg_unavailable."""


class VpnIpInUse(Exception):
    """Адрес занят другим peer на wg-хосте."""


async def _call(method: str, path: str, **kw) -> dict:
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.request(method, WG_AGENT_URL + path,
                                headers={"X-Agent-Token": WG_AGENT_TOKEN}, **kw)
    except httpx.HTTPError as e:
        raise WgUnavailable(str(e)) from e
    if r.status_code == 409:
        raise VpnIpInUse()
    if r.status_code >= 400:
        raise WgUnavailable(f"agent {r.status_code}: {r.text[:200]}")
    return r.json()


async def add_peer(pubkey: str, ip: str) -> dict:
    return await _call("POST", "/peers", json={"pubkey": pubkey, "ip": ip})


async def remove_peer(pubkey: str) -> dict:
    # ключ может содержать «/»: агент принимает путь как есть (маршрут {pubkey:path})
    return await _call("DELETE", f"/peers/{pubkey}")


async def reconcile_peers(desired: list[tuple[str, str]]) -> bool:
    """Добавляет в wg0 недостающих peers (после перезагрузки wg-хоста). True = агент ответил."""
    try:
        present = {p["pubkey"] for p in (await _call("GET", "/peers"))["peers"]}
        for pubkey, ip in desired:
            if pubkey in present:
                continue
            try:
                await add_peer(pubkey, ip)
                log.info("peer restored ip=%s", ip)
            except VpnIpInUse:
                log.warning("restore: ip=%s занят другим peer", ip)
    except WgUnavailable as e:
        log.warning("wg-agent недоступен: %s", e)
        return False
    return True
