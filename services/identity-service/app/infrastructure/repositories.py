from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Sequence, Text, cast, exists, func, insert, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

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

    async def next_cache_revision(self) -> str:
        # Serialize only snapshot readers until commit, never broker/cache I/O.
        # This lock is distinct from rotation: revision order matches read order.
        await self._session.execute(text('SELECT pg_advisory_xact_lock(:lock)'), {'lock': 8182051})
        revision = await self._session.scalar(select(Sequence('jwks_cache_revision', schema='identity').next_value()))
        return str(revision).zfill(20)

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

    def _issuer_filter(self, issuer: str) -> ColumnElement[bool]:
        return exists(select(SigningKey.kid).where(
            cast(SigningKey.kid, Text) == OutboxEvent.aggregate_id, SigningKey.issuer == issuer,
        ))

    async def claim_rotation(self, issuer: str, lease_seconds: int = 60) -> PendingEvent | None:
        event = (await self._session.scalars(select(OutboxEvent).where(
            OutboxEvent.published_at.is_(None), OutboxEvent.dead_lettered_at.is_(None),
            OutboxEvent.event_type == KEY_ROTATED, OutboxEvent.available_at <= func.now(),
            OutboxEvent.attempts < 10, self._issuer_filter(issuer),
        ).order_by(OutboxEvent.created_at).limit(1).with_for_update(skip_locked=True))).one_or_none()
        if event is None:
            return None
        event.attempts += 1
        event.lease_token = uuid4()
        event.available_at = await self._session.scalar(select(func.now())) + timedelta(seconds=lease_seconds)
        await self._session.flush()
        return PendingEvent(event.id, event.payload, event.attempts, event.lease_token)

    async def mark_published(self, event: PendingEvent) -> None:
        await self._session.execute(update(OutboxEvent).where(
            OutboxEvent.id == event.id, OutboxEvent.lease_token == event.lease_token,
            OutboxEvent.published_at.is_(None),
        ).values(published_at=func.now(), lease_token=None, last_error=None))

    async def mark_failed(self, event: PendingEvent, error_type: str) -> None:
        now = await self._session.scalar(select(func.now()))
        await self._session.execute(update(OutboxEvent).where(
            OutboxEvent.id == event.id, OutboxEvent.lease_token == event.lease_token,
            OutboxEvent.published_at.is_(None),
        ).values(
            lease_token=None, last_error=error_type[:128],
            available_at=now + timedelta(seconds=min(3600, 2 ** event.attempts)),
            dead_lettered_at=now if event.attempts >= 10 else None,
        ))

    async def quarantine_exhausted(self, issuer: str) -> list[UUID]:
        # Also recover a worker crash during the final leased attempt.
        result = await self._session.scalars(update(OutboxEvent).where(
            OutboxEvent.published_at.is_(None), OutboxEvent.dead_lettered_at.is_(None),
            OutboxEvent.available_at <= func.now(), OutboxEvent.attempts >= 10,
            OutboxEvent.event_type == KEY_ROTATED, self._issuer_filter(issuer),
        ).values(dead_lettered_at=func.now(), lease_token=None,
                 last_error='Delivery attempts exhausted').returning(OutboxEvent.id))
        return list(result)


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
        return bool(await self._session.scalar(select(query.exists())))


class BootstrapRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_bootstrap(self) -> None:
        await self._session.execute(text('SELECT pg_advisory_xact_lock(:lock)'), {'lock': BOOTSTRAP_LOCK})

    async def has_migration(self, version: int) -> bool:
        return await self._session.scalar(select(exists().where(SchemaMigration.version == version)))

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
