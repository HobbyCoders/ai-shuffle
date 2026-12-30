"""Reproduce a local-only resume ID disappearing at the sync boundary."""
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.api import commands, rewind_owner
from app.core.provider import session_admission
from app.db import database, session_events
from app.network import catalog, control, engine
from tests.core.network.harness import converge, join
from tests.core.network.test_transport import ServedBy
from tests.core.test_fluid_transcript import _seed, load_fluid_path
from tests.rewind_helpers import wait_for_rewind_release


@pytest.fixture
async def pair(workers, monkeypatch):
    owner, mirror = workers("owner"), workers("mirror")
    with owner.active():
        engine.create_network("Home", device_name="Owner")
    join(owner, mirror)
    with owner.active():
        database.create_session("s-rewind", "default", title="Remote rewind")
        sdk = _seed()
        database.update_session("s-rewind", sdk_session_id=sdk, v2_stream=True)
        # Real catalog producer mirrors the session and events but deliberately
        # omits the provider id and node tree. Do not seed a NULL id on mirror.
        # The send times are the ones _seed's prompt nodes carry.
        session_events.append_events("s-rewind", [
            {"type": "message.user", "payload": {"content": "first prompt", "owner_message_at": 1000.0}},
            {"type": "message.assistant", "payload": {"content": "first reply", "kind": "text"}},
            {"type": "message.user", "payload": {"content": "second prompt", "owner_message_at": 1005.0}},
            {"type": "message.assistant", "payload": {"content": "second reply", "kind": "text"}},
        ])
        catalog.publish_owned()
    converge([owner, mirror])
    served = ServedBy(owner, "http://owner.local:8000")
    real_async = httpx.AsyncClient
    def client(*args, **kwargs):
        kwargs["transport"] = served.transport()
        return real_async(**kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    from app.network import transport
    transport._links[owner.device_id] = transport.PeerLink(owner.device_id, [served.base_url])
    pool = MagicMock()
    pool.contains.return_value = False
    monkeypatch.setattr(commands, "get_session_pool", lambda: pool)
    monkeypatch.setattr(commands.sync_engine, "broadcast_session_rewound", AsyncMock())
    try:
        yield owner, mirror, sdk, served
    finally:
        with owner.active():
            await wait_for_rewind_release("s-rewind")


async def test_mirror_restores_unsent_row_without_touching_owner_transcript(pair):
    from app.db import turns
    owner, mirror, sdk, served = pair
    with owner.active():
        before = load_fluid_path(sdk)
        row = turns.enqueue_turn("s-rewind", "user", prompt="Original unsent words", payload={
            "compact_first": True, "upload_paths": ["/uploads/proof.png"], "upload_blob_ids": ["blob-proof"]})
        turns.remove_queued_turn(row["id"], keep_unsent_words=True)
        unsent = next(r for r in session_events.get_events("s-rewind") if r["payload"].get("not_sent"))
        catalog.publish_owned()
    converge([owner, mirror])
    with mirror.active():
        result = await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_not_sent_id=unsent["id"]))
        assert result.success and result.unsent_restored and not result.chat_rewound
        assert result.restored_prompt == "Original unsent words"
        assert result.restored_upload_paths == ["/uploads/proof.png"]
        assert not any(r["payload"].get("not_sent") for r in commands._load_message_events("s-rewind"))
        assert database.get_session("s-rewind")["sdk_session_id"] is None
    with owner.active():
        assert load_fluid_path(sdk) == before
        assert not any(r["payload"].get("not_sent") for r in commands._load_message_events("s-rewind"))


