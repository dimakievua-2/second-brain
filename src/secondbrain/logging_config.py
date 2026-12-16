"""Logging setup: `secondbrain.*` at INFO to stderr, one line per record.

Call sites log ids, type names and counts only; this module adds no content of its own.
"""

from __future__ import annotations

import logging
import sys

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_HANDLER_FLAG = "_secondbrain_handler"


def configure_logging(level: int = logging.INFO, stream=None) -> None:  # noqa: ANN001
    """Idempotent: one handler on the `secondbrain` logger, no propagation to the root logger."""
    # httpx logs full request URLs at INFO (Calendar URLs hold the calendar id): keep them quiet.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logger = logging.getLogger("secondbrain")
    logger.setLevel(level)
    logger.propagate = False
    for handler in logger.handlers:
        if getattr(handler, _HANDLER_FLAG, False):
            return
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(logging.Formatter(FORMAT))
    setattr(handler, _HANDLER_FLAG, True)
    logger.addHandler(handler)
