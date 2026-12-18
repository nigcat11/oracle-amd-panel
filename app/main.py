"""FastAPI 入口：路由注册、建表、启动后台 worker 与通知线程。"""
import os
import time
import threading
import traceback
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import load_settings, Settings
from .db import Database
from .crypto import Crypto
from . import auth
from .oci_client import RateLimitExceeded
from .quota import QuotaError
from .notifier import Notifier
from .task_worker import TaskWorker

from .routes import pages, auth_api, profiles, tasks, notifications

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _notifier_loop(notifier: Notifier, stop_event: threading.Event, interval: int = 20):
    while not stop_event.wait(interval):
        try:
            notifier.process_pending()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def create_app(settings: Settings = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db: Database = app.state.db
        db.init_schema()
        if settings.admin_password:
            auth.create_admin_from_env(db, settings.admin_username, settings.admin_password)
        stop_event = threading.Event()
        worker = None
        notifier_thread = None
        if settings.start_worker:
            worker = TaskWorker(db, app.state.crypto, app.state.notifier, interval=5)
            worker.start()
        if settings.start_notifier:
            notifier_thread = threading.Thread(
                target=_notifier_loop, args=(app.state.notifier, stop_event),
                name="notifier", daemon=True,
            )
            notifier_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if worker is not None:
                worker.stop()

    app = FastAPI(title="Oracle AMD Free Panel", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = Database(settings.db_path)
    app.state.crypto = Crypto(settings.encryption_key)
    app.state.notifier = Notifier(app.state.db, app.state.crypto)

    static_dir = os.path.join(BASE_DIR, "app", "static")
    if os.path.isdir(static_dir):
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.exception_handler(QuotaError)
    async def _quota_handler(request: Request, exc: QuotaError):
        return JSONResponse(exc.to_payload(), status_code=exc.status)

    @app.exception_handler(RateLimitExceeded)
    async def _rate_handler(request: Request, exc: RateLimitExceeded):
        return JSONResponse(
            {"error": "rate_limited", "message": exc.message},
            status_code=429,
            headers={"Retry-After": str(exc.retry_after)},
        )

    app.include_router(auth_api.router)
    app.include_router(pages.router)
    app.include_router(profiles.router)
    app.include_router(tasks.router)
    app.include_router(notifications.router)
    return app


app = create_app()
