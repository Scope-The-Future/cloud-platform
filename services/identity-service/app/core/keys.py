import asyncio
import base64
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import Settings
from app.core.types import KEY_ROTATED
from app.infrastructure.unit_of_work import UnitOfWork


def b64int(value: int) -> str:
    return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, 'big')).rstrip(b'=').decode()


def generate_key(kid: UUID, cipher: Fernet) -> tuple[dict[str, Any], bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_numbers()
    jwk = {'kty': 'RSA', 'use': 'sig', 'alg': 'RS256', 'kid': str(kid), 'n': b64int(public.n), 'e': b64int(public.e)}
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return jwk, cipher.encrypt(pem)


class KeyService:
    def __init__(self, unit_of_work: UnitOfWork, settings: Settings) -> None:
        self._uow = unit_of_work
        self._settings = settings
        self._cipher = Fernet(settings.encryption_key.encode())

    async def initialize(self) -> None:
        await self.rotate(only_if_missing=True)
        async with self._uow.transaction():
            encrypted_keys = await self._uow.keys.unarchived_private_keys(self._settings.issuer)
            for encrypted in encrypted_keys:
                self._cipher.decrypt(encrypted)

    async def rotate(self, only_if_missing: bool = False, actor: UUID | None = None) -> str:
        async with self._uow.transaction():
            await self._uow.keys.lock_rotation()
            current = await self._uow.keys.current_id_for_update(self._settings.issuer)
            if current is not None and only_if_missing:
                return str(current)
            kid = uuid4()
            jwk, encrypted = await asyncio.to_thread(generate_key, kid, self._cipher)
            now = datetime.now(timezone.utc)
            await self._uow.keys.retire_current(self._settings.issuer, now + timedelta(days=self._settings.grace_days))
            await self._uow.keys.add(kid, self._settings.issuer, encrypted, jwk, self._settings.encryption_id)
            event_id = uuid4()
            payload = {
                'id': str(event_id), 'type': KEY_ROTATED, 'kid': str(kid),
                'previous_kid': str(current) if current else None, 'occurred_at': now.isoformat(),
            }
            await self._uow.outbox.add_rotation(event_id, kid, payload)
            await self._uow.audit.record(KEY_ROTATED, 'signing_key', str(kid), actor=actor)
            return str(kid)

    async def jwks(self) -> dict[str, Any]:
        async with self._uow.transaction():
            await self._uow.keys.archive_expired()
            return {'keys': await self._uow.keys.active_public_keys(self._settings.issuer)}
