"""GET /health: app and database status. No exception text, host or URL leaves this module."""

from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Connection, text

from secondbrain.config import SettingsError
from secondbrain.db.session import get_connector

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/health")
def health(
    request: Request, connect: Callable[[], Connection] = Depends(get_connector)
) -> JSONResponse:
    # Component states come from in-memory state: no extra DB query, never fail the check.
    runner = getattr(request.app.state, "simplex_runner", None)
    simplex = "disabled" if runner is None else runner.status
    jobs_runner = getattr(request.app.state, "job_runner", None)
    jobs = "disabled" if jobs_runner is None else jobs_runner.status
    file_store = getattr(request.app.state, "file_store", "disabled")
    ocr = getattr(request.app.state, "ocr", "missing")
    parts = {"simplex": simplex, "jobs": jobs, "file_store": file_store, "ocr": ocr}
    try:
        with connect() as conn:
            conn.execute(text("SET LOCAL statement_timeout = 2000"))
            revision = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    except Exception as exc:
        # Class name only: messages can contain host, user or URL.
        # SettingsError messages hold variable names only, so they are safe to log.
        detail = f": {exc}" if isinstance(exc, SettingsError) else ""
        logger.warning("health: db unavailable (%s%s)", type(exc).__name__, detail)
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "db": "unavailable", **parts},
        )
    return JSONResponse(content={"status": "ok", "db": "ok", "schema": revision, **parts})
