"""Transport interface for the CLI WebSocket API. The in-memory fake lives in tests/."""

from __future__ import annotations

import logging
from typing import Protocol

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

MAX_FRAME_BYTES = 4 * 1024 * 1024


class TransportClosed(Exception):
    """The connection is gone (or could not be opened)."""


class Transport(Protocol):
    def connect(self) -> None: ...

    def send(self, data: str) -> None: ...

    def recv(self, timeout: float) -> str | None:
        """Next text frame, or None if nothing arrived within timeout seconds."""
        ...

    def close(self) -> None: ...


class WebSocketTransport:
    def __init__(self, url: str) -> None:
        self._url = url
        self._ws: ClientConnection | None = None
        # Frames carry message text and invitation links; never let the library log them.
        logging.getLogger("websockets").setLevel(logging.WARNING)

    def connect(self) -> None:
        try:
            self._ws = connect(
                self._url,
                max_size=MAX_FRAME_BYTES,
                open_timeout=5,
                ping_interval=20,
                ping_timeout=20,
            )
        except Exception as exc:  # class name only (the message may hold the URL)
            raise TransportClosed(type(exc).__name__) from None

    def send(self, data: str) -> None:
        if self._ws is None:
            raise TransportClosed("not_connected")
        try:
            self._ws.send(data)
        except ConnectionClosed:
            raise TransportClosed("closed") from None

    def recv(self, timeout: float) -> str | None:
        if self._ws is None:
            raise TransportClosed("not_connected")
        try:
            data = self._ws.recv(timeout=timeout)
        except TimeoutError:
            return None
        except ConnectionClosed:
            raise TransportClosed("closed") from None
        return data if isinstance(data, str) else data.decode("utf-8", "replace")

    def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass
