"""P3-A3 — a ProviderAgent worker's approvals surface on the PARENT session.

The chunk's contract (plan §2 C.3, user decision 2026-07-25):

* a worker's tool-approval prompt is raised as a ``pending_interactions`` row on
  the PARENT's session id, never the worker's;
* the row (and the WS frame) carry the asking worker's label AND session id so
  the parent's existing permission UI can tag it — no new interaction ``kind``,
  no new frontend component;
* approve, deny, TTL expiry and a vanished parent ALL resolve the worker's tool
  call — it may never hang;
* several workers prompting ONE parent must resolve independently. This is the
  sharp edge: the answer path scans ``(session_id, kind, payload.request_id)``
  and ``notify_changed(session_id)`` wakes every waiter on that session, so the
  request ids have to be unambiguous;
* an ordinary, non-worker session's permission flow is UNCHANGED.

Harness mirrors ``tests/core/test_interaction_placement.py``: real pg-shim DB
(``mock_db``), durable placement always on (#603), gateway LISTEN thread and
mobile push patched off.
"""

import asyncio

import pytest
from unittest.mock import AsyncMock

from app.core.agent_types import PermissionResultAllow, PermissionResultDeny

from app.core import provider_agent_approvals as approvals
from app.core.permission_handler import PermissionHandler
import app.core.permission_handler as ph
from app.db import interactions
from tests.core.interaction_harness import (  # noqa: F401  (autouse fixtures)
    no_connector_delivery,
    no_gateway_listener,
    no_push,
    reset_backfill_memo_on_setup,
    reset_interaction_wait_state,
)


PARENT = "parent-session"
WORKER_A = "worker-aaaa-1111"
WORKER_B = "worker-bbbb-2222"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_routes():
    approvals.reset_routes()
    yield
    approvals.reset_routes()


@pytest.fixture
def unpooled_parent(monkeypatch):
    """No pooled parent ⇒ the delivery legs are inert (durable row still works)."""
    monkeypatch.setattr(approvals, "_parent_refs", lambda sid: {})


