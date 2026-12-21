"""Password login for existing customer assignments."""
import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import or_, select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.api.dependencies import get_database_session, get_settings
from app.config import Settings
from app.db.models import Role, Session, SigningKey, User, UserAssignment

router = APIRouter()
hasher = PasswordHasher()
# A missing account takes the same costly verification path as an existing one.
DUMMY_HASH = hasher.hash('identity-customer-invalid-password')


class LoginRequest(BaseModel):
    login: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


def verify(encoded: str, password: str) -> bool:
    try:
        return hasher.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False


@router.post('/api/v1/customer/login')
async def login(body: LoginRequest, request: Request,
                session: AsyncSession = Depends(get_database_session),
                settings: Settings = Depends(get_settings)):
    name = body.login.strip().lower()
    if not name:
        raise HTTPException(401, 'Неверный логин или пароль')
    # Account and source limits are shared across replicas. Fail closed if Redis is down.
    client_ip = request.client.host if request.client else 'unknown'
    keys = ['identity:login:account:' + hashlib.sha256(name.encode()).hexdigest(),
            'identity:login:source:' + hashlib.sha256(client_ip.encode()).hexdigest()]
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        for key, limit in zip(keys, (10, 100)):
            count = await redis.eval("local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n", 1, key, 900)
            if count > limit:
                raise HTTPException(429, 'Слишком много попыток. Попробуйте позже')
    except RedisError:
        raise HTTPException(503, 'Вход временно недоступен')
    finally:
        await redis.aclose()

    async with session.begin():
        user = (await session.execute(select(User).where(User.login == name).with_for_update())).scalar_one_or_none()
        valid = await asyncio.to_thread(verify, user.password_hash if user else DUMMY_HASH, body.password)
        if not user or not valid or user.status != 'active':
            raise HTTPException(401, 'Неверный логин или пароль')
        assignment = (await session.execute(
            select(UserAssignment).join(Role, Role.id == UserAssignment.role_id).where(
                UserAssignment.user_id == user.id, UserAssignment.context == 'customer',
                UserAssignment.scope_type == 'self', UserAssignment.revoked_at.is_(None),
                or_(UserAssignment.expires_at.is_(None), UserAssignment.expires_at > func.now()),
                Role.code == 'customer', Role.requires_mfa.is_(False),
            ).limit(1)
        )).scalar_one_or_none()
        if assignment is None:
            raise HTTPException(403, 'Нет активного клиентского профиля')
        key = (await session.execute(select(SigningKey).where(
            SigningKey.issuer == settings.issuer, SigningKey.is_current.is_(True),
            SigningKey.revoked_at.is_(None), SigningKey.archived_at.is_(None),
        ))).scalar_one_or_none()
        if key is None:
            raise HTTPException(503, 'Вход временно недоступен')
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=10)
        if assignment.expires_at is not None:
            expires = min(expires, assignment.expires_at)
        sid, jti = uuid4(), uuid4()
        session.add(Session(id=sid, user_id=user.id, assignment_id=assignment.id,
                            auth_version=user.auth_version, client_type='browser', expires_at=expires))
        private_key = Fernet(settings.encryption_key.encode()).decrypt(key.private_encrypted)
        token = jwt.encode({'sub': str(user.id), 'sid': str(sid), 'jti': str(jti),
                            'iss': settings.issuer, 'aud': settings.audience,
                            'iat': now, 'exp': expires}, private_key, algorithm='RS256',
                           headers={'kid': str(key.kid), 'typ': 'at+jwt'})
    return {'access_token': token, 'token_type': 'bearer', 'expires_at': expires.isoformat()}


class RegisterRequest(BaseModel):
    login: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=256)


@router.post('/api/v1/customer/register', status_code=201)
async def register(body: RegisterRequest, request: Request,
                   session: AsyncSession = Depends(get_database_session),
                   settings: Settings = Depends(get_settings)):
    name = body.login.strip().lower()
    if len(name) < 3 or any(c.isspace() for c in name):
        raise HTTPException(422, 'Логин должен содержать не менее 3 символов без пробелов')
    ip = request.client.host if request.client else 'unknown'
    key = 'identity:register:source:' + hashlib.sha256(ip.encode()).hexdigest()
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        count = await redis.eval("local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n", 1, key, 3600)
        if count > 20:
            raise HTTPException(429, 'Слишком много попыток. Попробуйте позже')
    except RedisError:
        raise HTTPException(503, 'Регистрация временно недоступна')
    finally:
        await redis.aclose()
    password_hash = await asyncio.to_thread(hasher.hash, body.password)
    try:
        async with session.begin():
            role = (await session.execute(select(Role).where(Role.code == 'customer', Role.context == 'customer', Role.requires_mfa.is_(False)))).scalar_one_or_none()
            if role is None:
                raise HTTPException(503, 'Регистрация временно недоступна')
            user = User(id=uuid4(), login=name, password_hash=password_hash)
            session.add(user)
            await session.flush()
            session.add(UserAssignment(id=uuid4(), user_id=user.id, role_id=role.id, context='customer', scope_type='self'))
    except IntegrityError:
        raise HTTPException(409, 'Такой логин уже занят') from None
    return {'message': 'Аккаунт создан. Войдите в него.'}