async def test_synced_mirror_rewinds_real_owner_and_replays_signed_event(pair):
    owner, mirror, sdk, served = pair
    with mirror.active():
        row = database.get_session("s-rewind")
        assert row["sdk_session_id"] is None
        assert row["owner_device_id"] == owner.device_id
        assert load_fluid_path(sdk) == []
        listing = await commands.get_rewind_checkpoints("s-rewind")
        assert listing.success and [c.full_message for c in listing.checkpoints if c.role == "user"] == ["first prompt", "second prompt"]
        named = next(r for r in session_events.get_events("s-rewind") if r["payload"].get("content") == "second prompt")
        result = await commands.execute_rewind("s-rewind", commands.RewindRequestV2(
            target_event_id=named["id"], target_content="second prompt", include_response=False,
        ))
        assert result.success and result.chat_rewound
        # The normal signed sync path already delivered the cut before the UI
        # reloads, without ever copying/reconstructing a provider pointer here.
        assert session_events.get_events("s-rewind")[-1]["event_type"] == "transcript.rewound"
        assert [r["payload"]["content"] for r in commands._load_message_events("s-rewind")] == ["first prompt", "first reply"]
        assert database.get_session("s-rewind")["sdk_session_id"] is None
    with owner.active():
        assert database.get_session("s-rewind")["sdk_session_id"] == sdk
        assert load_fluid_path(sdk)[-1]["node_id"] == "n5"
    assert ("POST", "/api/v1/network/peer/control/rewind") in served.requests


@pytest.mark.parametrize("operation", ["checkpoints", "execute"])
async def test_offline_owner_never_changes_mirror(pair, monkeypatch, operation):
    owner, mirror, sdk, served = pair
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=control.RunnerUnreachable("offline")))
    with mirror.active():
        before = session_events.get_events("s-rewind")
        with pytest.raises(HTTPException) as exc:
            if operation == "checkpoints":
                await commands.get_rewind_checkpoints("s-rewind")
            else:
                await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_event_id="any", target_content="second prompt"))
        assert exc.value.status_code == 503
        assert "owns this session" in exc.value.detail
        assert session_events.get_events("s-rewind") == before
    with owner.active():
        assert load_fluid_path(sdk)[-1]["node_id"] == "n7"


async def test_mirror_with_part_of_the_history_rewinds_the_message_it_named(pair, monkeypatch):
    """The mirror holds only the last of three "continue". Counted there it is
    the first; the owner must cut at the one named, or at none."""
    from app.db.base import get_db
    from tests.core.helpers import insert_fluid_nodes
    from tests.core.test_fluid_transcript import _assistant, _user

    owner, mirror, _, served = pair
    sdk = "ses_repeated"
    with owner.active():
        insert_fluid_nodes(sdk, [node for i in range(3) for node in (
            (f"q{i}", f"r{i - 1}" if i else None, _user("continue")), (f"r{i}", f"q{i}", _assistant(f"reply {i}")))])
        database.create_session("s-repeated", "default", title="Repeated")
        database.update_session("s-repeated", sdk_session_id=sdk, v2_stream=True)
        session_events.append_events("s-repeated", [event for i in range(3) for event in (
            # insert_fluid_nodes stamps the nodes 1000, 1001, ...
            {"type": "message.user", "payload": {"content": "continue", "owner_message_at": 1000.0 + 2 * i}},
            {"type": "message.assistant", "payload": {"content": f"reply {i}", "kind": "text"}})])
        owned = [r for r in session_events.get_events("s-repeated") if r["event_type"] == "message.user"]
        catalog.publish_owned()
    converge([owner, mirror])
    try:
        with mirror.active():
            with get_db() as conn:
                conn.cursor().execute("DELETE FROM session_events WHERE session_id=%s AND seq < %s",
                                      ("s-repeated", owned[2]["seq"]))
            [shown] = [r for r in commands._load_message_events("s-repeated") if r["event_type"] == "message.user"]
            assert shown["id"] == owned[2]["id"]
            # A page from before the id sends the count it can see. An owner of
            # its age would cut at the first "continue": it never gets to see it.
            with monkeypatch.context() as old_owner:
                asked = AsyncMock(return_value={"success": True, "message": "rewound", "chat_rewound": True})
                old_owner.setattr(control, "call", asked)
                counted = await commands.execute_rewind("s-repeated", commands.RewindRequestV2.model_validate(
                    {"target_content": "continue", "target_occurrence": 0, "include_response": False}))
            asked.assert_not_awaited()
            assert not counted.success and counted.error == "Reload the page and try again. Nothing was removed."
        with owner.active():
            assert [n["node_id"] for n in load_fluid_path(sdk)] == ["q0", "r0", "q1", "r1", "q2", "r2"]
        with mirror.active():
            named = await commands.execute_rewind("s-repeated", commands.RewindRequestV2(
                target_event_id=shown["id"], target_content="continue", include_response=False))
            assert named.success, named.error
        with owner.active():
            assert [n["node_id"] for n in load_fluid_path(sdk)] == ["q0", "r0", "q1", "r1"]
            assert [r["payload"]["content"] for r in commands._load_message_events("s-repeated")] == [
                "continue", "reply 0", "continue", "reply 1"]
    finally:
        with owner.active():
            await wait_for_rewind_release("s-repeated")


