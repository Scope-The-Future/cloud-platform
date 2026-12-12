from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, insert, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.types import BOOTSTRAP_LOCK, KEY_ROTATED, KEY_ROTATION_LOCK, BootstrapUser, PendingEvent
from app.db.models import (
    AuditEvent, OutboxEvent, RevokedAccessToken, Role, RolePermission,
    SchemaMigration, Session, SigningKey, User, UserAssignment,
)


class SigningKeyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_rotation(self) -> None:
        # A row lock alone cannot serialize initialization when no key exists yet.
        await self._session.execute(text('SELECT pg_advisory_xact_lock(:lock)'), {'lock': KEY_ROTATION_LOCK})

    async def current_id_for_update(self, issuer: str) -> UUID | None:
        result = await self._session.execute(
            select(SigningKey.kid).where(SigningKey.issuer == issuer, SigningKey.is_current.is_(True)).with_for_update()
        )
        return result.scalar_one_or_none()

    async def retire_current(self, issuer: str, not_after: datetime) -> None:
        await self._session.execute(
            update(SigningKey).where(SigningKey.issuer == issuer, SigningKey.is_current.is_(True))
            .values(is_current=False, not_after=not_after)
        )

    async def add(self, kid: UUID, issuer: str, encrypted: bytes, jwk: dict[str, Any], encryption_id: str) -> None:
        await self._session.execute(insert(SigningKey).values(
            kid=kid, issuer=issuer, private_encrypted=encrypted, public_jwk=jwk,
            encryption_key_id=encryption_id, is_current=True,
        ))

    async def unarchived_private_keys(self, issuer: str) -> list[bytes]:
        result = await self._session.scalars(select(SigningKey.private_encrypted).where(
            SigningKey.issuer == issuer, SigningKey.archived_at.is_(None),
        ))
        return list(result)

    async def archive_expired(self) -> None:
        await self._session.execute(update(SigningKey).where(
            SigningKey.is_current.is_(False), SigningKey.not_after <= func.now(),
            SigningKey.archived_at.is_(None),
        ).values(archived_at=func.now()))

    async def active_public_keys(self, issuer: str) -> list[dict[str, Any]]:
        result = await self._session.scalars(select(SigningKey.public_jwk).where(
            SigningKey.issuer == issuer, SigningKey.revoked_at.is_(None),
            SigningKey.archived_at.is_(None),
            or_(SigningKey.is_current.is_(True), SigningKey.not_after > func.now()),
        ).order_by(SigningKey.created_at.desc()))
        return list(result)


class OutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_rotation(self, event_id: UUID, kid: UUID, payload: dict[str, Any]) -> None:
        await self._session.execute(insert(OutboxEvent).values(
            id=event_id, event_type=KEY_ROTATED, aggregate_id=str(kid), payload=payload,
        ))

    async def pending_rotations_for_update(self) -> list[PendingEvent]:
        result = await self._session.execute(select(OutboxEvent.id, OutboxEvent.payload).where(
            OutboxEvent.published_at.is_(None), OutboxEvent.event_type == KEY_ROTATED,
        ).order_by(OutboxEvent.created_at).limit(100).with_for_update(skip_locked=True))
        return [PendingEvent(row.id, row.payload) for row in result]

    async def mark_published(self, events: list[PendingEvent]) -> None:
        await self._session.execute(update(OutboxEvent).where(
            OutboxEvent.id.in_([event.id for event in events]),
        ).values(published_at=func.now()))


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(self, action: str, target_type: str, target_id: str,
                     actor: UUID | None = None, metadata: dict[str, Any] | None = None) -> None:
        await self._session.execute(insert(AuditEvent).values(
            actor_user_id=actor, action=action, outcome='success', target_type=target_type,
            target_id=target_id, event_metadata=metadata or {},
        ))


class AccessRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def has_admin_session(self, user_id: UUID, session_id: UUID, jti: UUID) -> bool:
        # The join is intentional: authorization depends on all these current states.
        query = select(Session.id).join(User, User.id == Session.user_id).join(
            UserAssignment, UserAssignment.id == Session.assignment_id,
        ).join(Role, Role.id == UserAssignment.role_id).join(RolePermission, RolePermission.role_id == Role.id).where(
            Session.id == session_id, User.id == user_id, User.status == 'active',
            Session.auth_version == User.auth_version, Session.revoked_at.is_(None),
            Session.expires_at > func.now(), Session.mfa_verified_at.is_not(None),
            UserAssignment.revoked_at.is_(None),
            or_(UserAssignment.expires_at.is_(None), UserAssignment.expires_at > func.now()),
            Role.code == 'sysadmin', UserAssignment.context == 'office_staff',
            UserAssignment.scope_type == 'network', RolePermission.permission_code == 'keys:rotate',
            ~exists(select(RevokedAccessToken.jti).where(RevokedAccessToken.jti == jti)),
        )
        return (await self._session.execute(query)).scalar_one_or_none() is not None


class BootstrapRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_bootstrap(self) -> None:
        await self._session.execute(text('SELECT pg_advisory_xact_lock(:lock)'), {'lock': BOOTSTRAP_LOCK})

    async def has_migration(self, version: int) -> bool:
        return await self._session.scalar(select(exists().where(SchemaMigration.version == version)))

    async def seed_roles(self) -> None:
        """Execute only the shipped DML-only seed, inside the bootstrap transaction."""
        seed = (Path(__file__).resolve().parents[2] / 'db/migrations/002_roles.sql').read_text()
        seed = seed.removeprefix('BEGIN;').rstrip().removesuffix('COMMIT;')
        # 002 contains no procedural bodies or semicolons within string literals.
        # This is deliberately not a general-purpose SQL migration runner.
        for statement in seed.split(';'):
            if statement.strip():
                await self._session.execute(text(statement))

    async def sysadmin_role_id(self) -> UUID | None:
        return (await self._session.execute(select(Role.id).where(
            Role.code == 'sysadmin', Role.context == 'office_staff', Role.requires_mfa.is_(True),
        ))).scalar_one_or_none()

    async def user_for_update(self, login: str) -> BootstrapUser | None:
        row = (await self._session.execute(select(User.id, User.status).where(
            User.login == login,
        ).with_for_update())).one_or_none()
        return BootstrapUser(row.id, row.status) if row else None

    async def has_active_assignment(self, user_id: UUID, role_id: UUID) -> bool:
        return bool(await self._session.scalar(select(exists().where(
            UserAssignment.user_id == user_id, UserAssignment.role_id == role_id,
            UserAssignment.scope_type == 'network', UserAssignment.revoked_at.is_(None),
            or_(UserAssignment.expires_at.is_(None), UserAssignment.expires_at > func.now()),
        ))))

    async def create_admin(self, login: str, password_hash: str, role_id: UUID) -> UUID:
        user_id = (await self._session.execute(insert(User).values(
            login=login, password_hash=password_hash,
        ).returning(User.id))).scalar_one()
        await self._session.execute(insert(UserAssignment).values(
            user_id=user_id, role_id=role_id, context='office_staff', scope_type='network',
        ))
        return user_id
