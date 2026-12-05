"""A delegated permission request always gets its answer in seconds (#105).

A host that answers at once (Bypass allows without asking anyone) could reply
while the request event was still being persisted, before the loop was
waiting for the reply. That answer was dropped and the call sat parked until
``PERMISSION_TIMEOUT`` (900 s) denied it.
"""

import asyncio

from fluid.events.model import PermissionRequest, ToolResult
from fluid.events.ops import UserTurn
from fluid.store.base import MemoryStore

from tests.unit.test_delegated import _make_loop, _mapper, _spy_on_frames


async def test_a_request_nobody_can_see_is_denied_quickly_with_the_reason(monkeypatch) -> None:
    from fluid.engine import delegated

    monkeypatch.setattr(delegated, "UNWATCHED_PERMISSION_TIMEOUT", 0.2)
    assert delegated.PERMISSION_TIMEOUT == 900.0
    loop = _make_loop("b")
    frames = _spy_on_frames(loop)
    try:
        await loop.submit(UserTurn(content="weather in Paris?"))
        await asyncio.wait_for(loop.wait_turn(), 10)
        denial = next(
            f["response"]["response"] for f in frames
            if f.get("type") == "control_response" and f["response"]["request_id"] == "cli_req_1"
        )
        assert denial["behavior"] == "deny"
        assert "no one is attached to this session" in denial["message"]
        events = loop.bus.log(loop.session_id)
        assert next(e for e in events if isinstance(e, ToolResult)).is_error
    finally:
        await loop.aclose()


def test_the_clis_reason_for_asking_rides_the_request() -> None:
    reason = "This command removes a path computed at run time"
    mapped = _mapper().feed({
        "type": "control_request", "request_id": "cli_5",
        "request": {
            "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_5",
            "input": {"command": "rm -rf $S/$r"}, "decision_reason": reason,
            "decision_reason_type": "safetyCheck", "classifier_approvable": False,
        },
    })
    assert mapped.permission.reason == reason
    (event,) = mapped.events
    assert isinstance(event, PermissionRequest) and event.reason == reason
    assert event.reason_type == "safetyCheck"
    assert event.classifier_approvable is False


def test_the_reason_is_stripped_of_terminal_escapes() -> None:
    mapped = _mapper().feed({
        "type": "control_request", "request_id": "cli_6",
        "request": {
            "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_6",
            "input": {}, "decision_reason": "\x1b[31mdangerous rm\x1b[0m",
        },
    })
    assert mapped.permission.reason == "dangerous rm"
    assert mapped.permission.classifier_approvable is None


async def test_a_request_whose_save_fails_leaves_no_pending_wait() -> None:
    """Armed before publishing: when saving the request raises, the turn
    ends with the error and the armed wait is dropped, not leaked."""

    class FailingStore(MemoryStore):
        async def append_event(self, session_id, event):
            if isinstance(event, PermissionRequest):
                raise OSError("disk full")
            return await super().append_event(session_id, event)

    store = FailingStore()
    sid = (await store.create_session()).session_id
    loop = _make_loop("b", store=store, session_id=sid)
    try:
        await loop.submit(UserTurn(content="weather in Paris?"))
        await asyncio.wait_for(loop.wait_turn(), 10)
        assert not loop._pending_permissions
    finally:
        await loop.aclose()
