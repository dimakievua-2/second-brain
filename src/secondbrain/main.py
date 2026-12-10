from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from secondbrain.api import health
from secondbrain.config import Settings, SettingsError, load_settings
from secondbrain.logging_config import configure_logging

logger = logging.getLogger(__name__)


class _HealthAccessFilter(logging.Filter):
    """Keep the container healthcheck (GET /health every few seconds) out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "GET /health " not in record.getMessage()


_HEALTH_FILTER = _HealthAccessFilter()


def _start_background(app: FastAPI) -> None:
    """Keyring check -> job runner -> SimpleX adapter. Never blocks or fails the app."""
    try:
        settings = load_settings()
    except SettingsError as exc:
        logger.warning("background work not started, settings unavailable (%s)", exc)
        return
    from sqlalchemy.orm import sessionmaker

    from secondbrain.db.session import get_engine
    from secondbrain.modules.documents.runtime import open_file_store

    factory = sessionmaker(get_engine(), expire_on_commit=False)
    files = open_file_store(settings)
    app.state.file_runtime = files
    app.state.file_store = files.status

    simplex_runner = _build_simplex(settings, factory, files.status == "ok")
    app.state.simplex_runner = simplex_runner
    _start_jobs(app, settings, factory, files, simplex_runner)
    if simplex_runner is not None:
        simplex_runner.start()


def _build_simplex(settings: Settings, factory, files_ok: bool):  # noqa: ANN001, ANN202
    if not settings.simplex_enabled:
        logger.info("simplex: disabled by setting")
        return None
    from secondbrain.modules.channels.simplex.runner import SimplexRunner
    from secondbrain.modules.channels.simplex.store import SqlStore
    from secondbrain.modules.channels.simplex.transport import WebSocketTransport

    url = settings.simplex_ws_url
    return SimplexRunner(
        lambda: WebSocketTransport(url),
        SqlStore(factory),
        inbox_dir=settings.inbox_dir if files_ok else None,
        files_dir=settings.simplex_files_dir,
        approve_relays=settings.simplex_approve_relays,
    )


def _start_jobs(app: FastAPI, settings: Settings, factory, files, simplex_runner) -> None:  # noqa: ANN001
    if not settings.jobs_enabled:
        logger.info("jobs: disabled by setting")
        return
    from secondbrain.modules.documents.inbox import sweep_inbox
    from secondbrain.modules.documents.ingest import KIND, IngestHandler
    from secondbrain.modules.documents.repo import SqlDocumentRepo
    from secondbrain.modules.jobs.runner import JobRunner
    from secondbrain.modules.jobs.store import SqlJobStore

    def reply(message_id, text):  # noqa: ANN001, ANN202
        if simplex_runner is not None:
            simplex_runner.reply(message_id, text)

    # Without a usable file store the handler stays registered and fails retryably, so queued
    # jobs end `failed` with the user told, instead of failing as an unknown kind.
    handler = IngestHandler(
        SqlDocumentRepo(factory),
        files.store if files.status == "ok" else None,
        settings.inbox_dir,
        reply,
        settings.app_timezone,
    )
    registry = {KIND: handler.kind()}
    runner = JobRunner(
        SqlJobStore(factory),
        registry,
        on_start=lambda: sweep_inbox(settings.inbox_dir),
    )
    app.state.job_runner = runner
    runner.start()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.simplex_runner = None
    app.state.job_runner = None
    app.state.file_runtime = None
    app.state.file_store = "disabled"
    _start_background(app)
    try:
        yield
    finally:
        runner = app.state.simplex_runner
        if runner is not None:
            runner.stop(timeout=5.0)
        jobs = app.state.job_runner
        if jobs is not None:
            jobs.stop(timeout=5.0)
        files = app.state.file_runtime
        if files is not None:
            files.close()


def create_app() -> FastAPI:
    configure_logging()
    logging.getLogger("uvicorn.access").addFilter(_HEALTH_FILTER)
    app = FastAPI(
        title="Second Brain",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.include_router(health.router)
    return app


app = create_app()
