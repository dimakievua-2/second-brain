import logging

import pytest


@pytest.fixture(autouse=True)
def _caplog_sees_secondbrain(caplog):
    """`configure_logging()` stops propagation to the root logger; keep caplog working.

    The handler is added only while the logger does not propagate. With propagation on, caplog's
    root handler already sees every record and a second attachment would duplicate them.
    """
    logger = logging.getLogger("secondbrain")
    attached = not logger.propagate
    if attached:
        logger.addHandler(caplog.handler)
    yield
    if attached:
        logger.removeHandler(caplog.handler)
