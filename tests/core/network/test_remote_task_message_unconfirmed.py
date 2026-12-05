"""A message to a Task on another worker whose answer was lost is never named as not delivered.

Two in-process workers over the real signed control endpoint (``network``):
ServerWorker runs the child, Windows runs the parent chat. The target's
``task-message`` answers are replaced per request: ``lost`` (applied there,
the answer is an HTTP 502), ``502`` (never reached the handler), ``403`` (a
proxy's refusal, never reached the handler), ``empty`` (an intermediary's
HTTP 200 with no receipt, never reached the handler) or ``down``
(connection refused, until the plan is cleared).
"""
import httpx
import pytest

from app.core import agent_messaging, remote_task
from app.core.task_registry import task_registry
from app.db import remote_tasks, turns
from app.db.base import get_db
from tests.core.network.test_remote_task_control import (  # noqa: F401 — fixtures
    UNRAID_URL, WINDOWS_URL, kicks, network, started_child, wakes,
)
from tests.core.network.test_remote_task_messaging import (  # noqa: F401 — fixtures
    MESSAGE_PATH, _clean_tracking, call, deliver, finish_turn, finish_wake, message_turns, send,
)

TEXT = "Also check the logs."
QUEUED = "Queued for Default on ServerWorker"


def answers(router, monkeypatch, base, *plan):
    """Replace the next ``task-message`` answers of ``base`` (see the module doc)."""
    plan = list(plan)
    served = router.served[base]
    real = served.handler

    def handler(request):
        if str(request.url).split("?")[0].endswith(MESSAGE_PATH[1]) and plan:
            if plan[0] == "down":
                raise httpx.ConnectError("connection refused", request=request)
            verdict = plan.pop(0)
            if verdict == "lost":
                assert real(request).status_code == 200
                return httpx.Response(502, json={"detail": "Bad gateway"})
            if verdict == "502":
                return httpx.Response(502, json={"detail": "Bad gateway"})
            if verdict == "403":
                return httpx.Response(403, json={"detail": "Blocked by the proxy"})
            if verdict == "empty":
                return httpx.Response(200, json={})
        return real(request)
    monkeypatch.setattr(served, "handler", handler)
    return plan


def on(worker, session_id):
    with worker.active():
        return [turn["prompt"] for turn in message_turns(session_id)]


def unconfirmed(outcome):
    assert outcome.is_error, outcome.text
    assert outcome.text.startswith("Could not confirm delivery to "), outcome.text
    assert "not delivered" not in outcome.text and "cannot be reached" not in outcome.text
    return outcome.text


