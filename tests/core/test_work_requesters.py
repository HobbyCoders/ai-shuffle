"""Every place that queues, starts or reports work says whose request it goes on with.

In an API key's chat a turn, timer, watch, move or worker is the key's or the
owner's (``api_user_scope``). A place that queues one and is not listed here fails
the test: decide where it reads the requester, from the exact turn or receipt that
caused the work, and list it.

This reads the source, so it finds inserts into the tables of ``_SQL`` and calls by
the names below. It does not see an UPDATE that rewrites a queued row, a call through
``getattr``, or whether a listed check is right: the tests of the behaviour do that.
"""
from __future__ import annotations

import ast
import re
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SENDER = "the authenticated sender is on the payload"
RECORDED = "carries the requester of the turn, card or receipt it goes on with"
COPIED = "moves or repeats a row with the payload it already has"
OWNERS = "only the owner's own chats and automations get here"
RECEIPT = "a settled record or a notice, never runnable work"
SHARED = "a shared insert: its callers are listed"

TURNS = {
    "app/api/chat_ws_handler.py::_handle_query": SENDER,
    "app/api/chat_ws_handler.py::_handle_queue_message": SENDER,
    "app/api/query.py::conversation": SENDER,
    "app/api/sessions.py::resume_session": SENDER,
    "app/api/sessions_worktree.py::_create_remote_branch_session": SENDER,
    "app/api/sessions_worktree.py::_create_v2_branch_session": SENDER,
    "app/core/connectors/manager.py::_handle_incoming_message": SENDER,
    "app/core/voice_bridge.py::_tool_message_agent": SENDER,
    "app/core/voice_remote.py::submit": SENDER,
    "app/core/voice_stream.py::delegate_to_selected_model": SENDER,
    "app/db/interactions.py::answer_question_and_enqueue": SENDER,
    "app/core/limit_resume.py::_resume_chat": RECORDED,
    "app/core/owner_confirm.py::_wake": RECORDED,
    "app/core/pr_watch.py::_wake": RECORDED,
    "app/core/provider_agent.py::_dispatch_worker": RECORDED,
    "app/core/session_handoff.py::_send_resume": RECORDED,
    "app/core/session_orchestration.py::_queue": RECORDED,
    "app/core/startup_reconcile.py::_check_in": RECORDED,
    "app/core/turn_scheduler.py::_maybe_auto_continue": RECORDED,
    "app/core/turn_scheduler.py::_on_agent_message_locked": RECORDED,
    "app/core/turn_scheduler.py::_on_task_terminal_locked": RECORDED,
    "app/core/turn_scheduler.py::on_tasks_interrupted_by_restart": RECORDED,
    "app/core/turn_scheduler.py::promote_held_peer_messages": RECORDED,
    "app/core/wakeup_service.py::_fire": RECORDED,
    "app/db/turns.py::retry_pair_compaction": RECORDED,
    "app/core/loop_guard.py::confirm_held": COPIED,
    "app/core/session_handoff.py::_deliver_active": COPIED,
    "app/core/session_handoff.py::_submit_here": COPIED,
    "app/core/session_runtime.py::_requeue_stranded_steers": COPIED,
    "app/core/turn_scheduler.py::_maybe_recover_failed_wake": COPIED,
    "app/core/turn_scheduler.py::on_task_notification_stranded": COPIED,
    "app/network/control.py::_submit_forwarded_turn": COPIED,
    "app/core/agent_chat.py::_submit": OWNERS,
    "app/core/automation_manager.py::_run_prompt_as_session": OWNERS,
    "app/core/duty_runs.py::deliver": OWNERS,
    "app/core/remote_task.py::prepare_task_start": OWNERS,
    "app/core/session_orchestration.py::accept_remote_message": OWNERS,
    "app/core/session_orchestration.py::accept_remote_start": OWNERS,
    "app/core/task_handoff.py::_start": OWNERS,
    "app/core/watch_delivery.py::handle": OWNERS,
    "app/core/watch_manager.py::_deliver_claimed": OWNERS,
    "app/core/session_orchestration.py::_owe_forward": RECEIPT,
    "app/core/session_orchestration.py::_reserve_remote_message": RECEIPT,
    "app/db/database.py::_run_column_migrations": RECEIPT,
    "app/db/sessions.py::record_deleted_chat": RECEIPT,
    "app/db/turns.py::record_adhoc_turn": RECEIPT,
    "app/core/turn_manager.py::_submit_blocking": SHARED,
    "app/core/turn_scheduler.py::_enqueue": SHARED,
    "app/core/turn_scheduler.py::_enqueue_context_wake": SHARED,
    "app/db/turns.py::enqueue_turn": SHARED,
}
# These also name ``owner_asked``, in the call or in the row they pass on.
TIMERS = {
    "app/core/limit_resume.py::_fire": RECORDED,
    "app/core/limit_resume.py::_on_limit_stop": RECORDED,
    "app/core/session_handoff.py::request": RECORDED,
    "app/core/session_handoff.py::resume_queued": COPIED,
    "app/core/wakeup_service.py::_rearm_after_failed_submit": COPIED,
    "app/mcp/builtin_tools.py::schedule_wakeup": RECORDED,
    "app/network/handoff.py::_publish_wake": COPIED,
    "app/network/handoff.py::install_wakes": COPIED,
    "app/core/wakeup_service.py::schedule": SHARED,
    "app/db/session_moves.py::save": SHARED,
    "app/db/wakeups.py::create_wakeup": SHARED,
}
ROWS = {
    # The row each inserts comes from the function named, which records it.
    "app/db/generation_jobs.py::claim_delivery": "app/core/generation_jobs.py::_deliver_once",
    "app/db/session_moves.py::take_ended": "app/core/session_handoff.py::_notice_wake",
}
OTHER = {
    # Each held message's id says who asked (``turn_scheduler._held_entry``).
    "app/core/turn_scheduler.py::_hold_peer_message": COPIED,
    "app/core/turn_scheduler.py::_move_progress_rows": RECORDED,
    "app/core/wakeup_service.py::hold_peer_messages": SHARED,
    "app/core/wakeup_service.py::restore_held_peer_messages": COPIED,
    "app/db/wakeups.py::merge_session_wakeup": SHARED,
    "app/db/pr_watches.py::create": OWNERS,
    "app/db/watches.py::create": OWNERS,
    "app/db/watch_migration.py::migrate": OWNERS,
    "app/network/handoff.py::_stage_wakes": COPIED,
    "app/db/background_tasks.py::upsert_background_tasks": RECORDED,
    # What asked for it is in ``spec`` (``generation_jobs._new_row``).
    "app/db/generation_jobs.py::create": RECORDED,
    "app/db/profiles.py::retire_builtin_subagent": RECEIPT,
    "app/core/session_handoff.py::queue_move": OWNERS,
}

# Workers. A Swarm's own dispatch says; the Task tool names nobody, so the turn
# running does (``task_dispatch._dispatch_task_tool``, the one place that decides).
WORKERS = {
    "app/core/swarm.py::handler": "requester=requester",
    "app/core/voice_bridge.py::_tool_dispatch_agent": "for_owner=",
    "app/core/task_dispatch.py::_dispatch_task_tool": "owner_asks(caller_session_id",
    "app/core/task_dispatch.py::dispatch_task_tool": "**kwargs",
    "app/core/provider_agent.py::dispatch_worker": "**kwargs",
    "app/core/remote_task.py::dispatch_remote": "**kwargs",
    "app/core/task_dispatch.py::_dispatch": "swarm_requester",
    "app/mcp/builtin_tools.py::task_tool": "caller_session_id=",
}

# Reports of finished work. Each names the exact turn it answers, says who asked, or
# reports a task, whose row has said so since it started (``start_task``).
NAMES_TURN = '"agent_message_turn_id"'
TASK_ROW = '"task_id"'
REPORTS = {
    "app/core/agent_messaging.py::_finish_displaced_continuations": NAMES_TURN,
    "app/core/agent_messaging.py::finish_message_resume": NAMES_TURN,
    "app/core/remote_task.py::_finish_never_started": NAMES_TURN,
    "app/core/remote_task.py::handle_task_report": NAMES_TURN,
    "app/core/remote_task.py::notice_offline": NAMES_TURN,
    "app/core/session_orchestration.py::_admit_here": "home, frame",  # from ``build_started_report``
    "app/core/vault_access.py::deliver_outcome": "outcome_frame(",
    "app/api/chat_ws_handler.py::_surface_terminal_notification": TASK_ROW,
    "app/core/limit_resume.py::_resume_worker": TASK_ROW,
    "app/core/monitor_spawn.py::_on_exit": TASK_ROW,
    "app/core/provider_agent.py::_notify_caller_terminal": TASK_ROW,
    "app/core/startup_reconcile.py::_announce_interrupted_tasks": TASK_ROW,
    "app/core/startup_reconcile.py::_check_in": TASK_ROW,
    "app/core/startup_reconcile.py::_force_stalled_park": TASK_ROW,
    "app/core/swarm.py::finished": "task_id=key",
    "app/core/swarm.py::_report_member": TASK_ROW,
    "app/core/turn_scheduler.py::_on_task_terminal_locked": "mark_frames",
    "app/core/turn_scheduler.py::on_tasks_interrupted_by_restart": "mark_frames",
}
# Where a report handed on above gets it.
REPORT_FRAMES = {
    "app/core/session_orchestration.py::build_started_report": NAMES_TURN,
    "app/core/vault_access.py::outcome_frame": "OWNER_ASKED_KEY",
}

