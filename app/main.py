"""FastAPI application factory, CORS configuration, and lifespan crash recovery."""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router as api_router
from app.config import Settings, load_base_profile
from app.db.database import DEFAULT_MIGRATIONS_DIR, open_db, run_migrations
from app.db.repositories import JobRepository
from app.services.alert_ingest import AlertPoller
from app.services.application_pack import GeminiPackGenerator, PackHandler
from app.services.evaluator import GeminiEvaluator
from app.services.worker import EvalHandler, EvalWorker
from app.ui.routes import router as ui_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


def _allowed_origins(extension_id: str) -> list[str]:
    origins = ["http://127.0.0.1:8000", "http://localhost:8000"]
    cleaned_ext = extension_id.strip()
    if cleaned_ext:
        origins.append(f"chrome-extension://{cleaned_ext}")
    return origins


def create_app(
    settings: Settings | None = None,
    eval_handler: EvalHandler | None = None,
    pack_handler: PackHandler | None = None,
) -> FastAPI:
    """Build the FastAPI app with strict local CORS and durable SQLite lifespan."""

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        active_settings = settings or Settings()
        loaded_profile = load_base_profile(active_settings.profile_path)
        db = await open_db(active_settings.sqlite_path)
        await run_migrations(
            db,
            active_settings.sqlite_path,
            DEFAULT_MIGRATIONS_DIR,
            active_settings.backup_dir,
        )

        repo = JobRepository(db)
        active_eval_handler = eval_handler
        if active_eval_handler is None:
            evaluator = GeminiEvaluator(
                settings=active_settings,
                loaded_profile=loaded_profile,
                repo=repo,
            )
            active_eval_handler = evaluator.evaluate_job

        worker = EvalWorker(repo=repo, eval_handler=active_eval_handler)
        await worker.recover_and_enqueue_on_startup()
        worker.start()
        alert_poller = AlertPoller(repo, worker, active_settings)
        alert_poller.start()

        app_instance.state.settings = active_settings
        app_instance.state.loaded_profile = loaded_profile
        app_instance.state.db = db
        app_instance.state.repo = repo
        app_instance.state.worker = worker
        app_instance.state.alert_poller = alert_poller
        app_instance.state.pack_handler = pack_handler or GeminiPackGenerator(
            settings=active_settings, loaded_profile=loaded_profile
        )
        app_instance.state.ui_csrf_token = secrets.token_hex(32)

        try:
            yield
        finally:
            await alert_poller.stop()
            await worker.stop()
            await db.close()

    ext_id = settings.extension_id if settings is not None else os.getenv("EXTENSION_ID", "")
    application = FastAPI(title="Job Triage Assistant", version="0.1.0", lifespan=lifespan)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins(ext_id),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["X-API-Key", "X-CSRF-Token", "Content-Type"],
    )
    application.include_router(api_router)
    application.include_router(ui_router)
    return application


app = create_app()
