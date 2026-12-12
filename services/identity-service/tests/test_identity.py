"""Unit tests and integration tests using disposable PostgreSQL databases."""
import asyncio
import os
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import jwt
import psycopg
from argon2 import PasswordHasher
from cryptography.fernet import Fernet, InvalidToken
from psycopg import sql
from sqlalchemy import func, insert, inspect, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import get_database_session, get_settings
from app.config import Settings
from app.core.auth import decode_access_token
from app.core.bootstrap import BootstrapService
from app.core.errors import ConflictError, InvalidAccessToken
from app.core.keys import KeyService, generate_key
from app.core.synchronization import SynchronizationService
from app.db.database import build_engine, build_session_factory
from app.db.models import Base, AuditEvent, OutboxEvent, SigningKey, User, UserAssignment, Session, RevokedAccessToken
from app.infrastructure.repositories import AuditRepository, OutboxRepository
from app.infrastructure.unit_of_work import UnitOfWork
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]


def settings():
    return Settings('postgresql://unused/unused', 'test-identity', 'test-api', 'v1',
                    Fernet.generate_key().decode(), 'redis://unused/0', 'amqp://unused/')


class CoreTest(unittest.TestCase):
    def test_key_material(self):
        cipher = Fernet(Fernet.generate_key())
        kid = uuid4()
        jwk, encrypted = generate_key(kid, cipher)
        self.assertEqual(jwk['kid'], str(kid))
        self.assertEqual(jwk['e'], 'AQAB')
        self.assertFalse({'d', 'p', 'q', 'dp', 'dq', 'qi', 'oth'} & jwk.keys())
        self.assertNotIn(b'PRIVATE KEY', encrypted)
        self.assertIn(b'PRIVATE KEY', cipher.decrypt(encrypted))
        with self.assertRaises(InvalidToken):
            Fernet(Fernet.generate_key()).decrypt(encrypted)
        now = datetime.now(timezone.utc)
        claims = dict(iss='issuer', aud='api', sub=str(uuid4()), sid=str(uuid4()), jti=str(uuid4()),
                      iat=now, exp=now + timedelta(minutes=10))
        token = jwt.encode(claims, cipher.decrypt(encrypted), algorithm='RS256', headers={'kid': str(kid), 'typ': 'at+jwt'})
        self.assertEqual(tuple(map(str, decode_access_token(token, [jwk], 'issuer', 'api'))),
                         tuple(claims[name] for name in ('sub', 'sid', 'jti')))
        for issuer, audience in [('wrong', 'api'), ('issuer', 'wrong')]:
            with self.assertRaises(InvalidAccessToken):
                decode_access_token(token, [jwk], issuer, audience)

    def test_config_and_urls(self):
        with self.assertRaises(ValueError):
            replace(settings(), grace_days=0)
        for scheme in ('postgres', 'postgresql', 'postgresql+psycopg', 'postgresql+asyncpg'):
            engine = build_engine(f'{scheme}://user:p%40ss@localhost/db?sslmode=verify-full')
            self.assertEqual(engine.url.drivername, 'postgresql+asyncpg')
            self.assertEqual(engine.url.password, 'p@ss')
            self.assertNotIn('sslmode', engine.url.query)
        with self.assertRaises(ValueError):
            build_engine('sqlite:///test.db')
        config = settings()
        self.assertNotIn(config.encryption_key, repr(config))


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'Dedicated PostgreSQL test server required')
class IntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Never clear the supplied database; create and drop only a unique test DB.
        self.admin_url = make_url(os.environ['TEST_DATABASE_URL']).set(drivername='postgresql')
        self.dbname = 'identity_test_' + uuid4().hex
        self.engine = None
        with psycopg.connect(self.admin_url.render_as_string(hide_password=False), autocommit=True) as conn:
            conn.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(self.dbname)))
        self.addAsyncCleanup(self.cleanup)
        self.url = self.admin_url.set(database=self.dbname).render_as_string(hide_password=False)
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute((ROOT / 'db/migrations/001_identity.sql').read_text())
            if self._testMethodName != 'test_bootstrap_applies_seed_atomically':
                conn.execute((ROOT / 'db/migrations/002_roles.sql').read_text())
        self.engine = build_engine(self.url)
        self.factory = build_session_factory(self.engine)
        self.config = replace(settings(), database_url=self.url)

    async def cleanup(self):
        if self.engine:
            await self.engine.dispose()
        with psycopg.connect(self.admin_url.render_as_string(hide_password=False), autocommit=True) as conn:
            conn.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(self.dbname)))

    async def rotate(self, **kwargs):
        async with self.factory() as session:
            return await KeyService(UnitOfWork(session), self.config).rotate(**kwargs)

    async def initialize(self):
        async with self.factory() as session:
            await KeyService(UnitOfWork(session), self.config).initialize()

    async def jwks(self):
        async with self.factory() as session:
            return await KeyService(UnitOfWork(session), self.config).jwks()

    async def counts(self):
        async with self.factory() as session:
            return tuple([await session.scalar(select(func.count()).select_from(model))
                          for model in (SigningKey, OutboxEvent, AuditEvent)])

    async def test_lifecycle_and_concurrent_initialization(self):
        await asyncio.gather(*(self.initialize() for _ in range(6)))
        self.assertEqual(await self.counts(), (1, 1, 1))
        original = (await self.jwks())['keys'][0]['kid']
        new = await self.rotate()
        self.assertEqual({k['kid'] for k in (await self.jwks())['keys']}, {original, new})
        async with self.factory.begin() as session:
            row = (await session.scalars(select(SigningKey).where(SigningKey.is_current.is_(True)))).one()
            self.assertNotIn(b'PRIVATE KEY', row.private_encrypted)
            self.assertIn(b'PRIVATE KEY', Fernet(self.config.encryption_key.encode()).decrypt(row.private_encrypted))
            now = datetime.now(timezone.utc)
            await session.execute(update(SigningKey).where(SigningKey.kid == UUID(original)).values(
                created_at=now-timedelta(days=2), not_after=now-timedelta(seconds=1)))
        self.assertEqual([k['kid'] for k in (await self.jwks())['keys']], [new])
        async with self.factory() as session:
            self.assertIsNotNone(await session.scalar(select(SigningKey.archived_at).where(SigningKey.kid == UUID(original))))
            events = list(await session.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at)))
            self.assertIsNone(events[0].payload['previous_kid'])
            self.assertEqual(events[1].payload['previous_kid'], original)
        self.assertEqual(await self.counts(), (2, 2, 2))

    async def test_concurrent_rotations(self):
        await self.initialize()
        kids = await asyncio.gather(*(self.rotate() for _ in range(4)))
        self.assertEqual(len(set(kids)), 4)
        async with self.factory() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(SigningKey).where(SigningKey.is_current.is_(True))), 1)
        self.assertEqual(await self.counts(), (5, 5, 5))

    async def test_rollback_after_outbox_insert(self):
        await self.initialize()
        snapshot = await self.jwks()
        with patch.object(AuditRepository, 'record', new=AsyncMock(side_effect=RuntimeError('audit failed'))):
            with self.assertRaises(RuntimeError):
                await self.rotate()
        self.assertEqual(await self.jwks(), snapshot)
        self.assertEqual(await self.counts(), (1, 1, 1))

    async def test_constraint_failure_rolls_back(self):
        await self.initialize()
        snapshot = await self.jwks()
        with self.assertRaises(ConflictError) as error:
            await self.rotate(actor=uuid4())
        self.assertEqual(str(error.exception), 'Database constraint violation')
        self.assertEqual(await self.jwks(), snapshot)
        self.assertEqual(await self.counts(), (1, 1, 1))
        kid = uuid4()
        with self.assertRaises(IntegrityError):
            async with self.factory.begin() as session:
                await session.execute(insert(SigningKey).values(kid=kid, issuer=self.config.issuer,
                    public_jwk={**snapshot['keys'][0], 'kid': str(kid)}, private_encrypted=b'test',
                    encryption_key_id='v1', is_current=True))

    async def test_wrong_encryption_key_and_issuer_isolation(self):
        await self.initialize()
        snapshot = await self.jwks()
        async with self.factory() as session:
            with self.assertRaises(InvalidToken):
                await KeyService(UnitOfWork(session), replace(self.config, encryption_key=Fernet.generate_key().decode())).initialize()
            other = KeyService(UnitOfWork(session), replace(self.config, issuer='other'))
            await other.initialize()
            self.assertEqual(len((await other.jwks())['keys']), 1)
        self.assertEqual(await self.jwks(), snapshot)

    async def test_outbox_retry_and_skip_locked(self):
        await self.initialize()
        async with self.factory.begin() as first, self.factory.begin() as second:
            self.assertEqual(len(await OutboxRepository(first).pending_rotations_for_update()), 1)
            self.assertEqual(await OutboxRepository(second).pending_rotations_for_update(), [])
        cache, publisher = AsyncMock(), AsyncMock()
        async with self.factory() as session:
            service = SynchronizationService(UnitOfWork(session), self.config.issuer, cache, publisher)
            cache.set_current.side_effect = RuntimeError('cache unavailable')
            with self.assertRaises(RuntimeError):
                await service.synchronize()
            publisher.publish.assert_not_awaited()
            cache.set_current.side_effect = None
            publisher.publish.side_effect = RuntimeError('confirm lost')
            with self.assertRaises(RuntimeError):
                await service.synchronize()
            pending = publisher.publish.call_args.args[0]
            publisher.publish.side_effect = None
            await service.synchronize()
            self.assertEqual(publisher.publish.call_args.args[0], pending)
            await service.synchronize()
            self.assertEqual(publisher.publish.await_count, 2)
        async with self.factory() as session:
            self.assertIsNotNone(await session.scalar(select(OutboxEvent.published_at)))

    async def bootstrap(self, password='integration-password-123'):
        async with self.factory() as session:
            return await BootstrapService(UnitOfWork(session), PasswordHasher().hash).create_admin(' Admin ', password)

    async def test_bootstrap_applies_seed_atomically(self):
        with patch.object(AuditRepository, 'record', new=AsyncMock(side_effect=RuntimeError('fail'))):
            with self.assertRaises(RuntimeError):
                await self.bootstrap()
        with psycopg.connect(self.url) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM identity.contexts').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT count(*) FROM identity.schema_migrations').fetchone()[0], 1)
        self.assertTrue(await self.bootstrap())
        self.assertFalse(await self.bootstrap('different-password-123'))
        async with self.factory() as session:
            user = (await session.scalars(select(User))).one()
            self.assertTrue(PasswordHasher().verify(user.password_hash, 'integration-password-123'))
            self.assertEqual(await session.scalar(select(func.count()).select_from(UserAssignment)), 1)

    async def test_bootstrap_refuses_elevation(self):
        async with self.factory.begin() as session:
            await session.execute(insert(User).values(login='admin', password_hash='untouched'))
        with self.assertRaisesRegex(RuntimeError, 'refusing to elevate'):
            await self.bootstrap()
        async with self.factory() as session:
            self.assertEqual(await session.scalar(select(User.password_hash)), 'untouched')
            self.assertEqual(await session.scalar(select(func.count()).select_from(UserAssignment)), 0)

    async def test_migrations_smoke_and_model_columns(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            smoke = '\n'.join(line for line in (ROOT / 'db/smoke.sql').read_text().splitlines() if not line.startswith('\\'))
            conn.execute(smoke)
        def check(connection):
            inspector = inspect(connection)
            self.assertEqual(set(inspector.get_table_names(schema='identity')), {table.name for table in Base.metadata.tables.values()})
            for table in Base.metadata.sorted_tables:
                columns = {column['name']: column for column in inspector.get_columns(table.name, schema='identity')}
                self.assertEqual(set(columns), set(table.columns.keys()))
                for column in table.columns:
                    self.assertEqual(columns[column.name]['nullable'], column.nullable, f'{table.name}.{column.name}')
                    self.assertEqual(str(columns[column.name]['type'].compile(dialect=connection.dialect)), str(column.type.compile(dialect=connection.dialect)))
                self.assertEqual(set(inspector.get_pk_constraint(table.name, schema='identity')['constrained_columns']), {column.name for column in table.primary_key})
                actual_fk = {(tuple(fk['constrained_columns']), fk['referred_table'], tuple(fk['referred_columns'])) for fk in inspector.get_foreign_keys(table.name, schema='identity')}
                model_fk = {(tuple(element.parent.name for element in fk.elements), fk.referred_table.name, tuple(element.column.name for element in fk.elements)) for fk in table.foreign_key_constraints}
                self.assertEqual(actual_fk, model_fk, table.name)
                self.assertEqual(len(inspector.get_check_constraints(table.name, schema='identity')), sum(type(c).__name__ == 'CheckConstraint' for c in table.constraints), table.name)
        async with self.engine.connect() as conn:
            await conn.run_sync(check)

    async def test_runtime_permissions(self):
        role = 'identity_runtime_' + uuid4().hex
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
            try:
                conn.execute((ROOT / 'db/grants.sql').read_text().replace('identity_app', role))
                conn.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(role)))
                conn.execute("INSERT INTO identity.audit_events(action,outcome) VALUES('test','success')")
                for statement in ('DELETE FROM identity.audit_events', 'UPDATE identity.audit_events SET action=action',
                                  'TRUNCATE identity.users CASCADE', 'SELECT * FROM identity.schema_migrations',
                                  'CREATE TABLE identity.forbidden(id int)'):
                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        conn.execute(statement)
            finally:
                conn.execute('RESET ROLE')
                conn.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)))
                conn.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))

    async def test_http_contract_and_authorization(self):
        await self.initialize()
        await self.bootstrap()
        now = datetime.now(timezone.utc)
        sid, jti = uuid4(), uuid4()
        async with self.factory.begin() as session:
            uid = await session.scalar(select(User.id))
            assignment = await session.scalar(select(UserAssignment.id))
            await session.execute(insert(Session).values(id=sid, user_id=uid, assignment_id=assignment,
                auth_version=1, client_type='browser', expires_at=now+timedelta(days=1), mfa_verified_at=now))
            key = (await session.scalars(select(SigningKey))).one()
            private = Fernet(self.config.encryption_key.encode()).decrypt(key.private_encrypted)
            kid = str(key.kid)
        claims = dict(iss=self.config.issuer, aud=self.config.audience, sub=str(uid), sid=str(sid), jti=str(jti),
                      iat=now, exp=now+timedelta(minutes=10))
        token = jwt.encode(claims, private, algorithm='RS256', headers={'kid': kid, 'typ': 'at+jwt'})
        app = create_app()
        async def override_session():
            async with self.factory() as session:
                yield session
        app.dependency_overrides[get_database_session] = override_session
        app.dependency_overrides[get_settings] = lambda: self.config
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            self.assertEqual((await client.get('/health')).json(), {'status': 'ok'})
            self.assertEqual((await client.get('/data')).json(), {'service': 'identity-service', 'message': 'Привет'})
            self.assertEqual((await client.get('/.well-known/jwks.json')).json(), await self.jwks())
            self.assertEqual((await client.post('/admin/keys/rotate')).json(), {'detail': 'Bearer token required'})
            self.assertEqual((await client.post('/admin/keys/rotate', headers={'Authorization': 'Bearer broken'})).status_code, 401)
            headers = {'Authorization': 'Bearer ' + token}
            response = await client.post('/admin/keys/rotate', headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(set(response.json()), {'kid', 'publication'})
            self.assertEqual(response.json()['publication'], 'queued')
            for column, value, restore in [('mfa_verified_at', None, now), ('revoked_at', now, None), ('auth_version', 2, 1),
                                            ('expires_at', now-timedelta(seconds=1), now+timedelta(days=1))]:
                async with self.factory.begin() as session:
                    await session.execute(update(Session).values(**{column: value, 'created_at': now-timedelta(days=1)}))
                denied = await client.post('/admin/keys/rotate', headers=headers)
                self.assertEqual(denied.status_code, 403, column)
                async with self.factory.begin() as session:
                    await session.execute(update(Session).values(**{column: restore}))
            async with self.factory.begin() as session:
                await session.execute(insert(RevokedAccessToken).values(jti=jti, session_id=sid, expires_at=now+timedelta(minutes=10), reason='test'))
            self.assertEqual((await client.post('/admin/keys/rotate', headers=headers)).status_code, 403)
