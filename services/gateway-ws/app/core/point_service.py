"""Point provisioning and activation application service."""

import uuid
from datetime import datetime, timedelta, timezone

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.core import (
    generate_code,
    hash_secret,
    ip_in_nets,
    new_activation_token,
    parse_uuid,
    pick_free_ip,
    secrets_equal,
    valid_code,
    valid_wg_key,
)
from app.core.errors import ApiError
from app.db.models import Point
from app.infrastructure import wg_client
from app.infrastructure.config import (
    ACTIVATE_ALLOWED_NETS,
    ACTIVATE_STRICT_SOURCE,
    ACTIVATION_TTL_DAYS,
    CODE_MAX_ATTEMPTS,
    CODE_PEPPER,
    CODE_TTL_DEFAULT_H,
    CODE_TTL_MAX_H,
    CODE_TTL_MIN_H,
    VPN_NET,
    VPN_SERVER_IP,
    WG_ENDPOINT_HOST,
    WG_ENDPOINT_PORT,
    WG_KEEPALIVE,
    WG_SERVER_PUBLIC_KEY,
)
from app.infrastructure.repositories import PointRepository


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class PointService:
    """Coordinates point lifecycle use cases."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = PointRepository(session)

    async def create_point(self, name: str, address: str) -> dict:
        name, address = name.strip(), address.strip()
        if not name or not address:
            raise ApiError(400, "invalid_body", "name и address обязательны")

        point_id, now = uuid.uuid4(), utcnow()
        point = Point(
            point_id=point_id,
            name=name,
            address=address,
            status="registered",
            code_attempts=0,
            created_at=now,
            updated_at=now,
        )
        async with self._session.begin():
            await self._repository.create(point)
        return {"point_id": str(point_id), "status": "registered"}

    async def issue_code(self, point_id: str, ttl_hours: int | None) -> dict:
        pid = parse_uuid(point_id)
        if pid is None:
            raise ApiError(404, "point_not_found")
        ttl = CODE_TTL_DEFAULT_H if ttl_hours is None else ttl_hours
        if not CODE_TTL_MIN_H <= ttl <= CODE_TTL_MAX_H:
            raise ApiError(400, "invalid_body", f"ttl_hours: {CODE_TTL_MIN_H}–{CODE_TTL_MAX_H}")

        code, now = generate_code(), utcnow()
        expires = now + timedelta(hours=ttl)
        async with self._session.begin():
            point = await self._repository.get_for_update(pid)
            if point is None:
                raise ApiError(404, "point_not_found")
            if point.status == "active":
                raise ApiError(409, "invalid_state", "точка уже активна")
            point.status = "code_issued"
            point.code_hash = hash_secret(code, CODE_PEPPER)
            point.code_expires_at = expires
            point.code_used_at = None
            point.code_attempts = 0
            point.updated_at = now
        return {"code": code, "expires_at": iso(expires)}

    async def provision(self, point_id: str, code: str, wg_public_key: str) -> dict:
        pid = parse_uuid(point_id)
        code = code.strip().upper()
        if pid is None or not valid_wg_key(wg_public_key) or not valid_code(code):
            raise ApiError(400, "invalid_body", "неверный формат полей")

        deferred_error: ApiError | None = None
        result: dict | None = None
        async with self._session.begin():
            point = await self._repository.get_for_update(pid)
            if point is None:
                raise ApiError(404, "point_not_found")
            if point.status == "registered":
                raise ApiError(409, "invalid_state", "код не выпускался")
            if point.status == "provisioned":
                raise ApiError(409, "code_used", "код уже израсходован")
            if point.status == "active":
                raise ApiError(409, "invalid_state", "точка уже активна")
            if point.code_hash is None or point.code_expires_at is None:
                raise ApiError(409, "invalid_state", "код не выпускался")

            now = utcnow()
            if point.code_expires_at <= now:
                raise ApiError(410, "code_expired", "срок жизни кода истёк")
            if point.code_attempts >= CODE_MAX_ATTEMPTS:
                raise ApiError(429, "too_many_attempts", "выпустите новый код")
            if not secrets_equal(hash_secret(code, CODE_PEPPER), point.code_hash):
                point.code_attempts += 1
                point.updated_at = now
                deferred_error = ApiError(403, "code_invalid", "неверный код")
            else:
                await self._session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock)"),
                    {"lock": 8100},
                )
                vpn_ip = str(point.vpn_ip) if point.vpn_ip else None
                if vpn_ip is None:
                    used = await self._repository.get_used_vpn_ips()
                    vpn_ip = pick_free_ip(used, VPN_NET, VPN_SERVER_IP)
                    if vpn_ip is None:
                        raise ApiError(503, "no_free_vpn_address", f"в {VPN_NET} нет свободных адресов")

                token = new_activation_token()
                activation_expires = now + timedelta(days=ACTIVATION_TTL_DAYS)
                old_key = point.wg_public_key
                point.status = "provisioned"
                point.code_used_at = now
                point.activation_token_hash = hash_secret(token, CODE_PEPPER)
                point.activation_expires_at = activation_expires
                point.wg_public_key = wg_public_key
                point.vpn_ip = vpn_ip
                point.updated_at = now

                try:
                    if old_key and old_key != wg_public_key:
                        await wg_client.remove_peer(old_key)
                    await wg_client.add_peer(wg_public_key, vpn_ip)
                except wg_client.VpnIpInUse as error:
                    raise ApiError(503, "wg_unavailable", "адрес занят другим peer на wg-хосте") from error
                except wg_client.WgUnavailable as error:
                    raise ApiError(503, "wg_unavailable", "агент на wg-хосте недоступен") from error

                result = {
                    "vpn": {
                        "server_public_key": WG_SERVER_PUBLIC_KEY,
                        "endpoint_host": WG_ENDPOINT_HOST,
                        "endpoint_port": WG_ENDPOINT_PORT,
                        "vpn_address": vpn_ip,
                        "allowed_ips": str(VPN_NET),
                        "persistent_keepalive": WG_KEEPALIVE,
                    },
                    "activation_token": token,
                    "activation_expires_at": iso(activation_expires),
                    "bundle_yaml": self._build_bundle(pid, point.name, point.address),
                }

        if deferred_error:
            raise deferred_error
        if result is None:
            raise ApiError(500, "provision_failed")
        return result

    async def activate(self, point_id: str, activation_token: str, source_ip: str) -> dict:
        pid = parse_uuid(point_id)
        activation_token = activation_token.strip()
        if pid is None or not activation_token:
            raise ApiError(400, "invalid_body", "неверный формат полей")
        if not ip_in_nets(source_ip, ACTIVATE_ALLOWED_NETS):
            raise ApiError(403, "source_not_allowed", "вызов разрешён только из VPN-подсети")

        now = utcnow()
        async with self._session.begin():
            point = await self._repository.get_for_update(pid)
            if point is None:
                raise ApiError(404, "point_not_found")
            if ACTIVATE_STRICT_SOURCE and point.vpn_ip and source_ip != str(point.vpn_ip):
                raise ApiError(403, "source_not_allowed", "источник не совпадает с адресом точки")
            if (
                point.status not in ("provisioned", "active")
                or point.activation_token_hash is None
                or not secrets_equal(hash_secret(activation_token, CODE_PEPPER), point.activation_token_hash)
            ):
                raise ApiError(401, "token_invalid", "токен не подходит")
            if point.status == "active":
                raise ApiError(409, "already_active", "точка уже активна")
            if point.activation_expires_at is None or point.activation_expires_at <= now:
                raise ApiError(410, "token_expired", "перевыпустите код и пройдите /provision заново")
            point.status = "active"
            point.activated_at = now
            point.updated_at = now
        return {"status": "active", "activated_at": iso(now), "server_time": iso(utcnow())}

    @staticmethod
    def _build_bundle(point_id: uuid.UUID, name: str, address: str) -> str:
        return yaml.safe_dump(
            {
                "version": 1,
                "point": {"point_id": str(point_id), "name": name, "address": address},
                "master_data": {},
            },
            allow_unicode=True,
            sort_keys=False,
        )
