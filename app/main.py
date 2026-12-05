"""FastAPI entrypoint. D1a scope: health check + single-user login. No product screens."""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError, TimeoutError as PoolTimeoutError

from app import auth, db
from app.config import get_settings
from app.events import EventName, EventWriter
from app.events.writer import flush_pending, make_key, pending_count
from app import tasks
from app.share import router as share_router
from app.web import router as web_router
from app.telegram import router as tg_router
from app.telegram import runtime as tg_runtime

log = logging.getLogger("minime")


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    settings.require_prod_secrets()
    db.init_db()
    sweeper = None
    if tg_runtime.telegram_enabled(settings):
        deps = tg_router.get_bot_deps()
        try:  # register the webhook once per cold start if it is not already set (never blocks startup)
            await asyncio.to_thread(tg_runtime.ensure_webhook, settings, deps.client)
        except Exception:  # noqa: BLE001
            log.exception("could not register the Telegram webhook")
        sweeper = asyncio.create_task(
            tg_runtime.sweep_loop(tg_router.get_bot_deps, settings.telegram_sweep_minutes))
    yield
    if sweeper:
        sweeper.cancel()
    try:   # last chance to write events parked during a database blip (best effort)
        flush_pending()
    except Exception:  # noqa: BLE001
        log.exception("event retry at shutdown failed")


app = FastAPI(title="Mini Me", version=get_settings().app_version, lifespan=lifespan)
app.include_router(tg_router.router)
app.include_router(share_router.router)
app.include_router(tasks.router)
app.include_router(web_router.router)


def _db_unavailable(request: Request, exc: Exception) -> JSONResponse:
    # Neon waking from sleep, a brief network drop, or an exhausted pool: tell the caller to retry, do not crash.
    # Log the class and path only: never str(exc) (it can carry SQL) and never the request body.
    log.warning("database unavailable on %s %s: %s", request.method, request.url.path, type(exc).__name__)
    return JSONResponse({"detail": "The database is waking up. Try again in a few seconds."}, status_code=503,
                        headers={"Retry-After": "5"})


@app.exception_handler(OperationalError)
async def _operational_error(request: Request, exc: OperationalError):
    return _db_unavailable(request, exc)


@app.exception_handler(PoolTimeoutError)
async def _pool_timeout(request: Request, exc: PoolTimeoutError):
    return _db_unavailable(request, exc)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    # Anything else: a plain 500 with no internals. Class and path only in the log (message text must never reach logs).
    log.error("unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path)
    return JSONResponse({"detail": "Something went wrong."}, status_code=500)


def current_user(request: Request) -> str:
    user = auth.read_session_token(request.cookies.get(auth.COOKIE))
    if not user:
        raise HTTPException(status_code=401, detail="Not logged in")
    return user


@app.get("/healthz")
def healthz() -> dict:
    try:
        with db.get_engine().connect() as conn:
            conn.execute(text("select 1"))
    except (DBAPIError, PoolTimeoutError) as e:      # healthz says so plainly instead of a 500
        log.warning("healthz: database not reachable: %s", type(e).__name__)
        return JSONResponse({"ok": False, "detail": "database not reachable"}, status_code=503, headers={"Retry-After": "5"})
    out = {"ok": True, "version": get_settings().app_version}
    if pending_count():
        out["events_pending"] = pending_count()
    return out


@app.post("/login")
def login(response: Response, request: Request, password: str = Form(...), device_type: str = Form("desktop")):
    stored = get_settings().login_password_hash
    if not stored or not auth.verify_password(password, stored):
        raise HTTPException(status_code=401, detail="Wrong password")
    token = auth.make_session_token("braj")
    response.set_cookie(auth.COOKIE, token, httponly=True, secure=get_settings().app_env == "prod",
                        samesite="lax", max_age=get_settings().session_hours * 3600)
    session_id = token[-12:]
    dt = device_type if device_type in ("mobile", "desktop") else "desktop"
    EventWriter().log_safe(
        EventName.session_started, idempotency_key=make_key("session_started", session_id),
        session_id=session_id, device_type=dt, payload={"entry_screen": "login"},
    )
    return {"ok": True}


@app.get("/me")
def me(user: str = Depends(current_user)) -> dict:
    return {"user": user}
