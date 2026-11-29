import asyncio
import contextlib
import jwt
import uuid
import json
import logging
import os
from contextlib import asynccontextmanager

import pika
import redis
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.keys import KeyStore, LOCK

log = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)


def synchronize(store):
    # Serialize snapshots with rotation, including across service instances.
    cache = redis.Redis.from_url(os.environ['REDIS_URL'], socket_timeout=5, socket_connect_timeout=5)
    connection = None
    try:
        with store.connect() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            snapshot = store.active(conn)
            cache.set('jwks:current', json.dumps(snapshot), ex=60)
            pending = conn.execute("SELECT id,payload FROM outbox WHERE published_at IS NULL AND event_type='identity.key.rotated' ORDER BY created_at LIMIT 100").fetchall()
            if not pending:
                return
            params = pika.URLParameters(os.environ['RABBITMQ_URL'])
            params.socket_timeout = 5
            params.stack_timeout = 10
            params.blocked_connection_timeout = 5
            connection = pika.BlockingConnection(params)
            channel = connection.channel()
            channel.exchange_declare(exchange='identity', exchange_type='topic', durable=True)
            channel.confirm_delivery()
            for event in pending:
                channel.basic_publish(exchange='identity', routing_key='identity.key.rotated',
                    body=json.dumps(event['payload']).encode(), mandatory=True,
                    properties=pika.BasicProperties(content_type='application/json', delivery_mode=2,
                                                   message_id=str(event['id'])))
                conn.execute('UPDATE outbox SET published_at=now() WHERE id=%s', (event['id'],))
    finally:
        cache.close()
        if connection and connection.is_open:
            connection.close()


async def worker(store):
    while True:
        try:
            await asyncio.to_thread(synchronize, store)
        except Exception:
            log.exception('Key synchronization failed; retrying in 10 seconds')
        await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app):
    for name in ('REDIS_URL', 'RABBITMQ_URL', 'JWT_AUDIENCE'):
        if not os.environ[name]:
            raise ValueError(f'{name} is required')
    app.state.store = KeyStore()
    await asyncio.to_thread(app.state.store.initialize)
    task = asyncio.create_task(worker(app.state.store))
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(title='identity-service', lifespan=lifespan)


def require_admin(credentials: HTTPAuthorizationCredentials = Depends(bearer)):
    if credentials is None:
        raise HTTPException(status_code=401, detail='Bearer token required')
    store = app.state.store
    try:
        header = jwt.get_unverified_header(credentials.credentials)
        if header.get('typ') != 'at+jwt':
            raise ValueError('Wrong token type')
        key = next(k for k in store.jwks()['keys'] if k['kid'] == header.get('kid'))
        claims = jwt.decode(credentials.credentials, jwt.PyJWK.from_dict(key).key,
            algorithms=['RS256'], issuer=store.issuer, audience=os.environ['JWT_AUDIENCE'],
            options={'require': ['exp','iat','iss','aud','sub','sid','jti']})
        user_id, session_id, jti = (uuid.UUID(claims[k]) for k in ('sub','sid','jti'))
    except (jwt.PyJWTError, ValueError, TypeError, StopIteration, KeyError):
        raise HTTPException(status_code=401, detail='Invalid access token')
    with store.connect() as conn:
        allowed = conn.execute("""
            SELECT 1 FROM sessions s JOIN users u ON u.id=s.user_id
            JOIN user_assignments a ON a.id=s.assignment_id
            JOIN roles r ON r.id=a.role_id
            JOIN role_permissions rp ON rp.role_id=r.id
            WHERE s.id=%s AND u.id=%s AND u.status='active'
              AND s.auth_version=u.auth_version AND s.revoked_at IS NULL
              AND s.expires_at>now() AND s.mfa_verified_at IS NOT NULL
              AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at>now())
              AND r.code='sysadmin' AND a.context='office_staff' AND a.scope_type='network'
              AND rp.permission_code='keys:rotate'
              AND NOT EXISTS(SELECT 1 FROM revoked_access_tokens WHERE jti=%s)
        """, (session_id, user_id, jti)).fetchone()
    if not allowed:
        raise HTTPException(status_code=403, detail='Active sysadmin MFA session required')
    return user_id


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.get('/data')
def get_data():
    return {'service': 'identity-service', 'message': 'Привет'}


@app.get('/.well-known/jwks.json')
def jwks():
    return app.state.store.jwks()


@app.post('/admin/keys/rotate')
def rotate(actor=Depends(require_admin)):
    return {'kid': app.state.store.rotate(actor=actor), 'publication': 'queued'}
