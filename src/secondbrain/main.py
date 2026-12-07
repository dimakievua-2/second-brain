from __future__ import annotations

from fastapi import FastAPI

from secondbrain.api import health


def create_app() -> FastAPI:
    app = FastAPI(title="Second Brain", docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(health.router)
    return app


app = create_app()