@pytest.fixture
def serial_interaction_reads(monkeypatch):
    """Serialize the waiters' interaction reads — a HARNESS fix, not a product one.

    ``await_interaction`` re-reads its row via ``asyncio.to_thread``. The pg-shim
    shares ONE sqlite connection across threads and ``get_db`` commits on exit,
    which resets another thread's in-flight SELECT — so two concurrent waiters
    make one of them read ``None`` and give up. That shape does not exist in
    production: real Postgres hands every caller its own pooled connection.

    Serializing the read removes the shim artifact while leaving the thing under
    test fully intact: two waiters registered on ONE parent, one
    ``notify_changed`` waking both, each resolving only on its own row.
    """
    import threading

    lock = threading.Lock()
    real = interactions.get_interaction

    def _serial(interaction_id):
        with lock:
            return real(interaction_id)

    monkeypatch.setattr(interactions, "get_interaction", _serial)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _wait_pending(session_id, timeout=2.0, count=1):
    """Poll until ``count`` pending permission rows exist on ``session_id``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        rows = [
            r for r in interactions.get_pending_interactions(session_id)
            if r.get("kind") == "permission"
        ]
        if len(rows) >= count:
            return rows
        await asyncio.sleep(0.01)
    raise AssertionError(
        f"expected {count} pending permission row(s) on {session_id}"
    )


def _route(worker_session_id=WORKER_A, label="reviewer"):
    return approvals.register_route(
        worker_session_id=worker_session_id,
        parent_session_id=PARENT,
        label=label,
        provider_id="prov-openai",
        model_id="gpt-5.5",
    )


def _route_perm(kwargs):
    """Production shape: the caller hands in its own request_permission."""
    return approvals.route_permission(kwargs, ph.permission_handler.request_permission)


def _kwargs(session_id=WORKER_A, request_id=None, **over):
    out = dict(
        request_id=request_id or f"perm-{session_id}-abc123",
        session_id=session_id,
        profile_id="default",
        tool_name="Bash",
        tool_input={"command": "ls"},
        broadcast_func=AsyncMock(),
    )
    out.update(over)
    return out


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

class TestRouteRegistry:

    def test_register_and_lookup(self):
        route = _route()
        assert approvals.get_route(WORKER_A) is route
        assert route.parent_session_id == PARENT
        assert route.display_label == "reviewer"
        assert route.binding == "prov-openai · gpt-5.5"

    def test_unknown_session_has_no_route(self):
        _route()
        assert approvals.get_route("some-ordinary-session") is None
        assert approvals.get_route(None) is None
        assert approvals.get_route("") is None


# ---------------------------------------------------------------------------
# Correlation — the sharp edge
# ---------------------------------------------------------------------------

class TestScopedRequestId:

    def test_production_id_is_untouched(self):
        """``query_engine`` mints ``perm-<worker_session_id>-<hex>`` already."""
        route = _route()
        rid = f"perm-{WORKER_A}-deadbeef"
        assert approvals.scoped_request_id(route, rid) == rid


# ---------------------------------------------------------------------------
# Tagging (rides existing payload fields)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The normal (non-worker) path is unchanged
# ---------------------------------------------------------------------------

class TestNonWorkerPathUnchanged:


    async def test_ordinary_prompt_payload_and_event_carry_no_worker_tag(self, mock_db):
        h = PermissionHandler()
        broadcast = AsyncMock()
        task = asyncio.create_task(h.request_permission(**_kwargs(
            session_id="ordinary-session",
            request_id="r-plain",
            broadcast_func=broadcast,
        )))
        rows = await _wait_pending("ordinary-session")

        payload = rows[0]["payload"]
        assert "provider_agent" not in payload
        assert payload["request_id"] == "r-plain"
        # Legacy payload shape, exactly.
        assert set(payload) == {
            "request_id", "profile_id", "tool_name", "tool_input",
        }

        await h.respond("r-plain", "ordinary-session", "allow", broadcast_func=broadcast)
        assert isinstance(await asyncio.wait_for(task, 12.0), PermissionResultAllow)

        events = [
            c.args[0] for c in broadcast.call_args_list
            if c.args and c.args[0].get("type") == "permission_request"
        ]
        assert len(events) == 1
        assert "provider_agent" not in events[0]
        # Legacy WS shape, exactly.
        assert set(events[0]) == {
            "type", "session_id", "request_id", "tool_name", "tool_input",
            "queue_position", "queue_total",
        }

    async def test_ordinary_prompt_is_unaffected_by_a_live_worker_route(self, mock_db):
        """A registered worker route must not leak into any other session."""
        _route()
        broadcast = AsyncMock()
        task = asyncio.create_task(_route_perm(_kwargs(
            session_id="ordinary-session",
            request_id="r-plain",
            broadcast_func=broadcast,
        )))
        rows = await _wait_pending("ordinary-session")
        assert "provider_agent" not in rows[0]["payload"]
        assert rows[0]["payload"]["request_id"] == "r-plain"
        assert interactions.get_pending_interactions(PARENT) == []

        await ph.permission_handler.respond(
            "r-plain", "ordinary-session", "allow", broadcast_func=broadcast
        )
        assert isinstance(await asyncio.wait_for(task, 12.0), PermissionResultAllow)
        # The caller's OWN broadcast was used, not a parent-directed one.
        assert any(
            c.args and c.args[0].get("type") == "permission_request"
            and c.args[0].get("session_id") == "ordinary-session"
            for c in broadcast.call_args_list
        )


# ---------------------------------------------------------------------------
# The redirect
# ---------------------------------------------------------------------------

class TestWorkerPromptLandsOnParent:

    async def test_row_is_created_on_the_parent_not_the_worker(
        self, mock_db, unpooled_parent
    ):
        _route()
        task = asyncio.create_task(_route_perm(_kwargs()))
        rows = await _wait_pending(PARENT)

        assert interactions.get_pending_interactions(WORKER_A) == []
        payload = rows[0]["payload"]
        assert rows[0]["session_id"] == PARENT
        assert rows[0]["kind"] == "permission"  # no new interaction kind

        tag = payload["provider_agent"]
        assert tag["worker_session_id"] == WORKER_A
        assert tag["parent_session_id"] == PARENT
        assert tag["label"] == "reviewer"
        assert tag["provider_id"] == "prov-openai"
        assert tag["model_id"] == "gpt-5.5"
        # The label also rides the fields the existing UI already renders.
        assert "reviewer" in payload["title"]
        assert "reviewer" in payload["description"]

        await ph.permission_handler.respond(
            payload["request_id"], PARENT, "deny", broadcast_func=AsyncMock()
        )
        assert isinstance(await asyncio.wait_for(task, 12.0), PermissionResultDeny)

    async def test_allow_on_the_parent_resolves_the_worker_call(
        self, mock_db, unpooled_parent
    ):
        _route()
        task = asyncio.create_task(_route_perm(_kwargs()))
        rows = await _wait_pending(PARENT)
        rid = rows[0]["payload"]["request_id"]

        result = await ph.permission_handler.respond(
            rid, PARENT, "allow", broadcast_func=AsyncMock(),
            answered_by_device="dev-parent",
        )
        assert result["resolved"] is True

        out = await asyncio.wait_for(task, 12.0)
        assert isinstance(out, PermissionResultAllow)
        assert out.updated_input == {"command": "ls"}

    async def test_deny_on_the_parent_resolves_the_worker_call(
        self, mock_db, unpooled_parent
    ):
        _route()
        task = asyncio.create_task(_route_perm(_kwargs()))
        rows = await _wait_pending(PARENT)

        await ph.permission_handler.respond(
            rows[0]["payload"]["request_id"], PARENT, "deny",
            broadcast_func=AsyncMock(),
        )
        assert isinstance(await asyncio.wait_for(task, 12.0), PermissionResultDeny)

    async def test_ttl_expiry_resolves_the_worker_call_as_deny(
        self, mock_db, unpooled_parent, monkeypatch
    ):
        """Unanswered ⇒ the existing 5-minute TTL denies; the worker never hangs."""
        monkeypatch.setattr(ph, "PERMISSION_TTL_SECONDS", 0)
        _route()
        out = await asyncio.wait_for(
            _route_perm(_kwargs()), 12.0
        )
        assert isinstance(out, PermissionResultDeny)
        assert "timed out" in (out.message or "")

    async def test_a_vanished_parent_denies_instead_of_raising(self):
        """Any failure raising the row on the parent must still resolve."""
        async def _boom(**kwargs):
            raise RuntimeError("parent session is gone")

        _route()
        out = await asyncio.wait_for(
            approvals.route_permission(_kwargs(), _boom), 5.0
        )
        assert isinstance(out, PermissionResultDeny)
        assert out.message == approvals.ROUTE_FAILURE_MESSAGE

    async def test_cancellation_still_propagates(self):
        """The failure containment must not swallow a real cancellation."""
        async def _cancelled(**kwargs):
            raise asyncio.CancelledError()

        _route()
        with pytest.raises(asyncio.CancelledError):
            await approvals.route_permission(_kwargs(), _cancelled)


# ---------------------------------------------------------------------------
# Concurrency — many workers, ONE parent (ruling P12: fan-out is uncapped)
# ---------------------------------------------------------------------------

class TestConcurrentWorkers:

    async def test_two_workers_on_one_parent_resolve_independently(
        self, mock_db, unpooled_parent, serial_interaction_reads
    ):
        _route(WORKER_A, label="reviewer")
        _route(WORKER_B, label="tester")

        task_a = asyncio.create_task(_route_perm(
            _kwargs(session_id=WORKER_A, tool_input={"command": "ls"})
        ))
        task_b = asyncio.create_task(_route_perm(
            _kwargs(session_id=WORKER_B, tool_input={"command": "rm -rf /"})
        ))
        rows = await _wait_pending(PARENT, count=2)

        by_worker = {
            r["payload"]["provider_agent"]["worker_session_id"]: r["payload"]
            for r in rows
        }
        assert set(by_worker) == {WORKER_A, WORKER_B}
        # The whole point: no two live prompts on this parent share a request_id.
        assert (
            by_worker[WORKER_A]["request_id"] != by_worker[WORKER_B]["request_id"]
        )
        assert by_worker[WORKER_A]["title"].startswith("reviewer")
        assert by_worker[WORKER_B]["title"].startswith("tester")

        # Answer ONE. notify_changed wakes EVERY waiter on the parent, so this is
        # exactly where a cross-resolve would show up.
        await ph.permission_handler.respond(
            by_worker[WORKER_A]["request_id"], PARENT, "allow",
            broadcast_func=AsyncMock(),
        )
        out_a = await asyncio.wait_for(task_a, 12.0)
        assert isinstance(out_a, PermissionResultAllow)
        assert out_a.updated_input == {"command": "ls"}
        assert not task_b.done()  # B is still waiting on its OWN row

        await ph.permission_handler.respond(
            by_worker[WORKER_B]["request_id"], PARENT, "deny",
            broadcast_func=AsyncMock(),
        )
        assert isinstance(await asyncio.wait_for(task_b, 12.0), PermissionResultDeny)

    async def test_workers_sharing_a_request_id_are_still_disambiguated(
        self, mock_db, unpooled_parent
    ):
        """Belt: even with an identical incoming request_id, ids stay unique."""
        _route(WORKER_A, label="reviewer")
        _route(WORKER_B, label="tester")

        task_a = asyncio.create_task(_route_perm(
            _kwargs(session_id=WORKER_A, request_id="perm-collide")
        ))
        task_b = asyncio.create_task(_route_perm(
            _kwargs(session_id=WORKER_B, request_id="perm-collide")
        ))
        rows = await _wait_pending(PARENT, count=2)

        ids = {r["payload"]["request_id"] for r in rows}
        assert len(ids) == 2

        for r in rows:
            await ph.permission_handler.respond(
                r["payload"]["request_id"], PARENT, "deny",
                broadcast_func=AsyncMock(),
            )
        assert isinstance(await asyncio.wait_for(task_a, 12.0), PermissionResultDeny)
        assert isinstance(await asyncio.wait_for(task_b, 12.0), PermissionResultDeny)


# ---------------------------------------------------------------------------
# Delivery to the parent's UI
# ---------------------------------------------------------------------------

class TestDeliveryToParent:

    async def test_frame_goes_to_the_parents_socket_and_devices(self, monkeypatch):
        parent_socket = AsyncMock()
        fanout = AsyncMock()
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": parent_socket, "user_id": "user-1"},
        )
        from app.core import sync_engine as se

        monkeypatch.setattr(se.sync_engine, "broadcast_user_permission", fanout)

        send = approvals.parent_broadcast(_route())
        await send({"type": "permission_request", "session_id": PARENT})

        parent_socket.assert_awaited_once()
        assert parent_socket.await_args.args[0]["session_id"] == PARENT
        fanout.assert_awaited_once()
        assert fanout.await_args.args[0] == "user-1"          # user id
        assert fanout.await_args.args[1]["type"] == "permission_request"

    async def test_delivery_failures_are_swallowed(self, monkeypatch):
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {
                "broadcast_func": AsyncMock(side_effect=RuntimeError("socket gone")),
                "user_id": "user-1",
            },
        )
        from app.core import sync_engine as se

        monkeypatch.setattr(
            se.sync_engine, "broadcast_user_permission",
            AsyncMock(side_effect=RuntimeError("fanout gone")),
        )
        # Must not raise — delivery is best-effort; the durable row is the truth.
        await approvals.parent_broadcast(_route())({"type": "permission_request"})


# ---------------------------------------------------------------------------
# Killing a worker sweeps ITS prompts off the parent (and nothing else)
# ---------------------------------------------------------------------------

def _raise_worker_prompt(worker_session_id, request_id, session_id=PARENT, **tag):
    """A pending permission row on the PARENT (or ``session_id``), tagged with
    a worker — the exact shape ``redirect_kwargs`` + ``_build_permission_payload``
    persist. ``tag`` adds to the ``provider_agent`` tag (a remote proxy's id)."""
    return interactions.create_interaction(
        session_id,
        "permission",
        {
            "request_id": request_id,
            "profile_id": "default",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "provider_agent": {
                "worker_session_id": worker_session_id,
                "parent_session_id": session_id,
                "label": "reviewer",
                **tag,
            },
        },
        300,
    )


def _raise_plain_prompt(request_id="r-plain"):
    """An ordinary (untagged) pending permission row on the parent."""
    return interactions.create_interaction(
        PARENT,
        "permission",
        {
            "request_id": request_id,
            "profile_id": "default",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        },
        300,
    )


def _state(interaction_id):
    return interactions.get_interaction(interaction_id)["state"]


class TestCancelWorkerPrompts:
    """A killed worker's prompts must not outlive it on the parent's screen —
    and a SIBLING worker's must not be collateral damage."""

    def test_only_the_target_workers_rows_are_cancelled(self, mock_db, monkeypatch):
        notified = []
        monkeypatch.setattr(
            approvals_wait_module(), "notify_changed", notified.append
        )

        mine_1 = _raise_worker_prompt(WORKER_A, "r-a1")
        mine_2 = _raise_worker_prompt(WORKER_A, "r-a2")
        sibling = _raise_worker_prompt(WORKER_B, "r-b1")
        plain = _raise_plain_prompt()

        count = approvals.cancel_worker_prompts(WORKER_A, PARENT)

        assert count == 2
        assert _state(mine_1["id"]) == "cancelled"
        assert _state(mine_2["id"]) == "cancelled"
        # The sibling worker and the parent's own prompt are untouched.
        assert _state(sibling["id"]) == "pending"
        assert _state(plain["id"]) == "pending"
        # ONE notify for the whole sweep — it wakes every waiter on the parent.
        assert notified == [PARENT]


    def test_a_db_failure_never_raises(self, mock_db, monkeypatch):
        _raise_worker_prompt(WORKER_A, "r-a1")

        def _boom(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(interactions, "get_pending_interactions", _boom)
        assert approvals.cancel_worker_prompts(WORKER_A, PARENT) == 0


async def test_the_count_follows_the_parent_that_holds_the_prompt(
    mock_db, monkeypatch, unpooled_parent
):
    """The owner's other screens learn that a worker's approval waits, and that
    the phone answered it, on the PARENT: the worker's chat holds nothing."""
    from app.core.sync_engine import sync_engine
    from app.db import database

    published = AsyncMock()
    monkeypatch.setattr(sync_engine, "broadcast_session_attention", published)
    monkeypatch.setattr(sync_engine, "broadcast_user_permission", AsyncMock())
    counts = lambda: [c.args[1:3] for c in published.await_args_list]  # noqa: E731
    for sid in (PARENT, WORKER_A):
        database.create_session(session_id=sid, profile_id="default")
    _route()

    call = asyncio.create_task(_route_perm(_kwargs(request_id="r-w")))
    row = (await _wait_pending(PARENT))[0]
    async with asyncio.timeout(5):
        while not counts():
            await asyncio.sleep(0.01)
    assert counts() == [(PARENT, 1)]

    await ph.permission_handler.respond(row["payload"]["request_id"], PARENT, "allow")
    assert isinstance(await asyncio.wait_for(call, 12.0), PermissionResultAllow)
    assert counts() == [(PARENT, 1), (PARENT, 0)]


class TestDismissWorkerPrompts:
    """Cancelling the rows is not enough: the parent's open card for a stopped
    worker must close too, on every device, without a reload."""

    @pytest.fixture
    def ui(self, monkeypatch):
        from app.core import interaction_events
        from app.core import sync_engine as se
        from app.core import user_question_handler

        legs = {
            "socket": AsyncMock(), "fanout": AsyncMock(),
            "expired": AsyncMock(wraps=interaction_events.emit_interaction_expired),
            "attention": AsyncMock(),
        }
        monkeypatch.setattr(se.sync_engine, "broadcast_user_permission", legs["fanout"])
        monkeypatch.setattr(interaction_events, "emit_interaction_expired", legs["expired"])
        monkeypatch.setattr(user_question_handler, "publish_session_attention", legs["attention"])
        return legs

    async def test_the_parents_cards_close_for_the_stopped_worker_only(
        self, mock_db, monkeypatch, ui
    ):
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": ui["socket"], "user_id": "user-1"},
        )
        mine_1 = _raise_worker_prompt(WORKER_A, "r-a1")
        mine_2 = _raise_worker_prompt(WORKER_A, "r-a2")
        sibling = _raise_worker_prompt(WORKER_B, "r-b1")

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 2

        frame = {
            "type": "permission_queue_update",
            "session_id": PARENT,
            "resolved_ids": ["r-a1", "r-a2"],
            "remaining_count": 1,
        }
        ui["socket"].assert_awaited_once_with(frame)
        ui["fanout"].assert_awaited_once_with("user-1", frame)
        expired = sorted(c.args for c in ui["expired"].await_args_list)
        assert expired == sorted([
            (PARENT, mine_1["id"], "r-a1", "cancelled"),
            (PARENT, mine_2["id"], "r-a2", "cancelled"),
        ])
        assert {c.args for c in ui["attention"].await_args_list} == {(PARENT,)}
        assert _state(sibling["id"]) == "pending"

    async def test_an_unpooled_parent_still_reaches_the_owners_devices(
        self, mock_db, monkeypatch, ui
    ):
        monkeypatch.setattr(approvals, "_parent_refs", lambda sid: {})
        monkeypatch.setattr(
            ph.permission_handler, "_resolve_user_id", AsyncMock(return_value="user-1"),
        )
        _raise_worker_prompt(WORKER_A, "r-a1")

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 1

        ui["fanout"].assert_awaited_once()
        assert ui["fanout"].await_args.args[0] == "user-1"
        assert ui["fanout"].await_args.args[1]["resolved_ids"] == ["r-a1"]

    async def test_nothing_to_cancel_sends_nothing(self, mock_db, monkeypatch, ui):
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": ui["socket"], "user_id": "user-1"},
        )
        _raise_worker_prompt(WORKER_B, "r-b1")

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 0

        ui["socket"].assert_not_awaited()
        ui["fanout"].assert_not_awaited()
        ui["expired"].assert_not_awaited()

    async def test_an_answer_that_wins_the_race_sends_no_dismissal(
        self, mock_db, monkeypatch, ui
    ):
        """The owner answers between the pending read and the cancel: the
        guarded cancel loses, and that row's card is not closed under them."""
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": ui["socket"], "user_id": "user-1"},
        )
        answered = _raise_worker_prompt(WORKER_A, "r-a1")
        cancelled = _raise_worker_prompt(WORKER_A, "r-a2")
        real_cancel = interactions.cancel_interaction

        def _answer_first(interaction_id, **kw):
            if interaction_id == answered["id"]:
                assert interactions.answer_interaction(interaction_id, {"decision": "allow"})
            return real_cancel(interaction_id, **kw)

        monkeypatch.setattr(interactions, "cancel_interaction", _answer_first)

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 1

        assert _state(answered["id"]) == "answered"
        assert ui["socket"].await_args.args[0]["resolved_ids"] == ["r-a2"]
        assert [c.args for c in ui["expired"].await_args_list] == [
            (PARENT, cancelled["id"], "r-a2", "cancelled"),
        ]

    async def test_the_only_row_answered_first_sends_nothing(
        self, mock_db, monkeypatch, ui
    ):
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": ui["socket"], "user_id": "user-1"},
        )
        _raise_worker_prompt(WORKER_A, "r-a1")
        real_cancel = interactions.cancel_interaction

        def _answer_first(interaction_id, **kw):
            assert interactions.answer_interaction(interaction_id, {"decision": "deny"})
            return real_cancel(interaction_id, **kw)

        monkeypatch.setattr(interactions, "cancel_interaction", _answer_first)

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 0
        ui["socket"].assert_not_awaited()
        ui["fanout"].assert_not_awaited()
        ui["expired"].assert_not_awaited()

    async def test_a_prompt_sent_up_to_the_assistants_home_chat_closes_there(
        self, mock_db, monkeypatch, ui
    ):
        """In a chat the assistant started, a Task's prompt is held by the
        assistant's home chat: it is swept and closed on that chat too."""
        from app.core import session_orchestration

        home = "assistant-home"
        sockets = {PARENT: AsyncMock(), home: AsyncMock()}
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": sockets[sid], "user_id": "user-1"},
        )
        monkeypatch.setattr(
            session_orchestration, "started_by_owner",
            lambda sid: home if sid == PARENT else None,
        )
        on_parent = _raise_worker_prompt(WORKER_A, "r-a1")
        on_home = _raise_worker_prompt(WORKER_A, "r-a2", session_id=home)
        sibling = _raise_worker_prompt(WORKER_B, "r-b1", session_id=home)

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 2

        assert _state(on_parent["id"]) == _state(on_home["id"]) == "cancelled"
        assert _state(sibling["id"]) == "pending"
        sockets[PARENT].assert_awaited_once_with({
            "type": "permission_queue_update", "session_id": PARENT,
            "resolved_ids": ["r-a1"], "remaining_count": 0,
        })
        sockets[home].assert_awaited_once_with({
            "type": "permission_queue_update", "session_id": home,
            "resolved_ids": ["r-a2"], "remaining_count": 1,
        })
        assert sorted(c.args for c in ui["expired"].await_args_list) == sorted([
            (PARENT, on_parent["id"], "r-a1", "cancelled"),
            (home, on_home["id"], "r-a2", "cancelled"),
        ])

    async def test_a_home_chat_snoozed_after_the_prompt_still_has_it_closed(
        self, mock_db, monkeypatch, ui
    ):
        """Real rows: the assistant's home started the launching chat, the
        Task's prompt went up to the home, then the home was snoozed. New
        prompts no longer route there, but the held one is still dismissed."""
        from app.core import session_orchestration
        from app.db import database, sessions, turns

        home = "assistant-home"
        database.create_profile("agent", "Agent", None, {"model": "sonnet"})
        monkeypatch.setattr(session_orchestration, "_principal", lambda sid: None)
        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": ui["socket"], "user_id": "user-1"},
        )
        for sid in (home, PARENT):
            sessions.create_session(sid, "agent", title=sid, is_active=True,
                                    model="sonnet", permission_mode="default")
        turns.enqueue_turn(
            PARENT, "orchestration", prompt="work", profile_id="agent",
            payload={"orchestration_sender": home},
            command_id="orchestration:start:" + "a" * 64,
        )
        on_home = _raise_worker_prompt(WORKER_A, "r-a1", session_id=home)
        sessions.set_session_active(home, False, snoozed_until="2099-01-01T00:00:00+00:00")
        assert session_orchestration.approval_starter(PARENT) is None

        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 1

        assert _state(on_home["id"]) == "cancelled"
        assert [c.args for c in ui["expired"].await_args_list] == [
            (home, on_home["id"], "r-a1", "cancelled"),
        ]

    async def test_a_remote_withdrawal_closes_only_its_own_proxy_card(
        self, mock_db, monkeypatch, ui
    ):
        """A single withdrawal keeps its approval-id filter; a finished child's
        report drops the rest of its proxies — each closing the cards."""
        from app.core import remote_task_approvals as relay

        monkeypatch.setattr(
            approvals, "_parent_refs",
            lambda sid: {"broadcast_func": ui["socket"], "user_id": "user-1"},
        )
        withdrawn = _raise_worker_prompt(WORKER_A, "r-x", remote_approval_id="x" * 32)
        other = _raise_worker_prompt(WORKER_A, "r-y", remote_approval_id="y" * 32)
        local = _raise_worker_prompt(WORKER_A, "r-local")

        assert await relay._dismiss_proxies(PARENT, WORKER_A, "x" * 32) == 1
        assert _state(withdrawn["id"]) == "cancelled"
        assert _state(other["id"]) == "pending"
        ui["socket"].assert_awaited_once()
        assert ui["socket"].await_args.args[0]["resolved_ids"] == ["r-x"]

        assert await relay.drop_proxies(PARENT, WORKER_A) == 1
        assert _state(other["id"]) == "cancelled"
        assert _state(local["id"]) == "pending"
        assert ui["socket"].await_args.args[0]["resolved_ids"] == ["r-y"]


