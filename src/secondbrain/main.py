from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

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

    app.state.ocr = _check_ocr(settings)

    google = _google_enabled(settings)
    capture = None
    if settings.jobs_enabled:  # without the job runner a queued capture would never be read
        from secondbrain.modules.capture.intake import CaptureIntake
        from secondbrain.modules.capture.repo import SqlCaptureRepo

        capture = CaptureIntake(
            SqlCaptureRepo(factory, calendar_push=google), timezone=settings.app_timezone
        )

    simplex_runner = _build_simplex(settings, factory, files.status == "ok", capture)
    app.state.simplex_runner = simplex_runner
    _start_jobs(app, settings, factory, files, simplex_runner, google)
    if simplex_runner is not None:
        simplex_runner.start()


def _google_enabled(settings: Settings) -> bool:
    """Once at start: Google Calendar is on when the key file exists and a calendar id is set."""
    from secondbrain.modules.google.service_account import calendar_enabled

    enabled, reason = calendar_enabled(
        settings.google_service_account_file, settings.google_calendar_id, settings.jobs_enabled
    )
    logger.info("google calendar: %s", "enabled" if enabled else f"disabled ({reason})")
    return enabled


class _LazyCalendar:
    """Reads the key file on the first push, so a bad file fails the job (and tells the owner)
    instead of keeping the handler out of the registry. Failures are not cached.

    One instance serves the push handler (`insert`) and the capture handler (`list_events`). Thread
    model: the job runner has ONE worker thread (`job-runner`), so both handlers run one after the
    other and the shared client needs no lock. Do not call it from another thread."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = None
        self._http = None

    def _get_client(self):  # noqa: ANN202
        import httpx

        from secondbrain.modules.google.calendar import CalendarClient
        from secondbrain.modules.google.errors import AuthExpired, GoogleError
        from secondbrain.modules.google.service_account import ServiceAccountTokens, read_key_file

        if self._client is None:
            try:
                key = read_key_file(self._settings.google_service_account_file)
            except GoogleError as exc:  # unusable key file = access problem
                raise AuthExpired(exc.code) from None
            self._http = httpx.Client()
            self._client = CalendarClient(
                self._http,
                ServiceAccountTokens(self._http, key),
                self._settings.app_timezone,
            )
        return self._client

    def _reset(self) -> None:
        if self._http is not None:
            self._http.close()
        self._http = None
        self._client = None  # re-read the key file next time: a new key works at once

    def insert(self, calendar_id: str, event_id: str, body: dict):  # noqa: ANN201
        from secondbrain.modules.google.errors import AuthExpired

        client = self._get_client()
        try:
            return client.insert(calendar_id, event_id, body)
        except AuthExpired:
            self._reset()
            raise

    def list_events(self, calendar_id: str, start_utc, end_utc):  # noqa: ANN001, ANN201
        from secondbrain.modules.google.errors import AuthExpired

        client = self._get_client()
        try:
            return client.list_events(calendar_id, start_utc, end_utc)
        except AuthExpired:
            self._reset()
            raise


def _check_ocr(settings: Settings) -> str:
    """Once at start: Tesseract with deu/ukr/eng/osd and pdftoppm are usable, else 'missing'."""
    import tempfile

    from secondbrain.modules.documents.tools import check_ocr_tools

    try:
        with tempfile.TemporaryDirectory() as tmp:  # a scratch cwd; nothing is written there
            state = check_ocr_tools(settings.tool_mem_limit_mb, Path(tmp))
    except Exception as exc:  # noqa: BLE001 - class name only
        logger.warning("ocr: check failed (%s)", type(exc).__name__)
        return "missing"
    logger.info("ocr: %s", state)
    return state


def _build_simplex(settings: Settings, factory, files_ok: bool, capture=None):  # noqa: ANN001, ANN202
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
        capture=capture,
    )


def _start_jobs(
    app: FastAPI,
    settings: Settings,
    factory,  # noqa: ANN001
    files,  # noqa: ANN001
    simplex_runner,  # noqa: ANN001
    google: bool = False,
) -> None:
    if not settings.jobs_enabled:
        logger.info("jobs: disabled by setting")
        return
    from secondbrain.modules.ai.ollama import OllamaClient
    from secondbrain.modules.capture.handler import KIND as CAPTURE_KIND
    from secondbrain.modules.capture.handler import ExtractHandler as CaptureHandler
    from secondbrain.modules.capture.repo import SqlCaptureRepo
    from secondbrain.modules.documents.extract import KIND as EXTRACT_KIND
    from secondbrain.modules.documents.extract import ExtractHandler, sweep_work_dir
    from secondbrain.modules.documents.inbox import sweep_inbox
    from secondbrain.modules.documents.ingest import KIND, IngestHandler
    from secondbrain.modules.documents.pages import SqlPageRepo
    from secondbrain.modules.documents.repo import SqlDocumentRepo
    from secondbrain.modules.documents.tools import Tools
    from secondbrain.modules.events.handler import KIND as REMINDER_KIND
    from secondbrain.modules.events.handler import SendReminderHandler
    from secondbrain.modules.events.repo import SqlEventRepo, SqlPushRepo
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
    extract = ExtractHandler(
        SqlDocumentRepo(factory),
        SqlPageRepo(factory),
        files.store if files.status == "ok" else None,
        Tools(settings.tool_mem_limit_mb, settings.ocr_langs),
        reply,
        work_dir=settings.work_dir,
        text_min_chars=settings.text_min_chars,
        ocr_max_pages=settings.ocr_max_pages,
        slice_seconds=settings.extract_slice_seconds,
    )
    calendar = _LazyCalendar(settings) if google else None  # shared; see its docstring
    capture = CaptureHandler(
        SqlCaptureRepo(factory, calendar_push=google),
        OllamaClient(
            settings.ollama_url,
            timeout=settings.ollama_timeout_seconds,
            num_ctx=settings.ollama_num_ctx,
            keep_alive=settings.ollama_keep_alive,
        ),
        settings.ollama_model,
        reply,
        settings.app_timezone,
        doc_max_chars=settings.capture_doc_max_chars,
        num_ctx=settings.ollama_num_ctx,
        google_reader=calendar,  # type: ignore[arg-type]
        google_calendar_id=settings.google_calendar_id,
    )
    reminders = SendReminderHandler(SqlEventRepo(factory), reply, settings.app_timezone)
    registry = {
        KIND: handler.kind(),
        EXTRACT_KIND: extract.kind(),
        CAPTURE_KIND: capture.kind(),
        REMINDER_KIND: reminders.kind(),
    }
    if google:
        from secondbrain.modules.google.handler import KIND as PUSH_KIND
        from secondbrain.modules.google.handler import CalendarPushHandler

        push = CalendarPushHandler(
            SqlPushRepo(factory),
            calendar,  # type: ignore[arg-type]
            reply,
            settings.google_calendar_id,
            settings.app_timezone,
        )
        registry[PUSH_KIND] = push.kind()

    def housekeeping() -> None:
        sweep_inbox(settings.inbox_dir)
        sweep_work_dir(settings.work_dir)

    runner = JobRunner(SqlJobStore(factory), registry, on_start=housekeeping)
    app.state.job_runner = runner
    runner.start()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.simplex_runner = None
    app.state.job_runner = None
    app.state.file_runtime = None
    app.state.file_store = "disabled"
    app.state.ocr = "missing"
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