_REPORT_CALLS = {"on_task_terminal", "on_started_session_terminal", "on_remote_task_terminal",
                 "on_swarm_member_terminal", "on_access_outcome", "on_tasks_interrupted_by_restart", "mark_frames"}
_TASK_CALLS = {"start_task", "resume_task"}
# Reads that find some turn of a chat, not the one that asked.
_GUESSES = {"get_latest_turn", "get_latest_started_turn", "_latest_context_turn", "current_input_order",
            "task_turn_order", "_queued_turn_order"}
_TURN_CALLS = {"submit_async", "submit_turn", "enqueue_turn", "_enqueue", "_enqueue_context_wake"}
_TIMER_CALLS = {"create_wakeup", "merge_session_wakeup", "hold_merge_kwargs", "hold_peer_messages", "PendingHandoff"}
_WORKER_CALLS = {"dispatch_task_tool", "_dispatch_task_tool", "dispatch_worker", "_dispatch_worker",
                 "dispatch_remote", "_dispatch_remote", "coordinator.start"}
_DOTTED = {"turn_manager.submit", "wakeup_service.schedule"}
_SQL = re.compile(r"INSERT INTO (turns|pending_wakeups|handoff_wakes|pr_watches|watches|session_moves|generation_jobs|background_tasks)\b")
# Reads of a chat's latest turn. One that takes an agent, a model or settings from it
# takes them from a turn of the same requester (``turn_scheduler.requester_context``).
CONTEXT = "requester_context"
STATE = "reads whether and how the turn ended, or what a watch may do, and takes no setting"
WORKER = "a worker has one requester, so its last turn is that one's"
OWN_CHAT = "the model of the owner's own chat; in a key's chat follow_up_run says"
STORED = "a stored note names an agent; its delivery takes the agent from requester_context"
LATEST = {
    "app/core/agent_messaging.py::_key_refusal": CONTEXT,
    "app/core/generation_jobs.py::_deliver_once": OWN_CHAT,
    "app/core/owner_confirm.py::_wake": CONTEXT,
    "app/core/provider_agent.py::_caller_overrides": CONTEXT,
    "app/core/session_handoff.py::_notice_wake": CONTEXT,
    "app/core/session_handoff.py::notice_payload": CONTEXT,
    "app/core/session_orchestration.py::_context": CONTEXT,
    "app/core/session_orchestration.py::_queue": CONTEXT,
    "app/core/turn_scheduler.py::follow_up_run": CONTEXT,
    "app/core/turn_scheduler.py::_enqueue_context_wake": CONTEXT,
    "app/core/turn_scheduler.py::armed_run": CONTEXT,
    "app/core/turn_scheduler.py::requester_context": CONTEXT,
    "app/core/user_question_handler.py::_answer_nonblocking": CONTEXT,
    "app/api/sessions_permissions.py::apply_permission_mode": WORKER,
    "app/core/provider_agent.py::_caller_permission_mode": WORKER,
    "app/core/turn_manager.py::_active_worker_turn": WORKER,
    "app/core/voice_bridge.py::_latest_binding": WORKER,
    "app/core/turn_scheduler.py::_hold_peer_message": STORED,
    "app/core/turn_scheduler.py::_move_progress_rows": STORED,
    "app/core/turn_scheduler.py::_restore_held_peer_messages": STORED,
    "app/api/voice.py::_check_attachable_conversation": STATE,
    "app/core/agent_messaging.py::_continuation_has_followup": STATE,
    "app/core/agent_messaging.py::_settle_delivered_continuation": STATE,
    "app/core/agent_messaging.py::finish_message_resume": STATE,
    "app/core/agent_messaging.py::resume_unavailable": STATE,
    "app/core/composer_suggestions.py::_eligible_durable": STATE,
    "app/core/desktop_lifecycle.py::busy_work": STATE,
    "app/core/loop_guard.py::session_origin": STATE,
    "app/core/owner_services.py::session_stopped": STATE,
    "app/core/provider_agent.py::_lost_monitor_wakes": STATE,
    "app/core/provider_agent.py::_worker_still_working": STATE,
    "app/core/provider_agent.py::proactive_caller": STATE,
    "app/core/remote_task.py::_settled_outcome": STATE,
    "app/core/task_dispatch.py::_remote_dispatch_owner_refusal": STATE,
    "app/core/turn_finalize.py::settle_stopped_monitor_parks": STATE,
    "app/core/vault_access.py::_add_subagents": STATE,
    "app/core/voice_status.py::work_status": STATE,
}
_LATEST_READS = {"get_latest_turn", "get_latest_started_turn", "get_latest_run_turn", "_latest_context_turn",
                 CONTEXT}
