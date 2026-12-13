import asyncio
from typing import Any
from uuid import UUID

import jwt

from app.config import Settings
from app.core.errors import AdminSessionRequired, InvalidAccessToken
from app.core.keys import KeyService
from app.infrastructure.unit_of_work import UnitOfWork


def decode_access_token(token: str, keys: list[dict[str, Any]], issuer: str, audience: str) -> tuple[UUID, UUID, UUID]:
    try:
        header = jwt.get_unverified_header(token)
        if header.get('typ') != 'at+jwt':
            raise ValueError('Wrong token type')
        key = next(key for key in keys if key['kid'] == header.get('kid'))
        claims = jwt.decode(
            token, jwt.PyJWK.from_dict(key).key, algorithms=['RS256'], issuer=issuer, audience=audience,
            options={'require': ['exp', 'iat', 'iss', 'aud', 'sub', 'sid', 'jti']},
        )
        if any(not isinstance(claims[name], str) for name in ('sub', 'sid', 'jti')):
            raise ValueError('Invalid identity claim')
        return UUID(claims['sub']), UUID(claims['sid']), UUID(claims['jti'])
    except (jwt.PyJWTError, ValueError, TypeError, StopIteration, KeyError) as error:
        raise InvalidAccessToken('Invalid access token') from error


class AuthService:
    def __init__(self, unit_of_work: UnitOfWork, keys: KeyService, settings: Settings) -> None:
        self._uow = unit_of_work
        self._keys = keys
        self._settings = settings

    async def require_admin(self, token: str) -> UUID:
        snapshot = await self._keys.jwks()
        user_id, session_id, jti = await asyncio.to_thread(
            decode_access_token, token, snapshot['keys'], self._settings.issuer, self._settings.audience,
        )
        async with self._uow.transaction():
            if not await self._uow.access.has_admin_session(user_id, session_id, jti):
                raise AdminSessionRequired('Active sysadmin MFA session required')
        return user_id
