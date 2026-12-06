"""A provider poll that fails is logged at ERROR, not warning or debug.

Only ERROR+ reaches the durable ``error_log`` table, which is the only thing
``GetAppErrors`` can read. The credit pollers logged HTTP failures at warning
and 401/403 at debug, so an agent asking why a balance was missing got
``{"errors": [], "count": 0}`` and gave up. A poller repeats every five
minutes, so the escalation is paired with time-based de-duplication.
"""

from __future__ import annotations

import logging

import pytest

from app.core import provider_usage as pu


@pytest.fixture(autouse=True)
def _clean_state():
    pu._poll_failure_state.clear()
    yield
    pu._poll_failure_state.clear()


def _levels(caplog):
    return [r.levelno for r in caplog.records if r.name == pu.__name__]


def test_first_failure_is_an_error(caplog):
    with caplog.at_level(logging.DEBUG, logger=pu.__name__):
        pu._log_poll_failure("openai:p1", "poll for %s failed: HTTP %s", "p1", 403)

    assert _levels(caplog) == [logging.ERROR]
    assert "poll for p1 failed: HTTP 403" in caplog.text


# ─── the call sites ──────────────────────────────────────────────────────────


class _Resp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code

    def json(self):
        return {}