async def test_an_owner_from_before_the_message_id_is_named_in_the_refusal(pair, monkeypatch):
    monkeypatch.setattr(control, "call", AsyncMock(return_value={
        "success": False, "message": "Cannot execute rewind",
        "error": "No rewind target: target_uuid or target_content+target_occurrence is required"}))
    _, mirror, _, _ = pair
    with mirror.active():
        result = await commands.execute_rewind("s-rewind", commands.RewindRequestV2(
            target_event_id="e", target_content="second prompt", include_response=False))
    assert not result.success and "older version" in result.error and "Nothing was removed" in result.error


async def test_remote_ownership_wins_over_stale_local_resume_id(pair):
    owner, mirror, sdk, served = pair
    with mirror.active():
        database.update_session("s-rewind", sdk_session_id="stale-local-id")
        result = await commands.get_rewind_checkpoints("s-rewind")
        assert result.success and result.sdk_session_id == sdk


async def test_owner_rejects_requests_for_a_mirror(pair):
    owner, mirror, sdk, served = pair
    with mirror.active(), pytest.raises(PermissionError):
        await control.handle("rewind", {"session_id": "s-rewind", "operation": "execute", "params": {}}, from_device=owner.device_id)


async def test_access_checked_before_forwarding(pair, monkeypatch):
    owner, mirror, sdk, served = pair

    async def denied(*args):
        raise HTTPException(403, "not yours")

    monkeypatch.setattr(commands, "check_transcript_access", denied)
    call = AsyncMock()
    monkeypatch.setattr(control, "call", call)
    with mirror.active():
        with pytest.raises(HTTPException):
            await commands.get_rewind_checkpoints("s-rewind", http_request=object())
        with pytest.raises(HTTPException):
            await commands.execute_rewind("s-rewind", commands.RewindRequestV2(), http_request=object())
    call.assert_not_awaited()


@pytest.mark.parametrize("on_mirror", [False, True])
async def test_a_paired_device_rewinds_only_a_chat_it_may_read(pair, monkeypatch, on_mirror):
    """A real rewind on the owner and through a mirror, by a paired device."""
    from types import SimpleNamespace

    from app.core import artifact_access

    owner, mirror, sdk, served = pair
    phone = SimpleNamespace(state=SimpleNamespace(api_user=None, is_admin=False, paired_client={"id": "phone"}))
    rewind = commands.RewindRequestV2(target_uuid="n6", include_response=False)
    allowed = []
    monkeypatch.setattr(artifact_access, "paired_client_may_read", lambda *_: bool(allowed))
    with owner.active():
        before = load_fluid_path(sdk), session_events.get_events("s-rewind")
    with (mirror if on_mirror else owner).active():
        with pytest.raises(HTTPException) as refused:
            await commands.execute_rewind("s-rewind", rewind, http_request=phone)
    assert refused.value.status_code == 403
    with owner.active():
        assert (load_fluid_path(sdk), session_events.get_events("s-rewind")) == before

    allowed.append(True)
    with (mirror if on_mirror else owner).active():
        result = await commands.execute_rewind("s-rewind", rewind, http_request=phone)
    assert result.success and result.chat_rewound
    with owner.active():
        assert load_fluid_path(sdk)[-1]["node_id"] == "n5"


