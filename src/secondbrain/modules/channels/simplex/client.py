"""Request/response client over a Transport. Events that arrive while waiting are buffered."""

from __future__ import annotations

import itertools
from collections import deque

from secondbrain.modules.channels.simplex import protocol
from secondbrain.modules.channels.simplex.protocol import Frame, ProtocolError
from secondbrain.modules.channels.simplex.transport import Transport

MAX_BUFFERED_EVENTS = 1000


class Client:
    def __init__(self, transport: Transport, *, request_timeout: float = 15.0) -> None:
        self._t = transport
        self._timeout = request_timeout
        self._ids = itertools.count(1)
        self._events: deque[Frame] = deque()
        self.user_id: int | None = None

    def _decode(self, raw: str) -> Frame | None:
        try:
            return protocol.decode_frame(raw)
        except ProtocolError:
            return None  # tolerant: skip what we cannot read

    def request(self, cmd: str) -> Frame:
        corr = str(next(self._ids))
        self._t.send(protocol.encode_command(corr, cmd))
        waited = 0.0
        while waited < self._timeout:
            raw = self._t.recv(1.0)
            if raw is None:
                waited += 1.0
                continue
            frame = self._decode(raw)
            if frame is None:
                continue
            if frame.corr_id == corr:
                return protocol.check_not_error(frame)
            if frame.corr_id is None and len(self._events) < MAX_BUFFERED_EVENTS:
                self._events.append(frame)
        raise ProtocolError("timeout")

    def next_event(self, timeout: float) -> Frame | None:
        if self._events:
            return self._events.popleft()
        raw = self._t.recv(timeout)
        if raw is None:
            return None
        frame = self._decode(raw)
        if frame is None or frame.corr_id is not None:
            return None
        return frame

    def load_user(self) -> int:
        self.user_id = protocol.parse_active_user(self.request(protocol.cmd_active_user()))
        return self.user_id
