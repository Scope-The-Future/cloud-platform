"""Unit tests and integration tests using disposable PostgreSQL databases."""
import asyncio
import os
import ssl
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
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
from app.db.database import build_engine, build_session_factory, tls_options
from app.db.models import Base, AuditEvent, OutboxEvent, SigningKey, User, UserAssignment, Session, Role, RolePermission, RevokedAccessToken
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

    def test_tls_require_and_verify_full(self):
        query = {'sslmode': 'require'}
        context = tls_options(query)
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(context.check_hostname)
        self.assertEqual(query, {})
        query = {'sslmode': 'verify-full'}
        context = tls_options(query)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        query = {'sslmode': 'verify-full', 'sslrootcert': '/ca.pem', 'sslcert': '/client.pem', 'sslkey': '/key.pem'}
        with patch('app.db.database.ssl.create_default_context') as create:
            context = tls_options(query)
            create.assert_called_once_with(cafile='/ca.pem')
            context.load_cert_chain.assert_called_once_with(certfile='/client.pem', keyfile='/key.pem')
            self.assertTrue(context.check_hostname)
        self.assertEqual(query, {})
        with self.assertRaises(ValueError):
            tls_options({'sslmode': 'disable', 'sslrootcert': '/ca.pem'})

    def test_secret_file_configuration(self):
        import tempfile
        from app.config import read_secret
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'secret'
            path.write_text('file-secret\n')
            with patch.dict(os.environ, {'TEST_SECRET_FILE': str(path)}, clear=True):
                self.assertEqual(read_secret('TEST_SECRET'), 'file-secret')
                os.environ['TEST_SECRET'] = 'another-secret'
                with self.assertRaises(ValueError):
                    read_secret('TEST_SECRET')


class CacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_cache_keys_are_per_issuer(self):
        from app.infrastructure.messaging import RedisJwksCache
        cache = RedisJwksCache('redis://unused/0')
        cache._client = AsyncMock()
        await cache.set_current('issuer-a', '00000000000000000001', {'keys': []})
        first = cache._client.eval.call_args.args
        await cache.set_current('issuer-b', '00000000000000000002', {'keys': []})
        second = cache._client.eval.call_args.args
        self.assertEqual(first[2:4], ('jwks:{issuer-a}', 'jwks-version:{issuer-a}'))
        self.assertNotEqual(first[2], second[2])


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
        if self._testMethodName == 'test_alembic_adopts_legacy_and_bootstrap_requires_seed':
            with psycopg.connect(self.url, autocommit=True) as conn:
                conn.execute((ROOT / 'db/migrations/001_identity.sql').read_text())
        else:
            self.upgrade()
        self.engine = build_engine(self.url)
        self.factory = build_session_factory(self.engine)
        self.config = replace(settings(), database_url=self.url)

    def upgrade(self):
        subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', 'head'],
                       cwd=ROOT, env={**os.environ, 'DATABASE_URL': self.url},
                       check=True, capture_output=True, text=True)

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
            self.assertIsNone(await session.scalar(select(SigningKey.archived_at).where(SigningKey.kid == UUID(original))))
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
        await self.rotate()
        async with self.factory.begin() as first, self.factory.begin() as second:
            one = await OutboxRepository(first).claim_rotation(self.config.issuer)
            two = await OutboxRepository(second).claim_rotation(self.config.issuer)
            self.assertNotEqual(one.id, two.id)
        # Leased rows are not immediately eligible for a second worker.
        async with self.factory.begin() as session:
            self.assertIsNone(await OutboxRepository(session).claim_rotation(self.config.issuer))
            await session.execute(update(OutboxEvent).values(available_at=func.now()))
        cache, publisher = AsyncMock(), AsyncMock()
        cache.set_current.side_effect = RuntimeError('cache unavailable')
        publisher.publish.side_effect = [RuntimeError('poison'), None]
        async with self.factory() as session:
            service = SynchronizationService(UnitOfWork(session), self.config.issuer, cache, publisher)
            await service.synchronize()
        self.assertEqual(publisher.publish.await_count, 2)
        async with self.factory.begin() as session:
            events = list(await session.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at)))
            self.assertEqual(events[0].last_error, 'RuntimeError')
            self.assertIsNone(events[0].published_at)
            self.assertIsNotNone(events[1].published_at)
            await session.execute(update(OutboxEvent).where(OutboxEvent.id == events[0].id).values(
                available_at=func.now(), attempts=9))
        publisher.publish.side_effect = RuntimeError('still poison')
        async with self.factory() as session:
            await SynchronizationService(UnitOfWork(session), self.config.issuer, cache, publisher).synchronize()
        async with self.factory() as session:
            event = await session.get(OutboxEvent, events[0].id)
            self.assertEqual(event.attempts, 10)
            self.assertIsNotNone(event.dead_lettered_at)

    async def test_network_calls_release_transaction_and_rotation_lock(self):
        await self.initialize()
        cache, publisher = AsyncMock(), AsyncMock()
        async with self.factory() as session:
            async def publish(events):
                self.assertFalse(session.in_transaction())
                # This would time out if the worker held the rotation advisory lock.
                await asyncio.wait_for(self.rotate(), timeout=3)
            publisher.publish.side_effect = publish
            service = SynchronizationService(UnitOfWork(session), self.config.issuer, cache, publisher)
            # Stop after the first event to avoid intentionally generating 100 more rotations.
            real_claim = service._uow.outbox.claim_rotation
            claims = 0
            async def claim(issuer):
                nonlocal claims
                claims += 1
                return await real_claim(issuer) if claims == 1 else None
            service._uow.outbox.claim_rotation = claim
            await service.synchronize()
        self.assertEqual(publisher.publish.await_count, 1)

    async def test_jwks_is_read_only_and_worker_archives(self):
        old = UUID(await self.rotate())
        await self.rotate()
        async with self.factory.begin() as session:
            now = datetime.now(timezone.utc)
            await session.execute(update(SigningKey).where(SigningKey.kid == old).values(
                created_at=now-timedelta(days=2), not_after=now-timedelta(days=1)))
        from sqlalchemy import text
        async with self.factory() as session:
            async with session.begin():
                await session.execute(text('SET TRANSACTION READ ONLY'))
                keys = await UnitOfWork(session).keys.active_public_keys(self.config.issuer)
                self.assertEqual(len(keys), 1)
            with patch.object(UnitOfWork(session).keys.__class__, 'archive_expired', side_effect=AssertionError('GET writes')):
                self.assertEqual(len((await KeyService(UnitOfWork(session), self.config).jwks())['keys']), 1)
            await SynchronizationService(UnitOfWork(session), self.config.issuer, AsyncMock(), AsyncMock()).synchronize()
        async with self.factory() as session:
            self.assertIsNotNone(await session.scalar(select(SigningKey.archived_at).where(SigningKey.kid == old)))

    async def test_expired_lease_is_reclaimed_and_old_ack_cannot_win(self):
        await self.initialize()
        async with self.factory.begin() as session:
            first = await OutboxRepository(session).claim_rotation(self.config.issuer)
            await session.execute(update(OutboxEvent).values(available_at=func.now()))
        async with self.factory.begin() as session:
            second = await OutboxRepository(session).claim_rotation(self.config.issuer)
            self.assertEqual(first.id, second.id)
            self.assertNotEqual(first.lease_token, second.lease_token)
            await OutboxRepository(session).mark_published(first)
        async with self.factory.begin() as session:
            self.assertIsNone(await session.scalar(select(OutboxEvent.published_at)))
            await OutboxRepository(session).mark_published(second)

    async def bootstrap(self, password='integration-password-123'):
        async with self.factory() as session:
            return await BootstrapService(UnitOfWork(session), PasswordHasher().hash).create_admin(' Admin ', password)

    async def test_alembic_adopts_legacy_and_bootstrap_requires_seed(self):
        with self.assertRaisesRegex(RuntimeError, 'alembic upgrade head'):
            await self.bootstrap()
        self.upgrade()
        self.assertTrue(await self.bootstrap())
        self.upgrade()  # Repeat migrations must not reset catalog, user or password.
        self.assertFalse(await self.bootstrap('different-password-123'))
        async with self.factory() as session:
            user = (await session.scalars(select(User))).one()
            self.assertTrue(PasswordHasher().verify(user.password_hash, 'integration-password-123'))
        with psycopg.connect(self.url) as conn:
            self.assertEqual(conn.execute('SELECT version_num FROM public.alembic_version').fetchone()[0], '0003_outbox_delivery')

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
            support_role = await session.scalar(select(Role.id).where(Role.code == 'support'))
            await session.execute(insert(RolePermission).values(role_id=support_role, permission_code='keys:rotate'))
            await session.execute(insert(UserAssignment).values(user_id=uid, role_id=support_role,
                context='office_staff', scope_type='network'))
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
