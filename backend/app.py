"""FastAPI 应用装配。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from backend.api.datasets import router as datasets_router
from backend.api.evals import router as evals_router
from backend.api.jobs import internal as worker_router
from backend.api.jobs import router as jobs_router
from backend.api.preview import router as preview_router
from backend.api.profiles import router as profiles_router
from backend.db import init_db
from backend.errors import ApiError, api_error_handler
from backend.scheduler import reclaim_expired

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def create_app() -> FastAPI:
    app = FastAPI(title="TicketLab 微调实验台", version="0.1.0")
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(datasets_router, prefix="/api/v1")
    app.include_router(jobs_router, prefix="/api/v1")
    app.include_router(evals_router, prefix="/api/v1")
    app.include_router(profiles_router, prefix="/api/v1")
    app.include_router(preview_router, prefix="/api/v1")
    app.include_router(worker_router)
    init_db().close()
    if FRONTEND_DIR.exists():
        app.mount("/ui", StaticFiles(directory=FRONTEND_DIR, html=True), name="ui")

    @app.get("/health")
    def health() -> dict:
        from backend.profiles import PROFILE_IMPORT_ERRORS

        return {"status": "ok", "profile_import_errors": PROFILE_IMPORT_ERRORS}

    @app.on_event("startup")
    def _start_reaper() -> None:
        import os
        import threading
        import time

        if os.getenv("TICKETLAB_SCHEDULER", "1") == "0":
            return

        def loop() -> None:
            while True:
                time.sleep(30)
                from backend.db import connect

                conn = None
                try:
                    conn = connect()
                    reclaim_expired(conn)
                except Exception as exc:  # 单轮失败不得让回收线程退出
                    print(f"[scheduler] reclaim failed: {exc!r}")
                finally:
                    if conn is not None:
                        conn.close()

        threading.Thread(target=loop, daemon=True).start()

    return app


app = create_app()
