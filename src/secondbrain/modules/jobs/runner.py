"""Background job worker: one thread, claims one due job at a time."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from secondbrain.modules.jobs.registry import JobContinue, JobError, PermanentJobError, Registry
from secondbrain.modules.jobs.store import JobRecord, JobStore

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 30.0
STALE_AFTER = timedelta(minutes=15)
POLL_SECONDS = 2.0
RECOVER_EVERY_SECONDS = 300.0


def utcnow() -> datetime:
    return datetime.now(UTC)


def backoff_seconds(attempts: int) -> float:
    """30 s, 60 s, 120 s, 240 s for attempts 1..4."""
    return BACKOFF_BASE_SECONDS * (2 ** max(0, attempts - 1))


class JobRunner:
    def __init__(
        self,
        store: JobStore,
        registry: Registry,
        *,
        now: Callable[[], datetime] = utcnow,
        on_start: Callable[[], None] | None = None,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._store = store
        self._registry = registry
        self._now = now
        self._on_start = on_start
        self._poll = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def status(self) -> str:
        alive = self._thread is not None and self._thread.is_alive()
        return "running" if alive and not self._stop.is_set() else "stopped"

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="job-runner", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def startup(self) -> None:
        """Stale `running` jobs go back to `pending`; housekeeping hook (inbox sweep) runs."""
        try:
            recovered = self._store.recover_stale(self._now(), STALE_AFTER)
            if recovered:
                logger.warning("jobs: %d stale running job(s) re-queued", recovered)
            if self._on_start is not None:
                self._on_start()
        except Exception as exc:  # noqa: BLE001 - start-up housekeeping must not stop the worker
            logger.warning("jobs: start-up housekeeping failed (%s)", type(exc).__name__)

    def run(self) -> None:
        self.startup()
        last_recover = time.monotonic()
        while not self._stop.is_set():
            if time.monotonic() - last_recover >= RECOVER_EVERY_SECONDS:
                last_recover = time.monotonic()
                try:  # a job left `running` by a DB blip must not wait for the next restart
                    self._store.recover_stale(self._now(), STALE_AFTER)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("jobs: stale recovery failed (%s)", type(exc).__name__)
            try:
                worked = self.run_once()
            except Exception as exc:  # noqa: BLE001 - e.g. a DB blip: wait and try again
                logger.warning("jobs: worker error (%s)", type(exc).__name__)
                worked = False
            if not worked:
                self._stop.wait(self._poll)

    def run_once(self) -> bool:
        """Claim and run one due job. Returns False when there was none."""
        job = self._store.claim(self._now())
        if job is None:
            return False
        self._execute(job)
        return True

    def _execute(self, job: JobRecord) -> None:
        kind = self._registry.get(job.kind)
        if kind is None:
            logger.error("job %s: unknown kind", job.id)
            self._store.fail(job.id, "UnknownKind: not registered", self._now())
            return
        try:
            kind.handler(job.payload)
        except JobContinue as cont:
            now = self._now()
            self._store.defer(job.id, now, now + cont.after)
            # A delayed continue is a poll (every few seconds): keep it out of the INFO log.
            level = logging.INFO if cont.after <= timedelta(0) else logging.DEBUG
            logger.log(level, "job %s kind=%s continued", job.id, job.kind)
            return
        except Exception as exc:  # noqa: BLE001 - class name and fixed reason only
            reason = exc.reason if isinstance(exc, JobError) else "handler failed"
            error = f"{type(exc).__name__}: {reason}"
            final = isinstance(exc, PermanentJobError) or job.attempts >= MAX_ATTEMPTS
            logger.warning(
                "job %s kind=%s attempt=%d failed (%s)%s",
                job.id,
                job.kind,
                job.attempts,
                type(exc).__name__,
                "" if not final else ", giving up",
            )
            now = self._now()
            if final:
                self._store.fail(job.id, error, now)
                self._final_failure(job, kind.on_final_failure)
            else:
                run_after = now + timedelta(seconds=backoff_seconds(job.attempts))
                self._store.retry(job.id, run_after, error, now)
            return
        self._store.complete(job.id, self._now())
        logger.info("job %s kind=%s done", job.id, job.kind)

    @staticmethod
    def _final_failure(job: JobRecord, hook: Callable[[JobRecord], None] | None) -> None:
        if hook is None:
            return
        try:
            hook(job)
        except Exception as exc:  # noqa: BLE001
            logger.warning("job %s: failure hook failed (%s)", job.id, type(exc).__name__)
