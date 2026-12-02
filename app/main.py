"""Aplicación FastAPI Balance."""
import os
import threading
import time
from contextlib import asynccontextmanager

import requests
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import BASE_DIR
from .db import init_db, migrate, SessionLocal, engine
from . import persistence
from .seed import seed_demo
from .routers import all_routers

# Estado del auto-ping (visible en /mantenimiento)
selfping = {"url": "", "last_ok": None, "last_error": "", "started": None}


def _after_restore():
    engine.dispose()
    init_db()
    migrate()


def _self_ping_loop():
    """Render (plan gratis) duerme el servicio tras ~15 min sin tráfico entrante.
    Este hilo hace una petición a la URL pública cada 10 min: entra por el proxy
    de Render y cuenta como tráfico. Complementa al workflow keep-alive de GitHub."""
    url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("SELF_PING_URL")
    if not url:
        return
    url = url.rstrip("/") + "/healthz"
    selfping["url"] = url
    selfping["started"] = time.strftime("%Y-%m-%d %H:%M:%S")
    time.sleep(60)
    while True:
        try:
            r = requests.get(url, timeout=30)
            selfping["last_ok"] = time.strftime("%Y-%m-%d %H:%M:%S") if r.ok else selfping["last_ok"]
            selfping["last_error"] = "" if r.ok else f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            selfping["last_error"] = str(e)[:200]
        time.sleep(600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    persistence.pull_db()
    init_db()
    migrate()
    persistence.start_pull_retry(_after_restore)
    db = SessionLocal()
    try:
        # La demo solo en local: en producción sería una cuenta con contraseña pública.
        if os.getenv("SEED_DEMO", "0") == "1" and not persistence.enabled():
            seed_demo(db)
            db.commit()
    finally:
        db.close()
    threading.Thread(target=_self_ping_loop, daemon=True, name="self-ping").start()
    yield
    persistence.flush()


app = FastAPI(title="Balance", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")

for r in all_routers:
    app.include_router(r)


@app.exception_handler(307)
async def redirect_login(request: Request, exc):  # noqa: ANN001
    return RedirectResponse("/login", status_code=303)


@app.get("/healthz")
def healthz():
    s = persistence.state
    return JSONResponse({"status": "ok", "db_loaded": s["pull_ok"],
                         "sync_pending": s["pending"]},
                        headers={"Cache-Control": "no-store"})