class TestPromptsNobodyCanAnswer:
    """#2261: a worker's prompt on another chat goes once the call that asked
    is gone. It is never answered for the owner, and a live one stays."""

    @pytest.fixture(autouse=True)
    def _chats(self, mock_db, unpooled_parent, monkeypatch):
        from app.core import sync_engine as se
        from app.core.config import settings
        from app.db import database

        monkeypatch.setattr(se.sync_engine, "broadcast_user_permission", AsyncMock())
        for sid in (PARENT, WORKER_A, WORKER_B, "elsewhere"):
            database.create_session(session_id=sid, profile_id="default")
        with database.get_db() as conn:
            for sid in (PARENT, WORKER_A, WORKER_B):
                conn.cursor().execute("UPDATE sessions SET instance_id=%s WHERE id=%s",
                                      (settings.effective_instance_id, sid))
            conn.cursor().execute("UPDATE sessions SET instance_id='another-install' WHERE id='elsewhere'")

    async def test_a_restart_closes_what_its_dead_calls_asked(self):
        from app.core.startup_reconcile import _close_abandoned_prompts

        dead = [_raise_worker_prompt(WORKER_A, "r-dead"), _raise_plain_prompt("r-own")]
        kept = [
            # Let go as "not run yet": the answer wakes the agent.
            interactions.create_interaction(PARENT, "permission", {
                "request_id": "r-let-go", "released": True}, 300),
            _raise_worker_prompt(WORKER_A, "r-remote", remote_approval_id="x" * 32),
            _raise_worker_prompt("elsewhere", "r-elsewhere"),
            interactions.create_interaction(PARENT, "question", {"request_id": "r-q"}, 300),
        ]

        assert await _close_abandoned_prompts() == 2
        assert [_state(r["id"]) for r in dead] == ["cancelled", "cancelled"]
        assert [_state(r["id"]) for r in kept] == ["pending"] * 4
        assert not any(interactions.get_interaction(r["id"])["answer"] for r in dead)

    async def test_a_prompt_already_asked_again_at_boot_stays(self):
        from app.core.startup_reconcile import _close_abandoned_prompts

        _route()
        call = asyncio.create_task(_route_perm(_kwargs(request_id="r-live")))
        row = (await _wait_pending(PARENT))[0]
        assert await _close_abandoned_prompts() == 0
        await ph.permission_handler.respond(row["payload"]["request_id"], PARENT, "allow")
        assert isinstance(await asyncio.wait_for(call, 12.0), PermissionResultAllow)

    async def test_stopping_the_asking_chat_closes_its_prompt_on_the_other(self):
        mine = _raise_worker_prompt(WORKER_A, "r-a")
        sibling, plain = _raise_worker_prompt(WORKER_B, "r-b"), _raise_plain_prompt()

        assert await ph.permission_handler.cancel_all_requests(WORKER_A) == 1
        assert _state(mine["id"]) == "cancelled"
        assert _state(sibling["id"]) == _state(plain["id"]) == "pending"

    @pytest.mark.parametrize("end", ["stop", "eviction"])
    async def test_a_chat_that_ends_closes_only_what_it_asked_itself(self, end):
        """The chat also shows what others ask, and what it asked but let go:
        those have their own ends (#523, #2261)."""
        from app.core.resource_monitor import _on_pool_eviction

        own = _raise_plain_prompt("r-own")
        kept = [
            interactions.create_interaction(PARENT, "permission", {
                "request_id": "r-let-go", "tool_name": "Bash", "released": True}, 900),
            _raise_worker_prompt(WORKER_A, "r-started-chat"),
            _raise_worker_prompt(WORKER_B, "r-remote", remote_approval_id="x" * 32),
        ]
        if end == "stop":  # session_runtime.request_interrupt's own step
            assert await ph.permission_handler.cancel_all_requests(PARENT) == 1
        else:
            await _on_pool_eviction(PARENT, "idle")
        assert _state(own["id"]) == "cancelled"
        assert [_state(r["id"]) for r in kept] == ["pending"] * 3

    async def test_a_request_let_go_after_the_sweep_read_it_stays(self, monkeypatch):
        """The release lands between the sweep's read and its cancel."""
        row = _raise_plain_prompt("r-own")
        real_cancel = interactions.cancel_interaction

        def release_first(interaction_id, **kw):
            assert interactions.mark_interaction_released(interaction_id)
            return real_cancel(interaction_id, **kw)

        monkeypatch.setattr(interactions, "cancel_interaction", release_first)
        assert await ph.permission_handler.cancel_all_requests(PARENT) == 0
        assert interactions.answer_interaction(row["id"], {"decision": "allow"})

    async def test_a_prompt_on_a_chat_another_worker_owns_is_never_written(self, monkeypatch):
        from app.network import control

        monkeypatch.setattr(control, "owner_of",
                            lambda chat: "dev-2" if chat["id"] == PARENT else None)
        shown = _raise_worker_prompt(WORKER_A, "r-mirror")
        assert await ph.permission_handler.cancel_all_requests(WORKER_A) == 0
        assert await approvals.dismiss_worker_prompts(WORKER_A, PARENT) == 0
        assert _state(shown["id"]) == "pending"

    @pytest.mark.parametrize("remote", [False, True])
    async def test_a_cut_call_takes_its_prompt_along(self, remote):
        """Not a proxy's: its Task child still waits on another worker."""
        tag = {"worker_session_id": WORKER_A, **({"remote_approval_id": "x" * 32} if remote else {})}
        call = asyncio.create_task(ph.permission_handler.request_permission(
            request_id="r-cut", session_id=PARENT, profile_id="default", tool_name="Bash",
            tool_input={"command": "ls"}, broadcast_func=AsyncMock(), provider_agent=tag))
        row = (await _wait_pending(PARENT))[0]
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert _state(row["id"]) == ("pending" if remote else "cancelled")


