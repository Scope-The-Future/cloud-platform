"""Fleet Sync (MVP): подготовка и активация точек. Контракт — fleet_sync_api.md."""
import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.api.routes import router
from app.core.errors import install_handlers
from app.infrastructure import wg_client
from app.infrastructure.config import RECONCILE_SEC
from app.db.database import engine, session_factory
from app.db.models import Base

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("fleet-sync")


async def reconcile_loop() -> None:
    """wg set не переживает перезагрузку wg-хоста: на старте и затем периодически
    добавляем в wg0 недостающих peers у точек в статусах provisioned/active (идемпотентно)."""
    while True:
        try:
            async with session_factory() as session:
                rows = await session.execute(text(
                    "SELECT wg_public_key, host(vpn_ip) AS ip FROM points "
                    "WHERE status IN ('provisioned','active') "
                    "AND wg_public_key IS NOT NULL AND vpn_ip IS NOT NULL"
                ))
            ok = await wg_client.reconcile_peers([(row.wg_public_key, row.ip) for row in rows])
        except Exception:
            log.exception("reconcile failed")
            ok = False
        await asyncio.sleep(RECONCILE_SEC if ok else 30)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    task = asyncio.create_task(reconcile_loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await engine.dispose()


app = FastAPI(title="fleet-sync", lifespan=lifespan)
install_handlers(app)
app.include_router(router)


@app.get("/healthz")
async def healthz() -> dict[str, bool]:
    async with session_factory() as session:
        await session.execute(text("SELECT 1"))
    return {"ok": True}
