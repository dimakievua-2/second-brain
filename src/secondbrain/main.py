from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from secondbrain.api import health
from secondbrain.config import SettingsError, load_settings

logger = logging.getLogger(__name__)


class _HealthAccessFilter(logging.Filter):
    """Keep the container healthcheck (GET /health every few seconds) out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "GET /health " not in record.getMessage()


_HEALTH_FILTER = _HealthAccessFilter()


def _start_simplex(app: FastAPI) -> None:
    """Start the adapter thread when enabled and configured. Never blocks or fails the app."""
    try:
        settings = load_settings()
    except SettingsError as exc:
        logger.warning("simplex: not started, settings unavailable (%s)", exc)
        return
    if not settings.simplex_enabled:
        logger.info("simplex: disabled by setting")
        return
    from sqlalchemy.orm import sessionmaker

    from secondbrain.db.session import get_engine
    from secondbrain.modules.channels.simplex.runner import SimplexRunner
    from secondbrain.modules.channels.simplex.store import SqlStore
    from secondbrain.modules.channels.simplex.transport import WebSocketTransport

    url = settings.simplex_ws_url
    runner = SimplexRunner(
        lambda: WebSocketTransport(url),
        SqlStore(sessionmaker(get_engine(), expire_on_commit=False)),
    )
    app.state.simplex_runner = runner
    runner.start()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.simplex_runner = None
    _start_simplex(app)
    try:
        yield
    finally:
        runner = app.state.simplex_runner
        if runner is not None:
            runner.stop(timeout=5.0)


def create_app() -> FastAPI:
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
