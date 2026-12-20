from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .api.routes import router
from .core.config import settings
from .core.errors import ApiError
from .db.database import dispose_database, engine
from .infrastructure.cache import close_menu_cache
from .infrastructure.storage import Storage


@lru_cache(maxsize=1)
def get_storage() -> Storage:
    return Storage()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.validate()
    try:
        yield
    finally:
        await close_menu_cache()
        await dispose_database()


app = FastAPI(title="restaurant-menu-service", lifespan=lifespan)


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
        content={"error_code": "invalid_body", "message": "Request body is invalid"},
    )


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "restaurant-menu-service"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        await get_storage().head_bucket()
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "service": "restaurant-menu-service"},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "ready", "service": "restaurant-menu-service"},
    )


app.include_router(router)
