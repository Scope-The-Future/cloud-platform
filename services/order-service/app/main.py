from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .api.routes import router
from .core.errors import ApiError
from .db.database import dispose_database, engine
from .infrastructure.outbox_publisher import start_publisher, stop_publisher
from .infrastructure.point_events_consumer import start_consumer, stop_consumer


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await start_consumer()
    await start_publisher()
    try:
        yield
    finally:
        await stop_publisher()
        await stop_consumer()
        await dispose_database()


app = FastAPI(title="order-service", lifespan=lifespan)


@app.exception_handler(ApiError)
async def api_error_handler(_: object, exc: ApiError) -> JSONResponse:
    content: dict[str, object] = {
        "error_code": exc.error_code,
        "message": exc.message,
    }
    content.update(exc.details)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_: object, exc: SQLAlchemyError) -> JSONResponse:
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
    return {"status": "ok", "service": "order-service"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "service": "order-service"},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "ready", "service": "order-service"},
    )


app.include_router(router)
