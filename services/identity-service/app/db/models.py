"""Mappings of migration 001. SQL migrations remain the schema authority.

No relationships are loaded implicitly and metadata.create_all is never called
by the application. Audit immutability is enforced by the migration's trigger.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
    Identity, Index, Integer, LargeBinary, MetaData, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(schema='identity')


class SchemaMigration(Base):
    __tablename__ = 'schema_migrations'
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))


class User(Base):
    __tablename__ = 'users'
    __table_args__ = (
        CheckConstraint('login=lower(btrim(login)) AND length(login)>0'),
        CheckConstraint("status IN ('active','blocked','disabled')"),
        CheckConstraint('auth_version>0'),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    login: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    auth_version: Mapped[int] = mapped_column(BigInteger, server_default=text('1'))
    password_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))


class Restaurant(Base):
    __tablename__ = 'restaurants'
    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text('true'))


class Context(Base):
    __tablename__ = 'contexts'
    __table_args__ = (CheckConstraint("code IN ('customer','restaurant_staff','office_staff')"),)
    code: Mapped[str] = mapped_column(Text, primary_key=True)


class RoleGroup(Base):
    __tablename__ = 'role_groups'
    __table_args__ = (UniqueConstraint('id', 'context'),)
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    context: Mapped[str] = mapped_column(Text, ForeignKey('identity.contexts.code'))
    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)


class Role(Base):
    __tablename__ = 'roles'
    __table_args__ = (
        ForeignKeyConstraint(['group_id', 'context'], ['identity.role_groups.id', 'identity.role_groups.context']),
        UniqueConstraint('id', 'context'),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    group_id: Mapped[UUID] = mapped_column()
    context: Mapped[str] = mapped_column(Text)
    code: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    requires_mfa: Mapped[bool] = mapped_column(Boolean, server_default=text('false'))


class Permission(Base):
    __tablename__ = 'permissions'
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    description: Mapped[str] = mapped_column(Text)


class RolePermission(Base):
    __tablename__ = 'role_permissions'
    role_id: Mapped[UUID] = mapped_column(ForeignKey('identity.roles.id'), primary_key=True)
    permission_code: Mapped[str] = mapped_column(Text, ForeignKey('identity.permissions.code'), primary_key=True)


class UserAssignment(Base):
    __tablename__ = 'user_assignments'
    __table_args__ = (
        ForeignKeyConstraint(['role_id', 'context'], ['identity.roles.id', 'identity.roles.context']),
        UniqueConstraint('id', 'user_id'),
        CheckConstraint("scope_type IN ('self','restaurant','network')"),
        CheckConstraint(
            "(context='customer' AND scope_type='self' AND restaurant_id IS NULL) OR "
            "(context='restaurant_staff' AND scope_type='restaurant' AND restaurant_id IS NOT NULL) OR "
            "(context='office_staff' AND scope_type='network' AND restaurant_id IS NULL)"
        ),
        CheckConstraint('expires_at IS NULL OR expires_at>created_at'),
        Index('unique_active_assignment', 'user_id', 'role_id',
              text("coalesce(restaurant_id,'00000000-0000-0000-0000-000000000000'::uuid)"),
              unique=True, postgresql_where=text('revoked_at IS NULL')),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    user_id: Mapped[UUID] = mapped_column(ForeignKey('identity.users.id'))
    role_id: Mapped[UUID] = mapped_column()
    context: Mapped[str] = mapped_column(Text)
    scope_type: Mapped[str] = mapped_column(Text)
    restaurant_id: Mapped[UUID | None] = mapped_column(ForeignKey('identity.restaurants.id'))
    granted_by: Mapped[UUID | None] = mapped_column(ForeignKey('identity.users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Session(Base):
    __tablename__ = 'sessions'
    __table_args__ = (
        ForeignKeyConstraint(['assignment_id', 'user_id'], ['identity.user_assignments.id', 'identity.user_assignments.user_id']),
        CheckConstraint('auth_version>0'),
        CheckConstraint("client_type IN ('browser','pos')"),
        CheckConstraint('expires_at>created_at'),
        Index('sessions_user_active', 'user_id', postgresql_where=text('revoked_at IS NULL')),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    user_id: Mapped[UUID] = mapped_column(ForeignKey('identity.users.id'))
    assignment_id: Mapped[UUID] = mapped_column()
    auth_version: Mapped[int] = mapped_column(BigInteger)
    client_type: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    mfa_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoke_reason: Mapped[str | None] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None] = mapped_column(Text)


class RefreshToken(Base):
    __tablename__ = 'refresh_tokens'
    __table_args__ = (
        UniqueConstraint('id', 'session_id'),
        ForeignKeyConstraint(['parent_id', 'session_id'], ['identity.refresh_tokens.id', 'identity.refresh_tokens.session_id']),
        CheckConstraint('octet_length(token_hash)=32'),
        CheckConstraint('expires_at>created_at'),
        CheckConstraint('parent_id IS NULL OR parent_id<>id'),
        Index('one_live_refresh', 'session_id', unique=True,
              postgresql_where=text('consumed_at IS NULL AND revoked_at IS NULL')),
        Index('refresh_expiry', 'expires_at'),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    session_id: Mapped[UUID] = mapped_column(ForeignKey('identity.sessions.id'))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    parent_id: Mapped[UUID | None] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MfaFactor(Base):
    __tablename__ = 'mfa_factors'
    __table_args__ = (Index('one_active_totp', 'user_id', unique=True, postgresql_where=text('revoked_at IS NULL')),)
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    user_id: Mapped[UUID] = mapped_column(ForeignKey('identity.users.id'))
    secret_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    encryption_key_id: Mapped[str] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_step: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))


class MfaRecoveryCode(Base):
    __tablename__ = 'mfa_recovery_codes'
    __table_args__ = (CheckConstraint('octet_length(code_hash)=32'),)
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    factor_id: Mapped[UUID] = mapped_column(ForeignKey('identity.mfa_factors.id'))
    code_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthChallenge(Base):
    __tablename__ = 'auth_challenges'
    __table_args__ = (
        CheckConstraint("purpose IN ('password_reset','email_verify','mfa_login')"),
        CheckConstraint('octet_length(token_hash)=32'), CheckConstraint('attempts>=0'),
        CheckConstraint('expires_at>created_at'),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    user_id: Mapped[UUID] = mapped_column(ForeignKey('identity.users.id'))
    purpose: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text('0'))


class SigningKey(Base):
    __tablename__ = 'signing_keys'
    __table_args__ = (
        CheckConstraint("algorithm='RS256'"), CheckConstraint("jsonb_typeof(public_jwk)='object'"),
        CheckConstraint("public_jwk->>'kty' IS NOT DISTINCT FROM 'RSA'"),
        CheckConstraint("public_jwk->>'kid' IS NOT DISTINCT FROM kid::text"),
        CheckConstraint("public_jwk ?& ARRAY['n','e']"),
        CheckConstraint("NOT public_jwk ?| ARRAY['d','p','q','dp','dq','qi','oth']"),
        CheckConstraint('NOT is_current OR (not_after IS NULL AND archived_at IS NULL AND revoked_at IS NULL)'),
        CheckConstraint('not_after IS NULL OR not_after>created_at'),
        Index('one_current_key_per_issuer', 'issuer', unique=True, postgresql_where=text('is_current')),
    )
    kid: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    issuer: Mapped[str] = mapped_column(Text)
    algorithm: Mapped[str] = mapped_column(Text, server_default=text("'RS256'"))
    public_jwk: Mapped[dict[str, Any]] = mapped_column(JSONB)
    private_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    encryption_key_id: Mapped[str] = mapped_column(Text)
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=text('false'))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    not_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RevokedAccessToken(Base):
    __tablename__ = 'revoked_access_tokens'
    __table_args__ = (Index('revoked_access_expiry', 'expires_at'),)
    jti: Mapped[UUID] = mapped_column(primary_key=True)
    session_id: Mapped[UUID | None] = mapped_column(ForeignKey('identity.sessions.id'))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))


class Device(Base):
    __tablename__ = 'devices'
    __table_args__ = (
        CheckConstraint('octet_length(credential_hash)=32'),
        CheckConstraint("status IN ('active','revoked')"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    restaurant_id: Mapped[UUID] = mapped_column(ForeignKey('identity.restaurants.id'))
    name: Mapped[str] = mapped_column(Text)
    station: Mapped[str] = mapped_column(Text)
    credential_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditEvent(Base):
    __tablename__ = 'audit_events'
    __table_args__ = (
        CheckConstraint("outcome IN ('success','failure','denied')"),
        CheckConstraint("jsonb_typeof(metadata)='object'"),
        Index('audit_time', 'occurred_at'), Index('audit_actor', 'actor_user_id', 'occurred_at'),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    actor_user_id: Mapped[UUID | None] = mapped_column(ForeignKey('identity.users.id'))
    actor_device_id: Mapped[UUID | None] = mapped_column(ForeignKey('identity.devices.id'))
    session_id: Mapped[UUID | None] = mapped_column(ForeignKey('identity.sessions.id'))
    action: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    target_type: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    restaurant_id: Mapped[UUID | None] = mapped_column(ForeignKey('identity.restaurants.id'))
    request_id: Mapped[UUID | None] = mapped_column()
    ip: Mapped[str | None] = mapped_column(INET)
    event_metadata: Mapped[dict[str, Any]] = mapped_column('metadata', JSONB, server_default=text("'{}'::jsonb"))


class OutboxEvent(Base):
    __tablename__ = 'outbox'
    __table_args__ = (
        CheckConstraint("jsonb_typeof(payload)='object'"), CheckConstraint('attempts>=0'),
        Index('pending_outbox', 'available_at', 'created_at', postgresql_where=text('published_at IS NULL')),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text('gen_random_uuid()'))
    event_type: Mapped[str] = mapped_column(Text)
    aggregate_id: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text('0'))
    last_error: Mapped[str | None] = mapped_column(Text)
    lease_token: Mapped[UUID | None] = mapped_column()
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