# Other queues with a method of the same name.
_OTHER_QUEUES = {"app/core/connectors/lifecycle_relay.py", "app/core/global_events.py",
                 "app/core/transcript_views/manager.py"}

# Where a follow-up queued, or a timer set or moved, gets its agent and settings: all of
# them from one turn of its requester, or with the row it repeats.
FROM_CONTEXT = "requester_context("
FROM_RUN = "follow_up_run"
FROM_ROW = "overrides"  # A row passed on whole, its settings among the rest.
FROM_WAKE = "_enqueue_context_wake("
RUNS = {
    "app/core/limit_resume.py::_resume_chat": "run_settings, row)",
    "app/core/wakeup_service.py::_fire": "run_settings, row)",
    "app/core/owner_confirm.py::_wake": FROM_RUN,
    "app/core/pr_watch.py::_wake": FROM_RUN,
    "app/core/session_handoff.py::_resume_turn": FROM_RUN,
    "app/core/session_handoff.py::_send_resume": "**resume",
    "app/core/session_orchestration.py::_queue": FROM_CONTEXT,
    "app/core/turn_scheduler.py::_enqueue_context_wake": "requester_context, ",
    "app/core/startup_reconcile.py::_check_in": FROM_WAKE,
    "app/core/turn_scheduler.py::_on_agent_message_locked": FROM_WAKE,
    "app/core/turn_scheduler.py::_on_task_terminal_locked": FROM_WAKE,
    "app/core/turn_scheduler.py::on_tasks_interrupted_by_restart": FROM_WAKE,
    "app/core/turn_scheduler.py::promote_held_peer_messages": FROM_WAKE,
    "app/core/provider_agent.py::_dispatch_worker": FROM_ROW,
    "app/core/turn_scheduler.py::_maybe_auto_continue": FROM_ROW,
    "app/db/turns.py::retry_pair_compaction": FROM_ROW,
    # Timers.
    "app/mcp/builtin_tools.py::schedule_wakeup": "armed_run",
    "app/core/turn_scheduler.py::armed_run": FROM_CONTEXT,
    "app/core/limit_resume.py::_on_limit_stop": FROM_RUN,
    "app/core/generation_jobs.py::_deliver_once": FROM_RUN,
    "app/core/session_handoff.py::_notice_wake": FROM_RUN,
    "app/network/handoff.py::_resume_wake": FROM_ROW,
    "app/core/limit_resume.py::_fire": FROM_ROW,
    "app/core/wakeup_service.py::_rearm_after_failed_submit": FROM_ROW,
    "app/core/wakeup_service.py::schedule": FROM_ROW,
    "app/db/wakeups.py::create_wakeup": FROM_ROW,
    "app/network/handoff.py::_publish_wake": FROM_ROW,
    "app/network/handoff.py::install_wakes": FROM_ROW,
}