async def test_a_rewind_forwarded_to_its_owner_holds_nothing_here(pair, monkeypatch):
    owner, mirror, sdk, served = pair
    held = []
    async def forward(session, operation, params=None, *, sender=None):
        held.append(("s-rewind" in session_admission._rewinds, "s-rewind" in session_admission._holders))
        return commands.RewindResponseV2(success=True, message="done by the owner").model_dump()
    monkeypatch.setattr(rewind_owner, "forward_rewind", forward)
    with mirror.active():
        result = await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_uuid="n6"))
    assert result.success and result.message == "done by the owner"
    assert held == [(False, False)]


async def test_replication_failure_does_not_repeat_successful_rewind(pair, monkeypatch):
    owner, mirror, sdk, served = pair
    monkeypatch.setattr(rewind_owner, "_sync_rewind", AsyncMock(side_effect=RuntimeError("offline")))
    with mirror.active():
        result = await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_uuid="n6", include_response=False))
        assert result.success and "Do not retry" in result.warning
    assert served.requests.count(("POST", "/api/v1/network/peer/control/rewind")) == 1
    with owner.active():
        assert load_fluid_path(sdk)[-1]["node_id"] == "n5"


async def test_a_rewind_whose_answer_is_lost_says_it_may_have_happened(pair, monkeypatch):
    owner, mirror, sdk, served = pair
    real_call = control.call

    async def answer_lost(*args, **kwargs):
        await real_call(*args, **kwargs)
        raise control.MaybeApplied("runner did not answer in time")

    monkeypatch.setattr(control, "call", answer_lost)
    with mirror.active(), pytest.raises(HTTPException) as lost:
        await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_uuid="n6", include_response=False))
    assert lost.value.status_code == 503
    assert "may have happened there" in lost.value.detail and "has not been changed" not in lost.value.detail
    with owner.active():
        assert load_fluid_path(sdk)[-1]["node_id"] == "n5"

    async def unreachable(*args, **kwargs):
        raise control.RunnerUnreachable("no route")

    monkeypatch.setattr(control, "call", unreachable)
    with mirror.active(), pytest.raises(HTTPException) as offline:
        await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_uuid="n4", include_response=False))
    assert "unreachable" in offline.value.detail and "has not been changed" in offline.value.detail


async def test_publication_failure_reports_completed_owner_rewind(pair, monkeypatch):
    owner, mirror, sdk, served = pair
    def fail(*args, **kwargs):
        raise RuntimeError("publish offline")
    monkeypatch.setattr(catalog, "hydrate", fail)
    with mirror.active():
        result = await commands.execute_rewind("s-rewind", commands.RewindRequestV2(target_uuid="n6", include_response=False))
        assert result.success and "publishing" in result.warning
    with owner.active():
        assert load_fluid_path(sdk)[-1]["node_id"] == "n5"


@pytest.mark.parametrize("body", [
    {"operation": "other"},
    {"operation": "execute", "params": []},
    {"operation": "execute", "params": {"include_response": "invalid"}},
])
async def test_invalid_control_body_rejected_without_mutation(pair, body):
    owner, mirror, sdk, served = pair
    with owner.active(), pytest.raises(ValueError):
        await control.handle("rewind", {"session_id": "s-rewind", **body}, from_device=mirror.device_id)
    with owner.active():
        assert load_fluid_path(sdk)[-1]["node_id"] == "n7"


async def test_older_owner_refusal_is_not_a_local_fallback(pair, monkeypatch):
    owner, mirror, sdk, served = pair
    monkeypatch.setattr(control, "call", AsyncMock(side_effect=control.ControlRefused("Unknown control action")))
    with mirror.active(), pytest.raises(HTTPException) as exc:
        await commands.get_rewind_checkpoints("s-rewind")
    assert exc.value.status_code == 409
