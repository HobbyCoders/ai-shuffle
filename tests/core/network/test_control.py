"""Session catalog mirrors, transcript tails, and driving a remote owner."""

import importlib
import inspect
import os
import subprocess
import sys
import types
from pathlib import Path

import httpx
import pytest

from app.core import placement
from app.db import database
from app.db import network as store
from app.db import session_events as events_db
from app.network import catalog, control, engine, tokens, transport
from tests.core.network.harness import converge, join
from tests.core.network.test_transport import ServedBy

REPO_ROOT = Path(__file__).resolve().parents[3]


LAZY_ACTIONS = (
    'app-logs', 'application-update', 'attach-project', 'away-mode', 'chat-access', 'chat-access-changed',
    'fast-wait', 'generation', 'git-catalog', 'git-op', 'git-state', 'handoff', 'orchestration-message',
    'orchestration-peers', 'orchestration-report', 'orchestration-report-forward', 'orchestration-start',
    'orchestration-start-readback', 'permission-mode', 'project-git', 'project-setup', 'projects-changed',
    'remote-usage', 'rewind', 'run-settings', 'session-active', 'session-delete', 'session-files',
    'session-fork', 'session-git', 'session-move', 'session-paused-task-cancel', 'session-settle-dismiss',
    'session-swarm-cancel', 'session-task-stop', 'task-approval', 'task-approval-answer', 'task-message',
    'task-report', 'task-start', 'task-status', 'task-stop', 'task-stop-scoped', 'terminal', 'terminal-owner',
    'watches', 'worker-settings', 'worker-sign-ins',
)


def test_lazy_control_actions_are_exactly_the_known_set():
    assert sorted(control._LAZY_HANDLERS) == sorted(LAZY_ACTIONS)


@pytest.mark.parametrize("action", LAZY_ACTIONS)
def test_every_lazy_control_action_resolves_to_an_async_handler(action):
    assert control.known_action(action)
    assert inspect.iscoroutinefunction(control._LAZY_HANDLERS[action]())


@pytest.mark.parametrize("action, module, name", [
    ("rewind", "app.api.rewind_owner", "handle_rewind"),
    ("session-fork", "app.api.sessions_fork", "handle_fork"),
    ("task-stop", "app.core.remote_task", "handle_task_stop"),
    ("session-task-stop", "app.api.task_stop_owner", "handle_task_stop"),
    ("remote-usage", "app.core.spending_limits", "handle_remote_usage"),
    ("git-op", "app.network.git", "handle_op"),
])
def test_lazy_control_action_targets(action, module, name):
    assert control._LAZY_HANDLERS[action]() is getattr(importlib.import_module(module), name)


def _import_outcome(load):
    try:
        value = load()
    except (ImportError, AttributeError) as exc:
        return type(exc), str(exc), exc.name, getattr(exc, "path", None), getattr(exc, "name_from", None)
    return "loaded", getattr(value, "__name__", value)


