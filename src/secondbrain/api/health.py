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
    # Status comes from the adapter's in-memory state: no extra DB query, never fails the check.
    runner = getattr(request.app.state, "simplex_runner", None)
    simplex = "disabled" if runner is None else runner.status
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
            content={"status": "degraded", "db": "unavailable", "simplex": simplex},
        )
    return JSONResponse(
        content={"status": "ok", "db": "ok", "schema": revision, "simplex": simplex}
    )
