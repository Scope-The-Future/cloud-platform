from collections.abc import AsyncIterator
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.auth import AuthService
from app.core.keys import KeyService
from app.infrastructure.unit_of_work import UnitOfWork

bearer = HTTPBearer(auto_error=False)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


async def get_database_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session


def get_unit_of_work(session: AsyncSession = Depends(get_database_session)) -> UnitOfWork:
    return UnitOfWork(session)


def get_key_service(unit_of_work: UnitOfWork = Depends(get_unit_of_work),
                    settings: Settings = Depends(get_settings)) -> KeyService:
    return KeyService(unit_of_work, settings)


def get_auth_service(unit_of_work: UnitOfWork = Depends(get_unit_of_work),
                     keys: KeyService = Depends(get_key_service),
                     settings: Settings = Depends(get_settings)) -> AuthService:
    return AuthService(unit_of_work, keys, settings)


async def require_admin(credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
                        auth: AuthService = Depends(get_auth_service)) -> UUID:
    if credentials is None:
        raise HTTPException(status_code=401, detail='Bearer token required')
    return await auth.require_admin(credentials.credentials)
