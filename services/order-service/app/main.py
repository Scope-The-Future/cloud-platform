from __future__ import annotations

import os
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .api.routes import router
from .core.errors import ApiError
from .db.database import dispose_database, engine
from .db.models import Base


DEV_MODE = os.getenv("DEV_MODE", "1") == "1"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if DEV_MODE:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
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


@app.get("/data")
def get_data() -> dict[str, object]:
    from datetime import datetime

    return {"service": "order-service", "datetime": datetime.now()}


@app.get("/call-b")
async def call_service_b() -> dict[str, object]:
    import httpx

    restaurant_menu_url = os.getenv(
        "RESTAURANT_MENU_SERVICE_URL", "http://localhost:8002"
    ).rstrip("/")
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                f"{restaurant_menu_url}/number",
                timeout=5,
            )
            response.raise_for_status()
            return {
                "sender": "Сервис order",
                "received_from_restaraunt": response.json(),
            }
        except Exception as exc:
            return {
                "error": f"Не удалось связаться с restaraunt service: {exc}"
            }


app.include_router(router)
