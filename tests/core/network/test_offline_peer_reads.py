"""A worker that is simply off is not a warning on the Projects page.

The Projects page asks every worker marked online for its project state. A
laptop that went to sleep inside the online window answers through its tunnel
with HTTP 530, and each read used to log a WARNING with a full traceback. Such
a read is logged as one INFO line. Any other failure stays a WARNING with its
traceback: a TLS refusal, and also a refused connection, which is what a
worker that can dial us but cannot be dialled looks like.
"""
import logging

import httpx
import pytest

from app.api import project_workers
from tests.core.network.test_control_routes import (  # noqa: F401 - the fixture
    DEAD,
    TUNNEL,
    _link,
    network,
    refuse,
    tunnel_without_worker,
)


def bad_certificate(owner, request):
    raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", request=request)


async def _read_state(network, caplog, dead_rule, tunnel_rule):  # noqa: F811
    a, b, owner, _ = network
    owner.rules[DEAD] = dead_rule
    owner.rules[TUNNEL] = tunnel_rule
    _link(b, a, [DEAD, TUNNEL])
    caplog.set_level(logging.INFO, logger=project_workers.logger.name)
    with b.active():
        views = await project_workers._collect([{"id": a.device_id, "online": True}], me=b.device_id)
    assert views[a.device_id]["status"] is None  # unknown, never missing
    return [r for r in caplog.records if "Cannot read project setup state" in r.getMessage()]


async def test_a_worker_its_tunnel_reports_down_is_one_info_line(network, caplog):  # noqa: F811
    records = await _read_state(network, caplog, tunnel_without_worker, tunnel_without_worker)

    assert [(r.levelno, r.exc_info) for r in records] == [(logging.INFO, None)]
    assert "Couldn't reach A" in records[0].getMessage()


@pytest.mark.parametrize("dead_rule", [
    bad_certificate,
    # Refused may be a worker that can dial us but cannot be dialled: not proof it is off.
    refuse,
])
async def test_any_other_failure_stays_a_warning_with_its_traceback(network, caplog, dead_rule):  # noqa: F811
    records = await _read_state(network, caplog, dead_rule, tunnel_without_worker)

    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is not None