# Everything handed to an engine whose turn is running.
GATE = "text joins only a turn of its own requester"
REFUSAL = "a decision on a card, refused before this unless its requester's or the owner's (key_answer_refusal)"
OWN = "the turn's own start, or what its own work or its own card came to"
SETTING = "a setting or an interrupt, no text"
JOINS = {
    "app/core/agent_messaging.py::deliver_message": (GATE, "joins_live_turn"),
    "app/core/session_runtime.py::_steer_pending_locked": (GATE, "_steer_refusal("),
    "app/core/session_runtime.py::steer_task_notification": (GATE, "_reports_to_this_turn"),
    "app/core/provider/harness_adapter.py::steer": (GATE, "Steer("),
    "app/core/provider/harness_adapter.py::steer_peer": (GATE, "AgentMessage("),
    "app/core/provider/harness_adapter.py::_submit_question_answer": (REFUSAL, "RespondQuestion("),
    "app/core/provider/harness_adapter.py::respond_to_permission": (REFUSAL, "RespondPermission("),
    "app/core/provider/harness_adapter.py::prepare_background_completions": (OWN, "BackgroundTaskFinished("),
    "app/core/provider/harness_adapter.py::reconcile_user_questions": (OWN, "RespondQuestion("),
    "app/core/provider/harness_adapter.py::_submit_turn": (OWN, "submit(op)"),
}


def _functions(tree):
    """``(name, node, its own nodes)`` of every function, without nested functions' bodies."""
    def own(node):
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield child
                yield from own(child)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node, list(own(node))


def _inserts(node):
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(_SQL.search(node.value))
    if not isinstance(node, ast.Call):
        return False
    names = {getattr(value, "attr", getattr(value, "id", "")) for value in (node.func, *node.args)}
    return bool(names & (_TURN_CALLS | _TIMER_CALLS)) or ast.unparse(node.func) in _DOTTED


def _starts_worker(node):
    if not isinstance(node, ast.Call):
        return False
    names = {ast.unparse(value).removeprefix("provider_agent.").removeprefix("task_dispatch.").removeprefix(
        "remote_task.") for value in (node.func, *node.args) if isinstance(value, (ast.Name, ast.Attribute))}
    return bool(names & _WORKER_CALLS)


