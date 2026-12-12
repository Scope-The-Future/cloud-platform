import asyncio
from collections.abc import Callable

from app.infrastructure.unit_of_work import UnitOfWork


class BootstrapService:
    def __init__(self, unit_of_work: UnitOfWork, hash_password: Callable[[str], str]) -> None:
        self._uow = unit_of_work
        self._hash_password = hash_password

    async def create_admin(self, login: str, password: str) -> bool:
        """Return False for an existing active admin; never elevate or reset a user."""
        login = login.strip().lower()
        if not login or len(password) < 16:
            raise ValueError('Admin login is required; password must contain at least 16 characters')
        encoded = await asyncio.to_thread(self._hash_password, password)
        async with self._uow.transaction():
            await self._uow.bootstrap.lock_bootstrap()
            if not await self._uow.bootstrap.has_migration(1):
                raise RuntimeError('Run alembic upgrade head before bootstrap')
            if not await self._uow.bootstrap.has_migration(2):
                raise RuntimeError('Run alembic upgrade head before bootstrap')
            role_id = await self._uow.bootstrap.sysadmin_role_id()
            if role_id is None:
                raise RuntimeError('MFA-protected sysadmin role is missing')
            user = await self._uow.bootstrap.user_for_update(login)
            if user is not None:
                assigned = await self._uow.bootstrap.has_active_assignment(user.id, role_id)
                if user.status != 'active' or not assigned:
                    raise RuntimeError('Existing login is not an active sysadmin; refusing to elevate or reactivate it')
                return False
            user_id = await self._uow.bootstrap.create_admin(login, encoded, role_id)
            await self._uow.audit.record(
                'identity.admin.bootstrap', 'user', str(user_id), metadata={'source': 'bootstrap'},
            )
            return True
