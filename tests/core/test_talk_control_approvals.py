"""Talk & control may use a live call, never a normal permission receipt."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.core
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.provider import delegated_saved_rules
from app.core.provider.harness_adapter import HarnessAdapter
from app.mcp.computer_use import abort, access
from tests.core.test_computer_use_request_access_callback import SID, TOOL, _callback

REQUEST = {"apps": ["Notepad"], "reason": "Write a note"}


@pytest.fixture
def call(monkeypatch):
    access.revoke(SID)
    monkeypatch.setattr(abort, "_HALTED", {})
    state = SimpleNamespace(lease=SimpleNamespace(paused=False), denied=False)
    state.current = lambda sid: state.lease if sid == SID else None
    monkeypatch.setattr(app.core, "talk_control", state, raising=False)
    monkeypatch.setattr("app.api.computer_use.get_computer_use_enabled", lambda: True)
    monkeypatch.setattr("app.api.computer_use.is_dedicated_desktop", lambda: False)
    monkeypatch.setattr(delegated_saved_rules, "saved_rule_decision",
                        lambda *args: "deny" if state.denied else None)
    state.prompt = AsyncMock(return_value=PermissionResultAllow())
    monkeypatch.setattr("app.core.provider_agent_approvals.route_permission", state.prompt)
    yield state
    access.revoke(SID)


def adapter():
    result = HarnessAdapter()
    result._options = SimpleNamespace(extra={"app_session_id": SID})
    return result


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "bypassPermissions"])
async def test_call_allow_never_authorizes_ordinary_request(call, tmp_path, mode):
    callback = await _callback(tmp_path, mode)
    harness = adapter()
    ctx = SimpleNamespace(tool_use_id="t", delegated=False)
    assert isinstance(await callback(TOOL, REQUEST, ctx), PermissionResultAllow)
    await harness._on_tool_allowed({"name": TOOL})
    call.lease.paused = True  # includes a late permission hook from a closing turn
    await harness._on_tool_allowed({"name": TOOL})
    assert isinstance(await callback(TOOL, REQUEST, ctx), PermissionResultDeny)
    assert not access.consume_request_approval(SID)
    assert not access.consume_first_use_confirmation(SID)
    call.prompt.assert_not_awaited()

    call.lease = None
    assert isinstance(await callback(TOOL, REQUEST, ctx), PermissionResultAllow)
    call.prompt.assert_awaited_once()
    await harness._on_tool_allowed({"name": TOOL})
    assert access.consume_request_approval(SID)
    assert access.consume_first_use_confirmation(SID)


async def test_direct_batch_uses_permission_callback_before_dispatch(call, tmp_path, monkeypatch):
    call.lease.call = SimpleNamespace(direct=True)
    callback = await _callback(tmp_path, "default")
    denial = AsyncMock(return_value="Stopped")
    monkeypatch.setattr("app.mcp.computer_use_sdk.talk_denial", denial)
    args = {"app": "Paint", "actions": []}
    name = "mcp__computer-use__computer_batch"
    assert isinstance(await callback(name, args, None), PermissionResultDeny)
    assert denial.await_args.args[-2:] == ("computer_batch", args)
    denial.return_value = None
    assert isinstance(await callback(name, args, None), PermissionResultAllow)
    call.prompt.assert_not_awaited()


async def test_permissions_fail_closed(call, tmp_path):
    callback = await _callback(tmp_path, "default")
    for args in ({"apps": []}, {"systemKeyCombos": True}, {"clipboardRead": True},
                 {"clipboardWrite": True}):
        assert isinstance(await callback(TOOL, REQUEST | args, None), PermissionResultDeny)
    call.denied = True
    assert isinstance(await callback(TOOL, REQUEST, None), PermissionResultDeny)
    call.prompt.assert_not_awaited()


async def test_late_ordinary_card_does_not_seed_a_grant(call, tmp_path):
    callback = await _callback(tmp_path, "default")
    call.lease = None

    async def late_answer(*args):
        call.lease = SimpleNamespace(paused=False)
        return PermissionResultAllow()

    call.prompt.side_effect = late_answer
    assert isinstance(await callback(TOOL, REQUEST, None), PermissionResultDeny)
    assert not access.consume_first_use_confirmation(SID)


def test_control_instructions_only_on_active_turn(call, monkeypatch):
    harness = adapter()
    for name in ("_env_note", "_restart_note", "_working_record_note", "_agent_state_note",
                 "_away_note", "_memory_jit_note", "_memory_turn_note", "_native_scratch_note"):
        monkeypatch.setattr(harness, name, lambda *args: None)
    assert "request_access" in harness._turn_context_note()
    call.lease.paused = True
    assert harness._turn_context_note() is None
    call.lease = None
    assert harness._turn_context_note() is None