def approvals_wait_module():
    """The ``interaction_wait`` module object ``cancel_worker_prompts`` imports."""
    from app.core import interaction_wait as iw

    return iw


# ---------------------------------------------------------------------------
# dispatch_worker registers the route
# ---------------------------------------------------------------------------

class TestDispatchWiring:

    def test_dispatch_worker_registers_the_route(self, monkeypatch):
        from app.core import provider_agent as pa
        from app.core import project_resolver
        from app.core import turn_manager as tm_mod
        from app.db import database as db

        created = {}

        async def _submit_async(session_id, source, **kwargs):
            created["worker"] = session_id
            return "turn-1"

        async def _idle(session_id, timeout=300.0):
            return True

        # dispatch_worker submits through submit_async. Left unstubbed it
        # writes a real ``queued`` turn row, and _worker_still_working treats a
        # queued turn as work in progress (#1868), so the dispatch waited until
        # something ran that turn. Only a scheduler kick installed by an
        # earlier test in the same process did, so the test passed or hung on
        # the 120 s timeout depending on xdist test order.
        monkeypatch.setattr(tm_mod, "submit_async", _submit_async)
        monkeypatch.setattr(tm_mod, "wait_session_idle", _idle)
        monkeypatch.setattr(tm_mod, "interrupt", lambda *a, **k: None)
        monkeypatch.setattr(db, "get_session", lambda sid: {"id": sid})
        monkeypatch.setattr(db, "create_session", lambda **kw: {"id": kw["session_id"]})
        monkeypatch.setattr(project_resolver, "resolve_existing_cwd", lambda row: None)
        monkeypatch.setattr(
            pa, "final_turn_outcome",
            lambda sid: {
                "usage": {}, "error": None, "interrupted": False,
                "terminal_found": True,
            },
        )
        monkeypatch.setattr(pa, "final_report_blocks", lambda sid: ["done"])

        outcome = asyncio.run(pa.dispatch_worker(
            parent_session_id=PARENT,
            profile_id="default",
            provider_id="prov-openai",
            model_id="gpt-5.5",
            prompt="review this",
            label="reviewer",
            tool_allowlist=["Read"],  # This wiring-only worker has no project.
        ))

        assert created["worker"] == outcome.session_id
        assert outcome.ok, outcome.error
        route = approvals.get_route(outcome.session_id)
        assert route is not None
        assert route.parent_session_id == PARENT
        assert route.display_label == "reviewer"
        assert route.provider_id == "prov-openai"
        assert route.model_id == "gpt-5.5"
