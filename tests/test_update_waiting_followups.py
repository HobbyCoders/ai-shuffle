"""Regressions for update waiting-state follow-ups."""

import pytest

from app.core import update_workers as fleet
from tests.test_update_workers import setup, updates, B


def test_retained_idle_download_has_actionable_role_without_installing(setup):
    row = {"phase": "idle", "supported": True, "allow_updates": True, "staged_version": B,
           "version": "a" * 12, "running_version": "a" * 12, "wait_reason": "updater_idle"}
    assert fleet.classify(row, True) == {"role": "available", "label": "Check for updates before restarting"}
    assert fleet.classify({**row, "request_pending": True}, True) == {
        "role": "preparing", "label": "Request queued; waiting for the updater"}
    updates.desktop_exchange({"phase": "idle", "staged_version": B})
    assert fleet.local_action("install", "not-ready")["accepted"] is False
    assert updates._desktop_request is None


@pytest.mark.parametrize("mode", [None, "stop", "when_idle"])
async def test_mixed_staged_and_retained_idle_fleet_checks_before_restart(setup, monkeypatch, mode):
    from unittest.mock import AsyncMock
    values, _ = setup
    values[updates.ALL_KEY] = "true"
    rows = [
        {"device_id": "self", "device_name": "Local", "is_self": True,
         "phase": "ready", "supported": True, "allow_updates": True, "staged_version": B},
        {"device_id": "peer", "device_name": "Peer", "is_self": False,
         "phase": "idle", "supported": True, "allow_updates": True,
         "staged_version": B, "wait_reason": "updater_idle"},
    ]
    for row in rows:
        row.update(fleet.classify(row, True))
    plan = fleet.plan(rows)
    assert plan["action"] == "check"
    assert plan["ready"] is False
    assert plan["available"] is False
    assert "Check for updates" in plan["held"] and "Peer" in plan["held"]
    monkeypatch.setattr(fleet, "snapshot", AsyncMock(return_value={"workers": rows, "plan": plan}))
    act = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(fleet, "_act", act)
    if mode:
        with pytest.raises(fleet.UpdateNotSent, match="Check for updates.*Peer"):
            await fleet._send("install", mode)
        act.assert_not_awaited()
    else:
        result = await fleet._send("install")
        assert result["sent"] == "check"
        assert "Peer" in result["held"]
        assert act.await_count == 1
        assert act.await_args.args[:2] == (rows[1], "check")
    assert updates._desktop_request is None
    assert fleet.progress.load() is None