@cache
def _places():
    """``{place: (its function, its own nodes)}`` of the app."""
    places = {}
    for path in sorted((ROOT / "app").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if name not in _OTHER_QUEUES:
            for function, node, nodes in _functions(ast.parse(path.read_text(encoding="utf-8"))):
                places.setdefault(f"{name}::{function}", []).append((node, nodes))
    return places


def _scan(matches):
    return {place for place, functions in _places().items()
            if any(matches(child) for _, nodes in functions for child in nodes)}


def _body(place):
    return "\n".join(ast.unparse(node) for node, _ in _places()[place])


def test_every_place_that_queues_work_says_whose_it_is():
    found = _scan(_inserts)
    listed = {**TURNS, **TIMERS, **ROWS, **OTHER}
    assert found - set(listed) == set(), "queues work without saying whose request it goes on with"
    assert set(listed) - found == set(), "listed, but queues nothing any more"
    for place in [*TIMERS, *ROWS.values()]:
        assert re.search("owner_asked|armed_run", _body(place).lower()), f"{place} does not record who asked"


def test_every_place_that_starts_a_worker_says_whose_it_is():
    found = _scan(_starts_worker)
    assert found == set(WORKERS)
    for place, names in WORKERS.items():
        assert names in _body(place), f"{place} does not say who asked"


def _called(node):
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def test_every_task_records_who_asked_when_it_starts():
    """Its report reads that record, whatever ran in the chat since."""
    calls = [(place, node) for place, functions in _places().items() for _, nodes in functions for node in nodes
             if isinstance(node, ast.Call) and _called(node) in _TASK_CALLS]
    assert len(calls) >= 9
    assert [place for place, node in calls if "owner_asked" not in {word.arg for word in node.keywords}] == []


def test_every_report_of_finished_work_finds_who_asked():
    def reports(node):
        return isinstance(node, ast.Call) and bool(_REPORT_CALLS & {
            getattr(value, "attr", getattr(value, "id", "")) for value in (node.func, *node.args)})

    found = _scan(reports)
    assert found == set(REPORTS)
    for place, names in {**REPORTS, **REPORT_FRAMES}.items():
        assert names in _body(place).replace("'", '"'), f"{place} does not lead to who asked"


def test_nobody_is_taken_for_the_requester_because_their_turn_was_the_latest():
    import inspect

    from app.core import api_user_scope

    source = ast.parse(inspect.getsource(api_user_scope))
    assert {_called(node) for node in ast.walk(source) if isinstance(node, ast.Call)} & _GUESSES == set()
    for place, functions in _places().items():
        for _, nodes in functions:
            for node in nodes:
                if isinstance(node, ast.Call) and _called(node) in {"follow_up", "requester_of", "owner_asked"}:
                    inner = {_called(child) for child in ast.walk(node) if isinstance(child, ast.Call)}
                    assert not inner & _GUESSES, f"{place} takes some turn of the chat for the one that asked"


def test_what_a_follow_up_takes_from_an_earlier_turn_is_its_requesters():
    """A place that reads the latest turn and is not listed fails: decide what it takes from it."""
    found = _scan(lambda node: getattr(node, "attr", getattr(node, "id", "")) in _LATEST_READS)
    assert found == set(LATEST)
    for place, reads in LATEST.items():
        assert reads != CONTEXT or CONTEXT in _body(place), place


def test_no_follow_up_takes_the_agent_of_the_chat_itself():
    """``turn_scheduler.follow_up_run`` says which agent it runs as. The rest only name the agent."""
    def named(node):
        if isinstance(node, ast.Dict):
            return [value for key, value in zip(node.keys, node.values) if getattr(key, "value", "") == "profile_id"]
        return [word.value for word in getattr(node, "keywords", []) if word.arg == "profile_id"]

    assert _scan(lambda node: any(ast.unparse(value) == "session.get('profile_id')" for value in named(node))) == {
        "app/core/turn_scheduler.py::follow_up_run", "app/api/sessions.py::get_live_session",
        "app/api/sessions_export.py::_session_export_metadata", "app/core/lifecycle_events.py::_payload",
        "app/core/provider_capability.py::session_refusal"}


def test_no_context_says_who_asked():
    """What a turn, timer or worker inherits from the code that started it is not who asked."""
    for name in ("app/core/api_user_scope.py", "app/core/away_mode.py", "app/core/provider/session_admission.py"):
        for function, _, nodes in _functions(ast.parse((ROOT / name).read_text(encoding="utf-8"))):
            assert "current_launch" not in {getattr(node, "id", "") for node in nodes}, function
    assert "current_launch" not in _body("app/core/task_dispatch.py::_dispatch_task_tool")
    assert "context=contextvars.Context()" in _body("app/core/turn_scheduler.py::kick")


def test_every_follow_up_takes_all_its_settings_from_one_place():
    """Every place above that queues, sets or moves one, and each gets them where it says."""
    made = {place for place, how in {**TURNS, **TIMERS}.items() if how == RECORDED} | set(ROWS.values())
    assert made - set(RUNS) - {"app/core/session_handoff.py::request"} == set()  # A move's own work: ``_send_resume``.
    for place, names in RUNS.items():
        assert names in _body(place), f"{place} does not take the settings of its requester's turn"
    # A worker's turns are all its one requester's: at admission, in the insert and at the start.
    for place in ("app/core/turn_manager.py::_submit_blocking", "app/db/turns.py::enqueue_turn",
                  "app/core/session_runtime.py::_resolve_principal"):
        assert "worker_payload(" in _body(place), place
    # The one insert of a timer, and the one of a moved timer, store all of them.
    for place in ("app/db/wakeups.py::create_wakeup", "app/network/handoff.py::_publish_wake"):
        assert "owner_asked, overrides" in _body(place).replace("owner_asked,overrides", "owner_asked, overrides")


def test_everything_that_reaches_a_running_turn_is_checked_against_its_requester():
    """A new place that hands an engine text or an answer fails: hold it to the same rule."""
    def joins(node):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            return False
        target = ast.unparse(node.func.value)
        if node.func.attr in {"steer", "steer_peer", "respond_to_permission"}:
            return target.endswith("adapter")
        return node.func.attr == "submit" and target.endswith("engine")

    found = {place for place in _scan(joins)
             if not re.fullmatch(r"(?s).*engine\.submit\((Interrupt|SetModel|SetPermissionMode)\(.*", _body(place))
             or place in JOINS}
    assert found == set(JOINS)
    for place, (_, names) in JOINS.items():
        assert names in _body(place), f"{place}: {names}"
    assert "_same_requester(" in _body("app/core/session_runtime.py::_steer_refusal")
    assert "_same_requester(" in _body("app/core/session_runtime.py::joins_live_turn")
