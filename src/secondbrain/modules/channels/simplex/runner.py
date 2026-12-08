"""Background thread: connect, serve events, reconnect with capped exponential backoff."""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable

from sqlalchemy.exc import SQLAlchemyError

from secondbrain.modules.channels.simplex.client import Client
from secondbrain.modules.channels.simplex.service import SimplexService
from secondbrain.modules.channels.simplex.store import Store
from secondbrain.modules.channels.simplex.transport import Transport

logger = logging.getLogger(__name__)

BACKOFF_BASE = 1.0
BACKOFF_CAP = 60.0
POLL_SECONDS = 1.0
TICK_SECONDS = 2.0


def next_delay(attempt: int, jitter: float = 0.0) -> float:
    """1 s, 2 s, 4 s … capped at 60 s. jitter in [0, 1) only shortens the delay (cap holds)."""
    base = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** max(0, attempt)))
    return base * (1.0 - 0.2 * min(max(jitter, 0.0), 1.0))


class SimplexRunner:
    def __init__(
        self,
        make_transport: Callable[[], Transport],
        store: Store,
        *,
        wait: Callable[[float], bool] | None = None,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self._make_transport = make_transport
        self._store = store
        self._stop = threading.Event()
        self._wait = wait or self._stop.wait  # returns True when stop was requested
        self._rand = rand
        self._thread: threading.Thread | None = None
        self._connected = False
        self._paired = False
        self._ready = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def paired(self) -> bool:
        return self._paired

    @property
    def status(self) -> str:
        if not self._connected:
            return "disconnected"
        return "connected" if self._paired else "not_paired"

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="simplex-adapter", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            self._ready = False
            try:
                self._session()
            except Exception as exc:  # noqa: BLE001 - class name only (messages may hold content)
                logger.warning("simplex: connection lost (%s)", type(exc).__name__)
            if self._ready:
                attempt = 0  # it worked for a while: start the backoff over
            self._connected = False
            if self._stop.is_set():
                break
            delay = next_delay(attempt, self._rand())
            attempt += 1
            if self._wait(delay):
                break

    def _session(self) -> None:
        transport = self._make_transport()
        transport.connect()
        try:
            client = Client(transport)
            service = SimplexService(client, self._store)
            service.start()
            self._connected = True
            self._ready = True
            self._paired = service.paired
            logger.info("simplex: connected")
            last_tick = float("-inf")
            while not self._stop.is_set():
                frame = client.next_event(POLL_SECONDS)
                if frame is not None:
                    service.handle(frame)
                if time.monotonic() - last_tick >= TICK_SECONDS:
                    last_tick = time.monotonic()
                    try:
                        service.tick()
                    except SQLAlchemyError as exc:  # a DB blip must not drop the connection
                        logger.warning("simplex: tick failed (%s)", type(exc).__name__)
                self._paired = service.paired
        finally:
            self._connected = False
            transport.close()
