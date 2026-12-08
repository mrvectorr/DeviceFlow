import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.core.log_buffer import ring_log_handler
from app.core.retention import cleanup_expired_records
from app.core.state_machine import state_machine
from app.database import get_db, init_db, is_setup_completed
from app.routers import callbacks, settings, setup, ui, webhooks
from app.security import get_or_create_bootstrap_token

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger().addHandler(ring_log_handler)
logger = logging.getLogger(__name__)


async def _reconciliation_loop() -> None:
    poll_seconds = max(15, get_settings().reconciliation_poll_seconds)
    last_retention_monotonic = asyncio.get_running_loop().time()
    while True:
        try:
            await state_machine.reconcile_open_jobs()
        except Exception as exc:
            logger.exception("Fehler im Reconciliation-Loop: %s", exc)

        now_mono = asyncio.get_running_loop().time()
        if now_mono - last_retention_monotonic >= 86400:
            try:
                await cleanup_expired_records()
            except Exception as exc:
                logger.exception("Fehler bei automatischer Datenbereinigung: %s", exc)
            last_retention_monotonic = now_mono

        await asyncio.sleep(poll_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if not await is_setup_completed():
        get_or_create_bootstrap_token()

    try:
        await cleanup_expired_records()
    except Exception as exc:
        logger.exception("Fehler bei initialer Datenbereinigung: %s", exc)

    reconcile_task = asyncio.create_task(_reconciliation_loop())
    try:
        yield
    finally:
        reconcile_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reconcile_task


app = FastAPI(
    title="DeviceFlow",
    version="1.2.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory="app/static"), name="static")


@app.middleware("http")
async def first_run_setup_redirect(request: Request, call_next):
    path = request.url.path
    exempt = (
        path.startswith("/setup")
        or path.startswith("/lang/")
        or path.startswith("/static/")
        or path == "/healthz"
        or path.startswith("/api/v1/")
    )
    if not exempt and not await is_setup_completed():
        return RedirectResponse(url="/setup", status_code=status.HTTP_302_FOUND)
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    async with get_db() as db:
        await db.execute("SELECT 1")
    return {"status": "ok"}


app.include_router(setup.router)
app.include_router(ui.router)
app.include_router(settings.router)
app.include_router(webhooks.router)
app.include_router(callbacks.router)
