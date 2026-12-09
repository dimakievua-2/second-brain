import logging

import pytest


@pytest.fixture(autouse=True)
def _caplog_sees_secondbrain(caplog):
    """`configure_logging()` stops propagation to the root logger; keep caplog working."""
    logger = logging.getLogger("secondbrain")
    logger.addHandler(caplog.handler)
    yield
    logger.removeHandler(caplog.handler)