def test_lazy_loader_matches_a_written_from_import(tmp_path, monkeypatch):
    """The loader's result or error (type, text, name, path, name_from) is the statement's own."""
    (tmp_path / "_control_probe_pkg").mkdir()
    (tmp_path / "_control_probe_pkg" / "__init__.py").write_text("")
    (tmp_path / "_control_probe_pkg" / "child.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    bare = types.ModuleType("_control_probe_bare")

    def reported_file(name):  # no stored __file__, but one is reported
        if name == "__file__":
            return "/reported/file.py"
        raise AttributeError(name)

    bare.__getattr__ = reported_file
    monkeypatch.setitem(sys.modules, "_control_probe_bare", bare)

    def child_not_loaded():
        sys.modules.pop("_control_probe_pkg.child", None)
        vars(sys.modules.get("_control_probe_pkg", types)).pop("child", None)

    def child_blocked():
        child_not_loaded()
        sys.modules["_control_probe_pkg.child"] = None

    def missing_name():
        from json import no_such_handler  # type: ignore[attr-defined]
        return no_such_handler

    def missing_module():
        from app.no_such_control_module import handle  # type: ignore[import-not-found]
        return handle

    def bare_module():
        from _control_probe_bare import handle  # type: ignore[import-not-found]
        return handle

    def package_child():
        from _control_probe_pkg import child  # type: ignore[import-not-found]
        return child

    def missing_attribute():  # the Git actions' form: import, then an attribute
        from json import decoder
        return decoder.no_such_handler  # type: ignore[attr-defined]

    cases = [
        (missing_name, ("json", "no_such_handler"), None),
        (missing_module, ("app.no_such_control_module", "handle"), None),
        (bare_module, ("_control_probe_bare", "handle"), None),
        (package_child, ("_control_probe_pkg", "child"), child_not_loaded),
        (package_child, ("_control_probe_pkg", "child"), child_blocked),
        (missing_attribute, ("json", "decoder", "no_such_handler"), None),
    ]
    try:
        for written, target, setup in cases:
            setup = setup or (lambda: None)
            setup()
            expected = _import_outcome(written)
            setup()
            assert _import_outcome(control._lazy(*target)) == expected, (target, setup)
    finally:
        sys.modules.pop("_control_probe_pkg.child", None)
        sys.modules.pop("_control_probe_pkg", None)
    with pytest.raises(ValueError):
        control._lazy("json; import os", "loads")


def test_each_lazy_action_failure_has_its_own_error_log_group():
    """A missing export fails each action from its own code, so the error log keeps the faults apart."""
    import logging

    from app.core.error_log_handler import _group_key

    keys = set()
    for action, loader in control._LAZY_HANDLERS.items():
        handler = loader()
        with pytest.MonkeyPatch.context() as patch:
            for module in [m for name, m in sys.modules.items() if name.startswith("app.") and m is not None]:
                for export in [name for name, value in vars(module).items() if value is handler]:
                    patch.delattr(module, export)
            with pytest.raises((ImportError, AttributeError)) as failure:
                loader()
        record = logging.LogRecord("app.network.control", logging.ERROR, __file__, 1, "control action failed",
                                   None, (failure.type, failure.value, failure.tb))
        keys.add(_group_key(record))
    assert len(keys) == len(control._LAZY_HANDLERS) == len(LAZY_ACTIONS)


def test_git_actions_resolve_through_the_package_attribute(monkeypatch):
    import app.network
    stand_in = types.SimpleNamespace(handle_state=object(), handle_catalog=object(), handle_op=object())
    monkeypatch.setattr(app.network, "git", stand_in, raising=False)
    assert control._LAZY_HANDLERS["git-state"]() is stand_in.handle_state
    assert control._LAZY_HANDLERS["git-catalog"]() is stand_in.handle_catalog
    assert control._LAZY_HANDLERS["git-op"]() is stand_in.handle_op


def test_importing_control_loads_no_lazy_handler_module():
    modules = sorted({loader().__module__ for loader in control._LAZY_HANDLERS.values()})
    code = (
        "import sys\n"
        "import app.network.control\n"
        f"loaded = [m for m in {modules!r} if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(REPO_ROOT / "fluid")])}
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def _new_session(worker, session_id, title, *, target=None):
    with worker.active():
        database.create_session(session_id=session_id, profile_id="default", project_id=None, title=title,
                                is_active=True, target_instance_id=target)
        events_db.append_events(session_id, [
            {"type": "message.user", "payload": {"type": "message.user", "content": "hello from " + worker.name}},
            {"type": "message.assistant", "payload": {"type": "message.assistant", "content": "hi!", "kind": "text"}},
        ])
        engine.scan_all()


def test_catalog_mirrors_sessions_and_events_to_peers(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    _new_session(a, "s1", "First on A")
    with a.active():
        row = database.get_session("s1")
        assert row["owner_device_id"] == a.device_id
        published = [o for o in store.ops_since({}) if o["collection"] in ("sessions", "session_events")]
        assert {o["collection"] for o in published} == {"sessions", "session_events"}
        assert sorted(o["order_seq"] for o in published if o["collection"] == "session_events") == [1, 2]
    converge([a, b])
    with b.active():
        mirror = database.get_session("s1")
        assert mirror is not None and mirror["owner_device_id"] == a.device_id and mirror["title"] == "First on A"
        assert mirror.get("instance_id") in (None, "")
        events = events_db.get_events("s1", 0)
        assert [e["seq"] for e in events] == [1, 2] and events[0]["payload"]["content"] == "hello from a"
        assert events_db.get_max_seq("s1") == 2
        # The mirror is read-only: B's scan publishes nothing for A's session.
        assert engine.scan_all() == 0
        decision = placement.resolve_placement(mirror)
        assert decision.kind == "none"  # A is not "online" from B's point of view here
        assert control.owner_of(mirror) == a.device_id
        listing = database.get_installs_map()
        assert a.device_id in listing and listing[a.device_id]["device_name"] == "A"
    # New events on A flow as a tail.
    with a.active():
        events_db.append_events("s1", [{"type": "message.assistant", "payload": {"type": "message.assistant", "content": "more", "kind": "text"}}])
        assert catalog.publish_events() == 1
    converge([a, b])
    with b.active():
        assert events_db.get_max_seq("s1") == 3
    # Enrichment on B marks the session remote with A's name.
    with b.active():
        from app.api.sessions_helpers import _annotate_cluster_fields as enrich_sessions_with_device_info
        rows = [dict(database.get_session("s1"))]
        enrich_sessions_with_device_info(rows)
        assert rows[0]["is_remote"] and rows[0]["device_name"] == "A"


def test_last_owned_session_deletion_retracts_children_but_preserves_peer_records(workers):
    a, b = workers("last-owner"), workers("remaining-peer")
    with a.active():
        engine.create_network("Final session")
    join(a, b)
    for worker, sid in ((a, "local-last"), (b, "peer-kept")):
        with worker.active():
            database.create_session(session_id=sid, profile_id="default", project_id=None, title=sid)
            with store.get_db() as conn:
                cur = conn.cursor()
                cur.execute("INSERT INTO tags(id,name) VALUES (%s,%s)", (sid, sid))
                cur.execute("INSERT INTO session_tags(session_id,tag_id) VALUES (%s,%s)", (sid, sid))
                cur.execute("INSERT INTO pending_interactions(id,session_id,kind,payload) VALUES (%s,%s,%s,%s)",
                            (sid, sid, "question", '{"question":"test"}'))
            engine.scan_all(strict=True)
    converge([a, b])
    with a.active():
        database.delete_session("local-last")
        catalog.publish_owned()
        with store.get_db() as conn:
            cur = conn.cursor()
            for collection, local_id, peer_id in (
                    ("session_tags", "local-last|local-last", "peer-kept|peer-kept"),
                    ("pending_interactions", "local-last", "peer-kept")):
                assert store.get_record(cur, collection, local_id)["deleted"]
                assert not store.get_record(cur, collection, peer_id)["deleted"]
                assert store.get_record(cur, collection, peer_id)["origin_device_id"] == b.device_id
        assert catalog.publish_owned() == 0
    converge([a, b])
    with b.active():
        assert database.get_session("local-last") is None
        assert database.get_session("peer-kept") is not None
        with store.get_db() as conn:
            cur = conn.cursor()
            assert store.get_record(cur, "session_tags", "local-last|local-last")["deleted"]
            assert store.get_record(cur, "pending_interactions", "local-last")["deleted"]


def test_quiet_catalog_uses_one_query_and_finds_later_appends(workers):
    worker = workers("quiet-catalog")
    with worker.active():
        engine.create_network("Quiet catalog")
        for index in range(32):
            session_id = f"quiet-{index}"
            database.create_session(session_id=session_id, profile_id="default", project_id=None, title=session_id)
            events_db.append_events(session_id, [{"type": "message.user", "payload": {"content": "hello"}}])
        assert catalog.publish_events() == 32
        queries = []
        worker.raw.set_trace_callback(queries.append)
        try:
            assert catalog.publish_events() == 0
        finally:
            worker.raw.set_trace_callback(None)
        selects = [q for q in queries if q.lstrip().upper().startswith("SELECT")]
        assert len(selects) == 1
        # This is an actual append, not a fabricated dirty marker/cursor.
        events_db.append_events("quiet-31", [{"type": "message.user", "payload": {"content": "later"}}])
        assert catalog.publish_events() == 1
        assert catalog.publish_events() == 0
        # A reset cursor must remain eligible, even without events: PR #1240's
        # retraction path needs to see cleared transcripts on the next pass.
        with store.get_db() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM network_catalog_cursors WHERE session_id = %s", ("quiet-31",))
            cur.execute("DELETE FROM session_events WHERE session_id = %s", ("quiet-31",))
            assert "quiet-31" in catalog._owned_session_ids(
                cur, worker.device_id, recent_only=True, include_held=True, unpublished_only=True)


def test_placement_treats_own_device_id_as_me(workers):
    """A pin on our own device id resolves exactly like a pin on our instance id."""
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        from app.core.config import settings
        me = settings.effective_instance_id
        row = {"placement": {"where": f"runner:{a.device_id}"}, "instance_id": None, "owner_device_id": a.device_id}
        decision = placement.resolve_placement(row)
        assert (decision.kind, decision.runner_id) == ("runner", me)
        row = {"placement": None, "instance_id": None, "owner_device_id": a.device_id}
        decision = placement.resolve_placement(row)
        assert (decision.kind, decision.runner_id) == ("runner", me)
        row = {"placement": None, "instance_id": None, "owner_device_id": None}
        assert placement.resolve_placement(row).kind == "local"


async def test_remote_nonblocking_answer_is_durable_only_on_owner(workers, monkeypatch):
    from unittest.mock import AsyncMock
    from app.core.user_question_handler import user_question_handler
    from app.db import turns, interactions
    a, b = workers("a"), workers("b")
    served = ServedBy(a, "http://a.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    monkeypatch.setattr("app.core.turn_manager._kick", lambda sid: None)
    monkeypatch.setattr("app.core.turn_claim.notify_turns_changed", lambda sid: None)
    monkeypatch.setattr("app.core.interaction_wait.notify_changed", lambda sid: None)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    _new_session(a, "s-question", "On A")
    with a.active():
        await user_question_handler.post_question(
            request_id="remote-q", tool_use_id="tu", session_id="s-question",
            questions=[{"question": "Color?"}], broadcast_func=AsyncMock(),
        )
        catalog.publish_owned()
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
    with b.active():
        assert user_question_handler.get_pending_questions("s-question")[0]["nonblocking"] is True
        store.touch_member(a.device_id, endpoints=[served.base_url])
        kwargs = dict(request_id="remote-q", session_id="s-question", answers={"Color?": "blue"},
                      answered_by_device=None, dismissed=False, skipped=None)
        assert (await control.answer_question(a.device_id, **kwargs))["success"] is True
        assert (await control.answer_question(a.device_id, **kwargs))["success"] is False
        assert turns.get_queued_turns("s-question") == []
        with pytest.raises(control.ControlRefused):
            await control.answer_question(a.device_id, **{**kwargs, "session_id": "not-owned"})
    with a.active():
        assert len(turns.get_queued_turns("s-question")) == 1
        assert interactions.get_answered_interactions("s-question")[0]["answered_by_device"] == b.device_id


async def test_control_reauthenticates_after_owner_token_reset(workers, monkeypatch):
    from unittest.mock import AsyncMock
    from app.core import turn_manager

    a, b = workers("token-owner"), workers("token-viewer")
    served = ServedBy(a, "http://a.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    interrupt = AsyncMock(return_value={"id": "turn_1"})
    monkeypatch.setattr(turn_manager, "interrupt_async", interrupt)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    _new_session(a, "s-token", "On A")
    converge([a, b])
    with b.active():
        link = transport.PeerLink(a.device_id, [served.base_url])
        transport._links[a.device_id] = link
        async with httpx.AsyncClient() as client:
            await link.authenticate(client, engine.require_context())
        # Real issuer invalidation, as on restart, while the cached token's
        # advertised expiry is still in the future. No fabricated 401 response.
        tokens.reset_for_tests()
        served.requests.clear()
        result = await control.interrupt(a.device_id, "s-token", "stop")
        assert result["interrupted"] is True
        assert served.requests == [
            ("POST", "/api/v1/network/peer/control/interrupt"),
            ("POST", "/api/v1/network/peer/auth/challenge"),
            ("POST", "/api/v1/network/peer/auth/token"),
            ("POST", "/api/v1/network/peer/control/interrupt"),
        ]
        interrupt.assert_awaited_once()


@pytest.mark.parametrize("failure, attempts, auth_calls", [
    (transport.PeerTokenRejected("token rejected"), 2, 2),
    (transport.PeerError("HTTP 403 forbidden"), 1, 1),
    (transport.PeerError("HTTP 500 failed"), 1, 1),
    (httpx.ReadTimeout("timeout"), 1, 1),
])
async def test_control_retry_is_bounded_and_only_for_rejected_tokens(monkeypatch, failure, attempts, auth_calls):
    from unittest.mock import AsyncMock

    link = transport.PeerLink("owner", ["http://a.local:8000"])
    link.authenticate = AsyncMock()
    link._request = AsyncMock(side_effect=failure)
    monkeypatch.setitem(transport._links, "owner", link)
    from types import SimpleNamespace
    monkeypatch.setattr(engine, "require_context", lambda: SimpleNamespace(member=lambda _device_id: None))
    with pytest.raises((control.RunnerUnreachable, control.ControlRefused)):
        await control.call("owner", "session-git", {"action": "get_git_status"})
    assert link._request.await_count == attempts
    assert link.authenticate.await_count == auth_calls


@pytest.mark.parametrize("body", [b"<html>Bad gateway page</html>", b'{"ok": tr', b"\xff\xfe\xfa"])
async def test_an_unreadable_success_answer_may_have_been_applied(monkeypatch, body):
    """#1598: a 2xx whose body is not JSON came after the action was dispatched."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    sent = []

    def handle(request):
        sent.append(request.url.path)
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    real_async = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda *a, **kw: real_async(**{**kw, "transport": httpx.MockTransport(handle)}))
    link = transport.PeerLink("owner", ["http://a.local:8000"])
    link.authenticate = AsyncMock()
    monkeypatch.setitem(transport._links, "owner", link)
    monkeypatch.setattr(engine, "require_context",
                        lambda: SimpleNamespace(device_id="me", member=lambda _device_id: None))
    dispatched = []
    with pytest.raises(control.MaybeApplied, match="may still have been applied"):
        await control.call("owner", "turns", {"session_id": "s"}, on_dispatch=dispatched.append)
    assert sent == ["/api/v1/network/peer/control/turns"]
    assert dispatched == [True]


async def test_on_dispatch_is_not_called_when_nothing_reached_the_peer(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    link = transport.PeerLink("owner", ["http://a.local:8000"])
    link.authenticate = AsyncMock(side_effect=transport.PeerConnectFailed("connect failed"))
    link._request = AsyncMock()
    monkeypatch.setitem(transport._links, "owner", link)
    monkeypatch.setattr(control, "CONNECT_RETRY_DELAY", 0)
    monkeypatch.setattr(engine, "require_context",
                        lambda: SimpleNamespace(device_id="me", member=lambda _device_id: None))
    dispatched = []
    with pytest.raises(control.RunnerUnreachable) as raised:
        await control.call("owner", "turns", {}, on_dispatch=dispatched.append)
    assert not isinstance(raised.value, control.MaybeApplied)
    assert dispatched == [] and link._request.await_count == 0


@pytest.mark.parametrize("old_peer", [True, False])
async def test_compact_first_remote_protocol_refuses_old_peer_before_admission(workers, monkeypatch, old_peer):
    from app.core import turn_manager
    from app.db import turns

    a, b = workers("compact-owner"), workers("compact-sender")
    served = ServedBy(a, "http://compact-owner.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    monkeypatch.setattr(turn_manager, "_kick", lambda sid: None)
    if old_peer:
        monkeypatch.delitem(control._HANDLERS, "compact-first")
    with a.active():
        engine.create_network("Compact test")
    join(a, b)
    _new_session(a, "remote-compact", "Old chat")
    converge([a, b])
    with b.active():
        store.touch_member(a.device_id, endpoints=["http://compact-owner.local:8000"])
        kwargs = dict(prompt="send once", profile_id="default", payload={"compact_first": True},
                      owner_send=True, command_id="client-" + "b" * 32)
        if old_peer:
            with pytest.raises(control.ControlRefused, match="needs an update to compact first"):
                await control.submit_turn(a.device_id, "remote-compact", **kwargs)
        else:
            first = await control.submit_turn(a.device_id, "remote-compact", **kwargs)
            duplicate = await control.submit_turn(a.device_id, "remote-compact", **kwargs)
            assert duplicate["duplicate"]
            assert first["turn_id"] == duplicate["turn_id"]
            assert first["compact_turn_id"] == duplicate["compact_turn_id"]
    with a.active():
        queued = turns.get_queued_turns("remote-compact")
        assert [r["prompt"] for r in queued] == ([] if old_peer else ["/compact", "send once"])


async def test_remote_owner_receives_turns_interrupts_and_answers(workers, monkeypatch):
    a, b = workers("a"), workers("b")
    served = ServedBy(a, "http://a.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    submitted, interrupted, permissions, questions = [], [], [], []

    async def fake_submit(session_id, source, **kwargs):
        submitted.append((session_id, source, kwargs))
        return "turn_1"

    async def fake_interrupt(session_id, mode, stop_background=False, turn_id=None):
        interrupted.append((session_id, mode, stop_background, turn_id))
        return {"id": "turn_1"}

    async def fake_permission(**kwargs):
        permissions.append(kwargs)
        return {"ok": True}

    async def fake_question(**kwargs):
        questions.append(kwargs)
        return True

    from app.core import turn_manager
    from app.core import permission_handler as ph_mod
    from app.core import user_question_handler as uq_mod
    monkeypatch.setattr(turn_manager, "submit_async", fake_submit)
    monkeypatch.setattr(turn_manager, "interrupt_async", fake_interrupt)
    monkeypatch.setattr(ph_mod.permission_handler, "respond", fake_permission)
    monkeypatch.setattr(uq_mod.user_question_handler, "respond", fake_question)

    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    _new_session(a, "s1", "On A")
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
    with b.active():
        mirror = database.get_session("s1")
        owner = control.owner_of(mirror)
        assert owner == a.device_id
        # Presence tells B where A lives.
        store.touch_member(a.device_id, endpoints=["http://a.local:8000"])
        result = await control.submit_turn(owner, "s1", prompt="do it", profile_id="default")
        assert result["turn_id"] == "turn_1"
        assert submitted[0][0] == "s1" and submitted[0][2]["payload"]["forwarded_by_device"] == b.device_id
        result = await control.interrupt(owner, "s1", "stop", stop_background=False)
        assert result["interrupted"] and interrupted[0][1] == "stop"
        await control.answer_permission(owner, request_id="req1", session_id="s1", decision="allow",
                                        remember=None, pattern=None, answered_by_device="phone")
        # The answering device is the authenticated caller, never a claimed id.
        assert permissions[0]["answered_by_device"] == b.device_id and permissions[0]["decision"] == "allow"
        await control.answer_question(owner, request_id="q1", session_id="s1", answers={"Q": "A"},
                                      answered_by_device=None, dismissed=False, skipped=None)
        assert questions[0]["answered_by_device"] == b.device_id
        # Invalid profiles are refused by the peer API before inserting a row.
        with pytest.raises(control.ControlRefused, match="Unknown profile: missing-profile"):
            await control.create_session(owner, {"id": "s-invalid", "profile_id": "missing-profile"}, None)
        # A session created on B but owned by A is created on A too.
        result = await control.create_session(owner, {"id": "s2", "profile_id": "default", "title": "Born on B"},
                                              {"prompt": "first", "source": "user"})
        assert result["session_id"] == "s2" and result["turn"]["turn_id"] == "turn_1"
        # Sessions A does not own are refused.
        with pytest.raises(control.ControlRefused):
            await control.submit_turn(owner, "s-unknown", prompt="x")
        hydrated = await control.hydrate(owner, "s1")
        assert hydrated["published"] == 0  # already published
    with a.active():
        assert database.get_session("s-invalid") is None
        assert database.get_session("s2")["owner_device_id"] == a.device_id
        assert database.get_session("s2")["title"] == "Born on B"
    # Unreachable owner surfaces as RunnerUnreachable.
    with b.active():
        store.touch_member(a.device_id, endpoints=["http://nowhere.local:9"])
        transport.reset_for_tests()
        with pytest.raises(control.RunnerUnreachable):
            await control.submit_turn(a.device_id, "s1", prompt="again")


@pytest.mark.parametrize("aware", [False, True], ids=["naive", "timezone-aware"])
async def test_create_remote_session_serializes_database_timestamps(workers, monkeypatch, aware):
    """Keep the DB producer and HTTP encoder; the SQLite shim returns date strings."""
    from datetime import datetime, timezone
    import json

    a, b = workers("a"), workers("b")
    served = ServedBy(a, "http://a.local:8000")
    real_async = httpx.AsyncClient
    sent = []

    def handle(request):
        if request.url.path.endswith("/control/sessions"):
            sent.append(json.loads(request.content))
        return served.handler(request)

    def async_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handle)
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        database.create_session(session_id="remote-dates", profile_id="default", project_id=None,
                                title="Remote branch", is_active=True, target_instance_id=a.device_id)
        database.set_session_branch("remote-dates", "fix/remote-dates", None)
        row = dict(database.get_session("remote-dates"))
        # PostgreSQL yields datetime objects for these actual database columns.
        for key in ("created_at", "updated_at"):
            value = row[key]
            timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
            row[key] = timestamp.replace(tzinfo=timezone.utc if aware else None)
        original = dict(row)
        result = await control.call(a.device_id, "sessions", {"session": row, "uploads": []})
        assert result["session_id"] == row["id"]
        assert row == original  # Encoding must not mutate the caller's database row.

    assert sent[0]["session"]["created_at"] == row["created_at"].isoformat()
    assert sent[0]["session"]["updated_at"] == row["updated_at"].isoformat()
    assert sent[0]["session"]["project_id"] is None
    assert sent[0]["uploads"] == []
    with a.active():
        received = database.get_session("remote-dates")
        assert received["owner_device_id"] == a.device_id
        assert received["title"] == "Remote branch"
        assert received["branch"] == "fix/remote-dates"


def test_fork_here_seeds_a_local_session_from_the_mirror(workers):
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    _new_session(a, "s1", "On A")
    converge([a, b])
    with b.active():
        result = control.fork_here("s1")
        forked = database.get_session(result["session_id"])
        assert forked["parent_session_id"] == "s1" and forked["owner_device_id"] == b.device_id
        assert forked["title"].endswith("(forked)") and result["context_chars"] > 0
        messages = database.get_session_messages(result["session_id"])
        assert messages and "hello from a" in messages[0]["content"]
        assert database.get_session("s1")["owner_device_id"] == a.device_id  # untouched
        with pytest.raises(LookupError):
            control.fork_here("nope")


def _served_client(monkeypatch, server):
    served = ServedBy(server, "http://a.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    return served


async def test_control_turns_whitelist_overrides_and_use_the_sessions_project(workers, monkeypatch):
    """NET-06: a member cannot move the owner's agent (``cwd``) or re-home the turn."""
    a, b = workers("a"), workers("b")
    served = _served_client(monkeypatch, a)
    submitted = []

    async def fake_submit(session_id, source, **kwargs):
        submitted.append(kwargs)
        return "turn_1"

    from app.core import turn_manager
    monkeypatch.setattr(turn_manager, "submit_async", fake_submit)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with a.active():
        database.create_project(project_id="proj-a", name="A's project", description=None, path="/srv/a")
        database.create_session(session_id="s-proj", profile_id="default", project_id="proj-a", title="On A",
                                is_active=True)
        engine.scan_all()
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        await control.submit_turn(a.device_id, "s-proj", prompt="go", project_id="proj-elsewhere",
                                  overrides={"cwd": "/", "worktree_info": {"x": 1}, "model": "x"})
        assert submitted[-1]["overrides"] == {"model": "x"}
        assert submitted[-1]["project_id"] == "proj-a"
        await control.submit_turn(a.device_id, "s-proj", prompt="go", overrides={"cwd": "/", "permission_mode": "acceptEdits"})
        assert submitted[-1]["overrides"] == {"permission_mode": "acceptEdits"}
        await control.submit_turn(a.device_id, "s-proj", prompt="go", overrides={"cwd": "/"})
        assert submitted[-1]["overrides"] is None
        await control.submit_turn(a.device_id, "s-proj", prompt="go", overrides={"effort": "high"})
        assert submitted[-1]["overrides"] == {"effort": "high"}
        # An effort this worker does not know is dropped, never refused.
        await control.submit_turn(a.device_id, "s-proj", prompt="go", overrides={"effort": "turbo"})
        assert submitted[-1]["overrides"] is None
        with pytest.raises(control.ControlRefused):
            await control.submit_turn(a.device_id, "s-proj", prompt="go", overrides={"permission_mode": "plan-evil"})
    assert len(submitted) == 5


async def test_control_turns_carry_the_context_window_to_the_owner(workers, monkeypatch):
    """A window picked mid-chat on a session another worker runs reaches that
    worker's session row, which every later turn of the session (a restart, a
    wake, a limit-reset resume) and its subagents read. It used to be dropped
    here, so the owner kept the window the session was created with and a
    Claude leg created at 1M stayed at 1M whatever the user picked after."""
    a, b = workers("a"), workers("b")
    served = _served_client(monkeypatch, a)
    from app.core import turn_manager
    real_submit = turn_manager.submit_async

    async def submit_without_running(session_id, source, **kwargs):
        return await real_submit(session_id, source, no_kick=True, **kwargs)

    monkeypatch.setattr(turn_manager, "submit_async", submit_without_running)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with a.active():
        database.create_session(session_id="s-window", profile_id="default", project_id=None, title="On A",
                                is_active=True, model="opus", context_window=1_000_000)
        engine.scan_all()
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        await control.submit_turn(a.device_id, "s-window", prompt="go",
                                  overrides={"model": "opus", "context_window": 200_000})
        for bad in (0, -1, "200000", True, 10**9):
            with pytest.raises(control.ControlRefused):
                await control.submit_turn(a.device_id, "s-window", prompt="go",
                                          overrides={"context_window": bad})
    with a.active():
        assert database.get_session("s-window")["context_window"] == 200_000
        from app.db import turns as turns_db
        assert turns_db.get_latest_turn("s-window")["overrides"]["context_window"] == 200_000
    with b.active():
        # #1895: B's browser still believes the chat is at 1M. Its base names
        # that, so the owner keeps the newer 200k pin.
        await control.submit_turn(a.device_id, "s-window", prompt="go",
                                  overrides={"model": "opus", "context_window": 1_000_000,
                                             "context_window_base": 1_000_000})
    with a.active():
        assert database.get_session("s-window")["context_window"] == 200_000
        latest = turns_db.get_latest_turn("s-window")["overrides"]
        assert latest["context_window"] == 200_000
        assert "context_window_base" not in latest
        # #1609: the owner set Auto; B's browser still shows Medium and sends
        # it with that base. The owner keeps Auto and the turn runs on it.
        database.set_session_run_binding("s-window", clear_effort=True)
    with b.active():
        stale = await control.submit_turn(a.device_id, "s-window", prompt="go",
                                          overrides={"model": "opus", "effort": "medium",
                                                     "effort_base": "medium"})
    with a.active():
        assert database.get_session("s-window")["effort"] is None
        latest = turns_db.get_latest_turn("s-window")["overrides"]
        assert "effort" not in latest and "effort_base" not in latest
    # The reply names the saved effort, so B can tell its own open composers:
    # A's announcement reaches only A's sockets.
    assert stale["session_updates"] == {"effort": None}
    with b.active():
        # A client that saw Auto picks High: saved, and nothing to correct.
        fresh = await control.submit_turn(a.device_id, "s-window", prompt="go",
                                          overrides={"model": "opus", "effort": "high",
                                                     "effort_base": None})
    with a.active():
        assert database.get_session("s-window")["effort"] == "high"
    assert "session_updates" not in fresh


@pytest.mark.parametrize("submitted, pushed", [
    # The owner dropped an outdated effort (Auto) and context window.
    ({"turn_id": "t", "session_updates": {"effort": None, "context_window": 200_000}},
     {"effort": None, "context_window": 200_000}),
    # Only run settings are pushed, never another field an owner might add.
    ({"turn_id": "t", "session_updates": {"effort": "high", "title": "x"}}, {"effort": "high"}),
    # A sent speed pick is never relayed: a late reply would undo a newer pick here.
    ({"turn_id": "t", "session_updates": {"effort": None, "fast": True, "speed": "fast"}}, {"effort": None}),
    ({"turn_id": "t", "session_updates": {"fast": True, "speed": "fast"}}, None),
    # An owner too old to report them, or nothing to correct.
    ({"turn_id": "t"}, None),
    ({"turn_id": "t", "session_updates": {"title": "x"}}, None),
    (None, None),
])
async def test_sender_pushes_the_owners_run_settings_to_its_clients(submitted, pushed):
    """#1609: the sending worker's open composers adopt what the owner saved."""
    from unittest.mock import AsyncMock, patch
    from app.core.sync_engine import sync_engine

    with patch.object(sync_engine, "broadcast_session_updated", new=AsyncMock()) as broadcast:
        await control.announce_owner_settings("s-1", submitted)
    if pushed is None:
        broadcast.assert_not_awaited()
    else:
        broadcast.assert_awaited_once_with(session_id="s-1", updates=pushed, source_device_id=None)


async def test_control_turns_steers_a_message_into_the_owners_live_turn(workers, monkeypatch):
    """#1786: a send forwarded from another device while the owner's turn runs
    is steered in at the next tool boundary, like a local send, instead of
    waiting for the turn to end (or for the owner to press Interrupt)."""
    a, b = workers("a"), workers("b")
    served = _served_client(monkeypatch, a)
    order: list = []
    live = {"s-steer": None}

    async def fake_submit(session_id, source, **kwargs):
        order.append(("submit", session_id))
        return "turn_q"

    async def fake_steer(session_id):
        order.append(("steer", session_id))
        return 1

    from app.core import session_runtime, turn_manager
    from app.db import turns as turns_db
    monkeypatch.setattr(turn_manager, "submit_async", fake_submit)
    monkeypatch.setattr(session_runtime, "try_steer_pending", fake_steer)
    monkeypatch.setattr(turns_db, "get_live_turn", lambda sid: live.get(sid))
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with a.active():
        database.create_session(session_id="s-steer", profile_id="default", project_id=None,
                                title="On A", is_active=True)
        engine.scan_all()
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        # Idle owner: the send starts its own turn; nothing to steer into.
        await control.submit_turn(a.device_id, "s-steer", prompt="first")
        assert order == [("submit", "s-steer")]
        # A turn is live on the owner: the queued row is handed to it.
        live["s-steer"] = {"id": "turn_live", "state": "running"}
        await control.submit_turn(a.device_id, "s-steer", prompt="mid-turn remark")
        assert order[1:] == [("submit", "s-steer"), ("steer", "s-steer")]


class _SteerAdapter:
    def __init__(self):
        self.calls = []

    async def steer(self, text, *, id=None, origin="user", accepted_at=None):
        self.calls.append((text, id))


async def _forward_into_live_turn(workers, monkeypatch, session_fields, live_turn, *, prompt,
                                  profile_id, overrides, workspace_project_ids=None, on_owner=None):
    """Start ``live_turn`` on owner A's session, then send ``prompt`` to it from
    member B through the real control route, with the real submit and steer.
    ``on_owner(session_id)`` runs on A afterwards, for checks of A's own rows.
    Returns ``(steered calls, queued row)``."""
    from unittest.mock import MagicMock, patch

    from app.core import session_runtime, turn_manager
    from app.db import turns as turns_db

    a, b = workers("a"), workers("b")
    served = _served_client(monkeypatch, a)
    monkeypatch.setattr(turn_manager, "_kick", lambda session_id: None)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    session_id = session_fields["session_id"]
    with a.active():
        database.create_session(project_id=None, is_active=True, **session_fields)
        if workspace_project_ids is not None:
            database.set_session_run_binding(session_id, workspace_project_ids=workspace_project_ids)
        engine.scan_all()
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
        turn = turns_db.enqueue_turn(session_id, live_turn.pop("source"), prompt="the live one", **live_turn)
        turns_db.start_turn(turn["id"])
        live = turns_db.get_turn(turn["id"])
    adapter = _SteerAdapter()
    pool = MagicMock(name="session_pool")
    pool.peek.return_value = MagicMock(adapter=adapter)
    session_runtime._live_runtimes[session_id] = session_runtime.SessionRuntime(live)
    try:
        with b.active(), patch("app.core.session_pool.get_session_pool", return_value=pool):
            store.touch_member(a.device_id, endpoints=[served.base_url])
            result = await control.submit_turn(a.device_id, session_id, prompt=prompt,
                                               profile_id=profile_id, overrides=overrides)
    finally:
        session_runtime._live_runtimes.pop(session_id, None)
    with a.active():
        row = turns_db.get_turn(result["turn_id"])
        if on_owner is not None:
            on_owner(session_id)
    return adapter.calls, row, live


async def test_control_turns_steer_an_owner_message_into_a_running_subagent(workers, monkeypatch):
    """The owner's phone is on member B; the Task worker runs on owner A. The
    forwarded message carries B's composer (another agent, a model, an effort
    and no permission mode, and the route itself keeps only some of those). It
    must take the worker's binding on A and steer into the worker's turn."""
    from app.core import provider_agent

    overrides = provider_agent.worker_turn_overrides(
        provider_id=None, model_id="opus", effort="high", cwd="/work/task-checkout",
        permission_mode="bypassPermissions", system_prompt_append="You are a coding subagent.",
    )
    calls, row, live = await _forward_into_live_turn(
        workers, monkeypatch,
        {"session_id": "s-worker", "profile_id": "default", "title": "Task worker",
         "model": "opus", "effort": "high", "hidden": True, "is_worker": True},
        {"source": provider_agent.WORKER_TURN_SOURCE, "profile_id": "general-purpose",
         "overrides": overrides},
        prompt="also check the tests", profile_id="coding",
        overrides={"model": "sonnet", "effort": "low", "fast": False, "workspace_project_ids": []},
    )

    assert calls == [("also check the tests", row["id"])]
    assert row["profile_id"] == "general-purpose"
    assert row["overrides"] == live["overrides"]


#: What the owner's own composer on A sends for a code chat with one extra
#: workspace folder; the turn it starts is the one a forwarded message must join.
_FOLDER_TURN_OVERRIDES = {"model": "opus", "effort": "high", "permission_mode": "default", "fast": False,
                          "workspace_project_ids": ["proj-docs"]}


@pytest.mark.parametrize("forwarded_folders", [
    # B's composer shows the chat's folders (the session row replicates them).
    ["proj-docs"],
    # B's composer holds another set, with an id A has never registered.
    ["proj-docs", "proj-not-on-a"],
    # B cleared them, or B is an older build / a chat composer that sends none.
    [],
    None,
], ids=["same", "wider", "cleared", "absent"])
async def test_control_turns_steer_into_a_turn_with_workspace_folders(workers, monkeypatch, forwarded_folders):
    """A turn started on A with an extra workspace folder: a message sent to it
    from another device steers in at the next tool boundary, as A's own send
    does. The route drops the forwarded folder list, so it must mean "keep this
    chat's folders" rather than "no folders" (which differed from the live turn
    and held the message until the turn ended). Whatever B sent, nothing of it
    reaches A's agent or A's stored set."""
    overrides = {k: v for k, v in _FOLDER_TURN_OVERRIDES.items() if k != "workspace_project_ids"}
    if forwarded_folders is not None:
        overrides["workspace_project_ids"] = forwarded_folders
    stored = {}

    def on_owner(session_id):
        from app.core.workspace_folders import normalize_workspace_project_ids
        stored["ids"] = normalize_workspace_project_ids(database.get_session(session_id)["workspace_project_ids"])

    calls, row, _live = await _forward_into_live_turn(
        workers, monkeypatch,
        {"session_id": "s-folders", "profile_id": "default", "title": "On A", "model": "opus",
         "effort": "high"},
        {"source": "user", "profile_id": "default", "overrides": dict(_FOLDER_TURN_OVERRIDES)},
        prompt="mid-turn remark", profile_id="default", overrides=overrides,
        workspace_project_ids=["proj-docs"], on_owner=on_owner,
    )

    assert calls == [("mid-turn remark", row["id"])]
    assert "workspace_project_ids" not in (row["overrides"] or {})
    assert stored["ids"] == ["proj-docs"]


async def test_control_turns_wait_when_the_owner_removed_a_folder_mid_turn(workers, monkeypatch):
    """The turn on A started with two extra folders, then the owner removed one
    in the folder picker (which saves at once). A message from B names no
    folders, so it means "this chat's folders" — now one. Steered into the live
    turn it would keep the removed folder in use; it waits for its own turn,
    which runs with the stored set."""
    live_overrides = dict(_FOLDER_TURN_OVERRIDES, workspace_project_ids=["proj-docs", "proj-removed"])
    calls, row, _live = await _forward_into_live_turn(
        workers, monkeypatch,
        {"session_id": "s-removed", "profile_id": "default", "title": "On A", "model": "opus",
         "effort": "high"},
        {"source": "user", "profile_id": "default", "overrides": live_overrides},
        prompt="mid-turn remark", profile_id="default",
        overrides={k: v for k, v in _FOLDER_TURN_OVERRIDES.items() if k != "workspace_project_ids"},
        workspace_project_ids=["proj-docs"],
    )

    assert calls == []
    assert row["state"] == "queued"


@pytest.mark.parametrize("forwarded_folders", [["proj-not-on-a"], []], ids=["unknown", "cleared"])
async def test_control_turns_own_turn_keeps_the_chats_workspace_folders(workers, monkeypatch, forwarded_folders):
    """An idle chat on A with an extra folder: a message from B starts its own
    turn there. It runs with the folders A stored for the chat — never with an
    id B named, and never with none — and leaves A's stored set as it was."""
    from unittest.mock import patch

    from app.core import query_options as qo
    from app.core import turn_manager
    from app.core.workspace_folders import normalize_workspace_project_ids
    from app.db import turns as turns_db

    a, b = workers("a"), workers("b")
    served = _served_client(monkeypatch, a)
    monkeypatch.setattr(turn_manager, "_kick", lambda session_id: None)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with a.active():
        database.create_session(session_id="s-idle", profile_id="default", project_id=None,
                                title="On A", is_active=True)
        database.set_session_run_binding("s-idle", workspace_project_ids=["proj-docs"])
        engine.scan_all()
    converge([a, b])
    with a.active():
        store.touch_member(b.device_id, endpoints=[])
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        result = await control.submit_turn(
            a.device_id, "s-idle", prompt="next step", profile_id="default",
            overrides={"model": "opus", "fast": False, "workspace_project_ids": forwarded_folders})
    with a.active():
        row = turns_db.get_turn(result["turn_id"])
        assert "workspace_project_ids" not in (row["overrides"] or {})
        assert normalize_workspace_project_ids(
            database.get_session("s-idle")["workspace_project_ids"]) == ["proj-docs"]
        # The folders A's runner resolves for that turn are the chat's own.
        with patch.object(qo, "get_security_instructions", return_value=""), patch(
            "app.core.workspace_folders.workspace_directories", return_value=["/a/docs"],
        ) as resolve:
            options, _ = qo.build_options_from_profile(
                profile={"id": "default", "config": {"model": "opus"}},
                overrides=row["overrides"] or {}, session_id="s-idle")
    assert normalize_workspace_project_ids(resolve.call_args.args[0]) == ["proj-docs"]
    assert "/a/docs" in options.add_dirs


async def test_control_session_creation_validates_its_fields(workers, monkeypatch):
    """NET-24: api_user_id, hidden, permission_mode and branch are not taken on faith."""
    a, b = workers("a"), workers("b")
    served = _served_client(monkeypatch, a)
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with b.active():
        store.touch_member(a.device_id, endpoints=[served.base_url])
        base = {"id": "s-new", "profile_id": "default", "title": "Born on B", "api_user_id": "u-b",
                "hidden": "yes", "permission_mode": "acceptEdits"}
        for branch in ("../etc", "-x", "a b", "feature/..", "a//b", "refs/heads/x.lock", "a\tb"):
            with pytest.raises(control.ControlRefused):
                await control.create_session(a.device_id, {**base, "branch": branch}, None)
        with pytest.raises(control.ControlRefused):
            await control.create_session(a.device_id, {**base, "permission_mode": "plan-evil"}, None)
        result = await control.create_session(a.device_id, {**base, "branch": "fix/remote"}, None)
        assert result["session_id"] == "s-new"
        # Unknown actions are 404; a KeyError raised inside a handler is not masked as one.
        with pytest.raises(control.ControlRefused, match="Unknown control action"):
            await control.call(a.device_id, "nope", {})

        async def broken(body, from_device):
            raise KeyError("request_id")

        monkeypatch.setitem(control._HANDLERS, "broken", broken)
        with pytest.raises(control.ControlRefused, match="Missing field: request_id"):
            await control.call(a.device_id, "broken", {})
    with a.active():
        row = database.get_session("s-new")
        assert row["api_user_id"] is None
        assert row["hidden"] in (True, 1)
        assert row["permission_mode"] == "acceptEdits" and row["branch"] == "fix/remote"
        assert row["owner_device_id"] == a.device_id


def test_cleared_transcript_republishes_and_mirrors_replace_not_freeze(workers):
    """NET-07: clearing on the owner resets the catalog cursor; mirrors converge on the new transcript."""
    a, b = workers("a"), workers("b")
    with a.active():
        engine.create_network("Home", device_name="A")
    join(a, b)
    with a.active():
        database.create_session(session_id="s-clear", profile_id="default", project_id=None, title="Clear me",
                                is_active=True)
        events_db.append_events("s-clear", [
            {"type": "message.user", "payload": {"type": "message.user", "content": f"old {i}"}} for i in range(5)])
        engine.scan_all()
    converge([a, b])
    with b.active():
        assert [e["payload"]["content"] for e in events_db.get_events("s-clear", 0)] == [f"old {i}" for i in range(5)]
    with a.active():
        database.clear_session_conversation("s-clear")
        with store.get_db() as conn:
            assert store.catalog_cursor(conn.cursor(), "s-clear") == 0
        events_db.append_events("s-clear", [
            {"type": "message.user", "payload": {"type": "message.user", "content": "new 0"}},
            {"type": "message.assistant", "payload": {"type": "message.assistant", "content": "new 1", "kind": "text"}}])
        assert [e["seq"] for e in events_db.get_events("s-clear", 0)] == [1, 2]
        assert catalog.publish_events() > 0
    converge([a, b])
    with b.active():
        events = events_db.get_events("s-clear", 0)
        assert [(e["seq"], e["payload"]["content"]) for e in events] == [(1, "new 0"), (2, "new 1")]
        assert events_db.get_max_seq("s-clear") == 2
    # The next tail continues from the new counter on both sides.
    with a.active():
        events_db.append_events("s-clear", [{"type": "message.user", "payload": {"type": "message.user", "content": "new 2"}}])
        assert catalog.publish_events() == 1
    converge([a, b])
    with b.active():
        assert [e["payload"]["content"] for e in events_db.get_events("s-clear", 0)] == ["new 0", "new 1", "new 2"]
        assert events_db.get_max_seq("s-clear") == 3


def test_oversized_event_is_skipped_without_freezing_later_sessions(workers):
    """NET-12: one event over the envelope cap advances the cursor and the loop goes on."""
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        for sid in ("s-big", "s-after"):
            database.create_session(session_id=sid, profile_id="default", project_id=None, title=sid, is_active=True)
        events_db.append_events("s-big", [
            {"type": "message.user", "payload": {"type": "message.user", "content": "small"}},
            {"type": "message.assistant", "payload": {"type": "message.assistant", "content": "x" * (5 * 1024 * 1024), "kind": "text"}},
            {"type": "message.user", "payload": {"type": "message.user", "content": "after"}}])
        events_db.append_events("s-after", [{"type": "message.user", "payload": {"type": "message.user", "content": "later"}}])
        assert catalog.publish_events() == 3
        with store.get_db() as conn:
            assert store.catalog_cursor(conn.cursor(), "s-big") == 3
            assert store.catalog_cursor(conn.cursor(), "s-after") == 1
        published = sorted((o["record_id"], o["order_seq"]) for o in store.ops_since({}) if o["collection"] == "session_events")
        assert published == [("s-after|1", 1), ("s-big|1", 1), ("s-big|3", 3)]
        assert catalog.publish_events() == 0  # nothing left behind, nothing retried


def test_fork_context_uses_the_latest_events(workers):
    """NET-16: a long session forks with its recent turns, in order."""
    a = workers("a")
    with a.active():
        engine.create_network("Home", device_name="A")
        database.create_session(session_id="s-long", profile_id="default", project_id=None, title="Long", is_active=True)
        events_db.append_events("s-long", [
            {"type": "message.user", "payload": {"type": "message.user", "content": f"msg {i:03d}"}} for i in range(500)])
        text = catalog.transcript_text("s-long")
        lines = text.split("\n\n")
        assert len(lines) == 400
        assert lines[0] == "User: msg 100" and lines[-1] == "User: msg 499"
        assert "msg 099" not in text
        assert lines == sorted(lines)

async def test_existing_remote_session_attachments_reach_owner(workers, monkeypatch, tmp_path):
    """Independent DBs: stage/lift on viewer, authenticated transfer, owner materialization."""
    from app.core import turn_manager, upload_transfer
    from app.core.confined_files import upload
    import app.core.config as config
    from app.db import projects_v2, upload_blobs

    a, b = workers("upload-owner"), workers("upload-viewer")
    served = ServedBy(a, "http://a.local:8000")
    real_async = httpx.AsyncClient

    def async_client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", async_client)
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", tmp_path)
    with a.active():
        engine.create_network("Uploads")
    join(a, b)
    with a.active():
        project = projects_v2.upsert_project("https://github.com/example/uploads.git")
        database.create_session(session_id="upload-session", profile_id="default", title="Uploads",
                                project_id=None, project_v2_id=project["id"])
        catalog.publish_owned()
    converge([a, b])
    landed = []

    async def receive(session_id, source, **kwargs):
        blob_ids = kwargs["payload"]["upload_blob_ids"]
        assert upload_blobs.get_blob_data(blob_ids[0]) == b"worker bytes"
        owner_dir = tmp_path / "owner-checkout"
        owner_dir.mkdir()
        mapping = upload_transfer.materialize_blobs_for_turn(blob_ids, str(owner_dir))
        landed.append(upload_transfer.rewrite_prompt(kwargs["prompt"], mapping))
        return "turn-with-file"

    monkeypatch.setattr(turn_manager, "submit_async", receive)
    with b.active():
        row = dict(database.get_session("upload-session"))
        assert row["project_id"] is None  # no local checkout on viewer
        stage = upload_transfer.session_upload_dir(row["id"]).relative_to(tmp_path).as_posix()
        path = upload(tmp_path, stage, "notes.txt", b"worker bytes")
        ids = upload_transfer.lift_session_paths_to_blobs([path.as_posix()], row)
        store.touch_member(a.device_id, endpoints=[served.base_url])
        result = await control.submit_turn(a.device_id, row["id"], prompt=f"Read @{path.as_posix()}",
                                           payload={"upload_blob_ids": ids})
        assert result["turn_id"] == "turn-with-file"
        assert upload_blobs.get_blob_data(ids[0]) == b"worker bytes"  # independent sender DB
    assert (tmp_path / "owner-checkout" / "uploads" / "notes.txt").read_bytes() == b"worker bytes"
    assert landed == [f"Read @{tmp_path / 'owner-checkout' / 'uploads' / 'notes.txt'}"]


async def test_remote_turn_refuses_missing_upload_bytes_before_enqueue(workers, monkeypatch):
    from app.core import turn_manager
    from unittest.mock import AsyncMock
    a = workers("upload-validation")
    with a.active():
        engine.create_network("Uploads")
        database.create_session(session_id="upload-session", profile_id="default", title="Uploads")
        submit = AsyncMock()
        monkeypatch.setattr(turn_manager, "submit_async", submit)
        with pytest.raises(ValueError, match="Invalid upload transfer"):
            await control.handle("turns", {"session_id": "upload-session", "source": "user", "prompt": "file",
                                           "payload": {"upload_blob_ids": ["missing"]}}, from_device="peer")
        submit.assert_not_awaited()


@pytest.mark.parametrize("source", [None, "", 7])
async def test_a_forwarded_turn_without_a_source_is_refused_not_read_as_the_owner(workers, monkeypatch, source):
    # ``submit_turn`` always names the source. A body without one must not
    # be admitted as "user" (a turn the owner typed, which the personal
    # Google sign-in guard lets through).
    from app.core import turn_manager
    from unittest.mock import AsyncMock
    a = workers("source-required")
    with a.active():
        engine.create_network("Sources")
        database.create_session(session_id="source-session", profile_id="default", title="Sources")
        submit = AsyncMock()
        monkeypatch.setattr(turn_manager, "submit_async", submit)
        body = {"session_id": "source-session", "prompt": "hello"}
        if source is not None:
            body["source"] = source
        with pytest.raises(ValueError, match="source is required"):
            await control.handle("turns", body, from_device="peer")
        submit.assert_not_awaited()