def test_a_lost_answer_then_an_unreachable_retry_is_unconfirmed_not_undelivered(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    plan = answers(router, monkeypatch, UNRAID_URL, "lost", "down")
    unconfirmed(send(b, child, TEXT))
    assert len(on(a, child)) == 1
    plan.clear()
    again = send(b, child, TEXT)
    assert not again.is_error and again.text.startswith(QUEUED) and "already arrived" in again.text
    assert len(on(a, child)) == 1


def test_resending_an_unconfirmed_message_delivers_it_once(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    text = unconfirmed(send(b, child, TEXT))
    assert "send the same message again" in text
    again = send(b, child, TEXT)
    assert not again.is_error and again.text.startswith(QUEUED) and "already arrived" in again.text
    assert len(on(a, child)) == 1
    # Known now: the same text later is a new message.
    assert send(b, child, TEXT).text == QUEUED
    assert len(on(a, child)) == 2


def test_an_unconfirmed_message_that_never_arrived_is_delivered_by_the_resend(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "502", "502")
    unconfirmed(send(b, child, TEXT))
    assert on(a, child) == []
    assert send(b, child, TEXT).text == QUEUED
    assert len(on(a, child)) == 1


def test_the_same_text_after_a_confirmed_send_is_a_new_message(workers, monkeypatch, kicks):
    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    assert send(b, child, TEXT).text == QUEUED
    assert send(b, child, TEXT).text == QUEUED
    assert len(on(a, child)) == 2


def test_a_resend_that_cannot_reach_the_worker_stays_unconfirmed(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    router.down.add(UNRAID_URL)
    # Nothing left this time, but the first send may be there.
    unconfirmed(send(b, child, TEXT))
    router.down.discard(UNRAID_URL)
    assert "already arrived" in send(b, child, TEXT).text
    assert len(on(a, child)) == 1


def test_another_message_meanwhile_keeps_both_once(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    assert send(b, child, "And the disk.").text == QUEUED
    assert "already arrived" in send(b, child, TEXT).text
    prompts = on(a, child)
    assert len(prompts) == 2 and sum(TEXT in prompt for prompt in prompts) == 1


def test_after_the_offline_notice_a_lost_answer_is_still_unconfirmed(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    with b.active(), get_db() as conn:
        conn.cursor().execute("UPDATE remote_tasks SET offline_notice_at=%s, unreachable_since=%s "
                              "WHERE worker_session_id=%s",
                              ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", child))
    answers(router, monkeypatch, UNRAID_URL, "lost", "down")
    unconfirmed(send(b, child, TEXT))
    assert len(on(a, child)) == 1


def test_a_child_resending_an_unconfirmed_message_to_main_delivers_it_once(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, WINDOWS_URL, "lost", "lost")
    unconfirmed(send(a, "main", "Found a second disk; scan it too?", sender=child))
    again = send(a, "main", "Found a second disk; scan it too?", sender=child)
    assert not again.is_error and again.text.startswith("Queued for main on Windows")
    assert "already arrived" in again.text
    assert len(on(b, "caller")) == 1


def test_the_record_of_an_unconfirmed_message_is_kept_until_it_is_known(workers, monkeypatch, kicks):
    """Durable, so a restart of the sender between the two sends still reuses the id."""
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    key = remote_task._message_key(child, "caller", remote_task.TO_CHILD, TEXT, kind=None, urgent=False)
    with b.active():
        message_id = remote_tasks.unconfirmed_message_id(*key)
    assert message_id
    with a.active():
        assert remote_tasks.message_answer(message_id)["answer"]["status"] == agent_messaging.QUEUED
    send(b, child, TEXT)
    with b.active():
        assert remote_tasks.unconfirmed_message_id(*key) is None


def test_a_resend_after_the_worker_was_away_for_days_is_still_delivered_once(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    plan = answers(router, monkeypatch, UNRAID_URL, "lost", "down")
    unconfirmed(send(b, child, TEXT))
    with b.active(), get_db() as conn:
        conn.cursor().execute("UPDATE remote_task_unconfirmed_messages SET created_at=%s", (1.0,))
    plan.clear()
    again = send(b, child, TEXT)
    assert not again.is_error and "already arrived" in again.text
    assert len(on(a, child)) == 1


def test_a_refused_retry_after_a_lost_answer_is_unconfirmed(workers, monkeypatch, kicks):
    """A proxy's own 4xx comes before the receiver's repeat check: it shows nothing."""
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "403")
    text = unconfirmed(send(b, child, TEXT))
    assert "A retry was refused" in text
    assert "already arrived" in send(b, child, TEXT).text
    assert len(on(a, child)) == 1


def test_a_refused_resend_of_an_unconfirmed_message_stays_unconfirmed(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    plan = answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    plan.append("403")
    text = unconfirmed(send(b, child, TEXT))
    assert "this send was refused" in text and "earlier send of this message may have arrived" in text
    assert "already arrived" in send(b, child, TEXT).text
    assert len(on(a, child)) == 1


def test_a_resend_this_worker_refuses_for_a_missing_capability_stays_unconfirmed(workers, monkeypatch, kicks):
    """The sender's own provider-capability refusal also comes before any repeat check."""
    from app.core import provider_capability

    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    gap = ["ServerWorker no longer offers the provider this chat uses"]
    real = provider_capability.session_refusal
    monkeypatch.setattr(provider_capability, "session_refusal",
                        lambda *args, **kwargs: gap[0] if gap else real(*args, **kwargs))
    text = unconfirmed(send(b, child, TEXT))
    assert "this send was refused (ServerWorker no longer offers" in text
    assert "earlier send of this message may have arrived" in text
    gap.clear()
    assert "already arrived" in send(b, child, TEXT).text
    assert len(on(a, child)) == 1


def test_a_capability_refusal_of_a_new_message_is_still_not_delivered(workers, monkeypatch, kicks):
    from app.core import provider_capability

    a, b, _ = network(workers, monkeypatch)
    child = started_child(a, b)
    monkeypatch.setattr(provider_capability, "session_refusal",
                        lambda *args, **kwargs: "ServerWorker no longer offers the provider this chat uses")
    outcome = send(b, child, TEXT)
    assert outcome.is_error and "The message was not delivered" in outcome.text, outcome.text
    assert on(a, child) == []


def test_the_same_words_as_an_alert_after_an_unconfirmed_progress_note_are_a_new_message(
        workers, monkeypatch, kicks):
    """A receiver answers a repeated id from the first send: a held progress
    note must not stand in for an alert meant to wake the child."""
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    text = unconfirmed(send(b, child, TEXT, kind="progress"))
    assert "with the same kind and urgency" in text
    alert = send(b, child, TEXT)
    assert not alert.is_error and "already arrived" not in alert.text, alert.text
    again = send(b, child, TEXT, kind="progress")
    assert not again.is_error and "already arrived" in again.text, again.text


def test_a_spending_limit_refusal_while_an_earlier_send_is_unconfirmed_says_so(workers, monkeypatch, kicks):
    from app.core import spending_limits

    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    limit = ["the assistant reached its daily spending limit"]
    monkeypatch.setattr(spending_limits, "message_refusal", lambda worker_id: limit[0] if limit else None)
    outcome = send(b, child, TEXT)
    assert outcome.is_error and "daily spending limit" in outcome.text
    assert "earlier send of this message is unconfirmed and may have arrived" in outcome.text
    # A different message has no earlier send: a plain refusal.
    other = send(b, child, "And the disk.")
    assert other.is_error and "may have arrived" not in other.text
    limit.clear()
    assert "already arrived" in send(b, child, TEXT).text
    assert len(on(a, child)) == 1


def test_a_stop_refusal_while_an_earlier_send_is_unconfirmed_says_so(workers, monkeypatch, kicks):
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    with b.active(), get_db() as conn:
        conn.cursor().execute("UPDATE remote_tasks SET stop_requested_at=%s WHERE worker_session_id=%s",
                              ("2026-01-01T00:00:00+00:00", child))
    outcome = send(b, child, TEXT)
    assert outcome.is_error and "it was stopped" in outcome.text
    assert "earlier send of this message is unconfirmed and may have arrived" in outcome.text


def test_an_answer_that_is_no_receipt_keeps_the_unconfirmed_id(workers, monkeypatch, kicks):
    """An intermediary's empty 200 between resends says nothing of the first
    send: the next resend still carries its id, so it applies once."""
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    plan = answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, TEXT))
    plan.append("empty")
    invalid = send(b, child, TEXT)
    assert invalid.is_error and "invalid answer" in invalid.text
    assert "already arrived" in send(b, child, TEXT).text
    assert len(on(a, child)) == 1


def as_older_receiver(monkeypatch, older_receiver):
    """A receiver of an earlier release does not name the report a resume followed."""
    if not older_receiver:
        return
    real = remote_task._message_child

    async def older(msg, from_device):
        answer = await real(msg, from_device)
        answer.pop("resumed_after", None)
        return answer
    monkeypatch.setattr(remote_task, "_message_child", older)


@pytest.mark.parametrize("older_receiver", [False, True])
def test_a_repeated_resume_after_its_run_reported_does_not_reopen_the_task(
        workers, monkeypatch, kicks, older_receiver):
    as_older_receiver(monkeypatch, older_receiver)
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    first = deliver(a, child)
    with b.active():
        [wake] = wakes()
    finish_wake(a, b, wake)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, "Now clean the cache."))
    with a.active():
        [resumed] = message_turns(child)
    finish_turn(a, child, resumed["id"], "Cache cleaned.")
    with b.active():
        assert remote_tasks.get_dispatch(child)["completion_id"] == resumed["id"]
        assert len(wakes()) == 2
    again = send(b, child, "Now clean the cache.")
    assert not again.is_error, again.text
    assert "had already resumed" in again.text and "that run has reported here since" in again.text
    with a.active():
        assert len(message_turns(child)) == 1
    with b.active():
        record = remote_tasks.get_dispatch(child)
        assert record["completion_id"] == resumed["id"]
        assert remote_tasks.past_completions(child) == [first["id"]]
        assert task_registry.get_task("caller", child)["status"] == "completed"
        assert len(wakes()) == 2


@pytest.mark.parametrize("older_receiver", [False, True])
def test_a_repeated_resume_whose_run_reported_on_a_later_turn_does_not_reopen_the_task(
        workers, monkeypatch, kicks, older_receiver):
    """The resumed run parks on a Monitor and ends on the wake turn, so its
    report's id is not the turn the message started. An older receiver is
    asked for the child's state instead."""
    as_older_receiver(monkeypatch, older_receiver)
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    first = deliver(a, child)
    with b.active():
        [wake] = wakes()
    finish_wake(a, b, wake)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, "Now clean the cache."))
    with a.active():
        [resumed] = message_turns(child)
        # The resumed turn ends with background work still running: no report yet.
        assert turns.start_turn(resumed["id"])
        assert turns.settle_turn(resumed["id"], "completed")
        later = turns.enqueue_turn(child, "wakeup", prompt="The Monitor finished.")
    finish_turn(a, child, later["id"], "Cache cleaned.")
    with b.active():
        assert remote_tasks.get_dispatch(child)["completion_id"] == later["id"]
        assert len(wakes()) == 2
    again = send(b, child, "Now clean the cache.")
    assert not again.is_error, again.text
    assert "had already resumed" in again.text and "that run has reported here since" in again.text
    with a.active():
        assert len(message_turns(child)) == 1
    with b.active():
        record = remote_tasks.get_dispatch(child)
        assert record["completion_id"] == later["id"]
        assert remote_tasks.past_completions(child) == [first["id"]]
        assert task_registry.get_task("caller", child)["status"] == "completed"
        assert len(wakes()) == 2


@pytest.mark.parametrize("older_receiver", [False, True])
def test_a_repeated_resume_while_its_run_is_still_going_reopens_the_task(
        workers, monkeypatch, kicks, older_receiver):
    as_older_receiver(monkeypatch, older_receiver)
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    first = deliver(a, child)
    with b.active():
        [wake] = wakes()
    finish_wake(a, b, wake)
    answers(router, monkeypatch, UNRAID_URL, "lost", "lost")
    unconfirmed(send(b, child, "Now clean the cache."))
    again = send(b, child, "Now clean the cache.")
    assert not again.is_error, again.text
    assert again.text.startswith("Resume queued for Default on ServerWorker"), again.text
    assert "already arrived" in again.text
    with a.active():
        [resumed] = message_turns(child)
    with b.active():
        assert remote_tasks.get_dispatch(child)["completion_id"] is None
        assert remote_tasks.past_completions(child) == [first["id"]]
        assert task_registry.get_task("caller", child)["status"] == "running"
    finish_turn(a, child, resumed["id"], "Cache cleaned.")
    with b.active():
        assert remote_tasks.get_dispatch(child)["completion_id"] == resumed["id"]
        assert len(wakes()) == 2


def test_a_retry_sent_before_the_report_arrived_still_reopens_on_the_resend(workers, monkeypatch, kicks):
    """The first send times out while the child runs, and its report reaches
    the caller before the retry of that send (same body, so it still says
    no report is known) resumes the finished child. That answer is lost too;
    the resend must reopen the task rather than call the live run reported."""
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    answers(router, monkeypatch, UNRAID_URL, "502", "502")
    unconfirmed(send(b, child, TEXT))
    with b.active():
        message_id = remote_tasks.unconfirmed_message_id(
            *remote_task._message_key(child, "caller", remote_task.TO_CHILD, TEXT, kind=None, urgent=False))
    assert message_id
    first = deliver(a, child)
    with b.active():
        [wake] = wakes()
        assert remote_tasks.get_dispatch(child)["completion_id"] == first["id"]
    finish_wake(a, b, wake)
    # The retry's request, carrying the first send's stale view; its answer never arrives.
    stale = {"version": remote_task.WIRE_VERSION, "to": remote_task.TO_CHILD, "worker_session_id": child,
             "message_id": message_id, "sender_session_id": "caller", "text": TEXT, "urgent": False,
             "known_completion_id": None}
    assert call(b, a.device_id, stale)["status"] == remote_task.RESUMED
    again = send(b, child, TEXT)
    assert not again.is_error, again.text
    assert again.text.startswith("Resume queued for Default on ServerWorker"), again.text
    with a.active():
        assert len(message_turns(child)) == 1
    with b.active():
        assert remote_tasks.past_completions(child) == [first["id"]]
        assert task_registry.get_task("caller", child)["status"] == "running"


@pytest.mark.parametrize("older_receiver", [False, True])
def test_a_report_that_lands_during_the_send_still_reopens_on_its_automatic_retry(
        workers, monkeypatch, kicks, older_receiver):
    """The send reads the record while the child runs (no report known), the
    child's report lands here before the message reaches it, so the message
    resumes it after that report, and the answer is lost. The automatic retry
    in the same send gets the cached answer: the live run must be tracked."""
    as_older_receiver(monkeypatch, older_receiver)
    a, b, router = network(workers, monkeypatch)
    child = started_child(a, b)
    first = deliver(a, child)
    with b.active():
        [wake] = wakes()
    finish_wake(a, b, wake)
    real = remote_tasks.get_dispatch
    stale = [True]

    def before_the_report(worker_session_id):
        record = real(worker_session_id)
        if stale and record and worker_session_id == child:
            stale.clear()
            return {**record, "completion_id": None, "status": None, "delivered_at": None}
        return record
    monkeypatch.setattr(remote_tasks, "get_dispatch", before_the_report)
    answers(router, monkeypatch, UNRAID_URL, "lost")
    again = send(b, child, TEXT)
    assert not stale
    assert not again.is_error, again.text
    assert again.text.startswith("Resume queued for Default on ServerWorker"), again.text
    assert "already arrived" in again.text
    with a.active():
        [resumed] = message_turns(child)
    with b.active():
        assert remote_tasks.get_dispatch(child)["completion_id"] is None
        assert remote_tasks.past_completions(child) == [first["id"]]
        assert task_registry.get_task("caller", child)["status"] == "running"
    finish_turn(a, child, resumed["id"], "Logs checked.")
    with b.active():
        assert remote_tasks.get_dispatch(child)["completion_id"] == resumed["id"]
        assert len(wakes()) == 2
