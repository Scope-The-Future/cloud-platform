from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import router
from app.core.config import settings
from app.core.errors import ApiError
from app.core.point_events import handle_point_event
from app.db.database import dispose_database, engine
from app.infrastructure.gateway import close_gateway_client
from app.infrastructure.point_events import PointEventConsumer

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.validate()
    consumer: PointEventConsumer | None = None
    if settings.point_events_consumer and settings.rabbitmq_url:
        consumer = PointEventConsumer(settings.rabbitmq_url, handle_point_event)
        try:
            await consumer.start()
        except Exception:
            # Point events are a sync enhancement: keep serving HTTP even if
            # RabbitMQ is temporarily unavailable at startup.
            log.exception("point events consumer failed to start")
            consumer = None
    try:
        yield
    finally:
        try:
            if consumer is not None:
                await consumer.stop()
        finally:
            await close_gateway_client()
            await dispose_database()


app = FastAPI(title="booking-service", lifespan=lifespan)


@app.exception_handler(ApiError)
async def api_error_handler(_: object, exc: ApiError) -> JSONResponse:
    content: dict[str, object] = {
        "error_code": exc.error_code,
        "message": exc.message,
    }
    content.update(exc.details)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(
    _: object, exc: SQLAlchemyError
) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "error_code": "database_unavailable",
            "message": "Database operation could not be completed",
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _: object,
    exc: RequestValidationError,
) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error_code": "invalid_body",
            "message": "Request body is invalid",
        },
    )


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "booking-service"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "service": "booking-service"},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "ready", "service": "booking-service"},
    )


app.include_router(router)
