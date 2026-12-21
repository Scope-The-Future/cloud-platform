import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.routes import router
from app.api.customer_login import router as customer_login_router
from app.config import Settings
from app.core.errors import AdminSessionRequired, ConflictError, IdentityError, InvalidAccessToken, StorageError
from app.core.keys import KeyService
from app.core.synchronization import SynchronizationService
from app.db.database import build_engine, build_session_factory
from app.infrastructure.messaging import RabbitEventPublisher, RedisJwksCache
from app.infrastructure.unit_of_work import UnitOfWork

log = logging.getLogger(__name__)


async def worker(session_factory: async_sessionmaker[AsyncSession], settings: Settings,
                 cache: RedisJwksCache, publisher: RabbitEventPublisher) -> None:
    while True:
        try:
            # Each worker iteration owns its session; HTTP requests never share it.
            async with session_factory() as session:
                await SynchronizationService(UnitOfWork(session), settings.issuer, cache, publisher).synchronize()
        except Exception as error:
            # Exception messages from drivers/clients may contain SQL or credentials.
            log.error('Key synchronization failed (%s); retrying in 10 seconds', type(error).__name__)
        await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings.from_environment()
    engine = build_engine(settings.database_url)
    task = None
    cache = None
    try:
        session_factory = build_session_factory(engine)
        app.state.settings = settings
        app.state.session_factory = session_factory
        async with session_factory() as session:
            await KeyService(UnitOfWork(session), settings).initialize()
        cache = RedisJwksCache(settings.redis_url)
        publisher = RabbitEventPublisher(settings.rabbitmq_url)
        task = asyncio.create_task(worker(session_factory, settings, cache, publisher))
        yield
    finally:
        try:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        finally:
            try:
                if cache is not None:
                    await cache.close()
            finally:
                await engine.dispose()


async def identity_error_handler(request: Request, error: IdentityError) -> JSONResponse:
    status = {
        InvalidAccessToken: 401, AdminSessionRequired: 403,
        ConflictError: 409, StorageError: 503,
    }.get(type(error), 500)
    return JSONResponse(status_code=status, content={'detail': str(error)})


def create_app() -> FastAPI:
    application = FastAPI(title='identity-service', lifespan=lifespan)
    application.add_exception_handler(IdentityError, identity_error_handler)
    application.include_router(router)
    application.include_router(customer_login_router)
    return application


app = create_app()
