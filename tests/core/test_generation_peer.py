"""Cross-account worker routing uses authenticated, versioned peer controls."""
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.generation_resolver import Candidate, Resolver, RunContext
from app.network import generation as peer
from app.services.generation_sources import Sources

PRICE = {"currency": "USD", "unit": "item", "amount": "0.05", "total": "0.05", "status": "estimated"}
ENTRY = Candidate("chatgpt", "remote-account", "peer-worker", "default", "image", True,
                  options={"size": "auto", "quality": "auto", "format": "png"}, price=PRICE)
CONTEXT = RunContext(session_id="session", owner=True, unattended=False)


@pytest.fixture
def network(monkeypatch):
    from app.network import runners, control
    row = {"device_id": "peer-worker", "online": True, "capabilities": {"generation": peer.WIRE_VERSION}}
    monkeypatch.setattr(runners, "self_device_id", lambda: "local-worker")
    monkeypatch.setattr(runners, "find", lambda worker: row if worker == row["device_id"] else None)
    monkeypatch.setattr(runners, "other_workers", lambda: [row])
    calls = []
    async def call(worker, action, body, **kw):
        calls.append((worker, action, body, kw))
        if body["operation"] == "catalog":
            return {"version": peer.WIRE_VERSION, "candidates": [asdict(ENTRY)]}
        if body["operation"] == "prepare":
            return {"version": peer.WIRE_VERSION, "candidate": asdict(ENTRY)}
        if body["operation"] == "execute":
            return {"version": peer.WIRE_VERSION, "result": {"success": True, "image_url": "/api/v1/artifacts/fake"}}
        raise AssertionError(body)
    monkeypatch.setattr(control, "call", call)
    return row, calls


async def test_explicit_remote_account_resolves_and_runs_only_on_holding_worker(monkeypatch, network):
    _, calls = network
    source = Sources(SimpleNamespace(submit=AsyncMock()), CONTEXT)
    monkeypatch.setattr(source, "local_catalog", AsyncMock(return_value=[]))
    output = await Resolver(source).generate("image", {"prompt": "tree", "source": ENTRY.account}, CONTEXT)
    assert output["status"] == "completed"
    assert output["choice"]["worker"] == ENTRY.worker
    assert [body["operation"] for _, _, body, _ in calls] == ["catalog", "prepare", "execute"]
    assert all(worker == ENTRY.worker and action == "generation" for worker, action, _, _ in calls)
    source.node.submit.assert_not_awaited()
    assert calls[-1][2]["session_id"] == CONTEXT.session_id
    assert calls[-1][2]["source"] == ENTRY.account
    assert "command_id" in calls[-1][2]
    assert calls[-1][2]["price"] == PRICE


@pytest.mark.parametrize("version", [None, 0, 1, False, "2"])
async def test_older_peer_is_refused_before_any_dispatch(network, version):
    row, calls = network
    row["capabilities"] = {} if version is None else {"generation": version}
    with pytest.raises(ValueError, match="Update that worker"):
        await peer.request(ENTRY.worker, "execute")
    assert calls == []
    entries = await peer.catalog("image", source=ENTRY.account)
    assert not entries[0].available
    assert "Update that worker" in entries[0].reason


@pytest.mark.parametrize("kind, refused", [("video", True), ("3d", True), ("image", False), ("audio", False)])
async def test_a_long_fal_job_is_refused_before_a_worker_that_would_lose_it(network, monkeypatch, kind, refused):
    row, calls = network
    row["device_name"] = "worker-a"
    row["capabilities"]["fal_estimates"] = 2
    fal = replace(ENTRY, source="fal", account="fal-ai", kind=kind, model="fal-ai/x", verified=False)
    monkeypatch.setattr(peer, "request", AsyncMock(return_value={
        "version": peer.WIRE_VERSION, "candidate": asdict(fal), "priced_by": "account-a"}))
    source = Sources(SimpleNamespace(), CONTEXT)
    asked = AsyncMock(return_value=None)
    monkeypatch.setattr(source, "catalog", AsyncMock(return_value=[fal]))
    monkeypatch.setattr(source, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(source, "execute", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr("app.core.generation_jobs.cut_off", AsyncMock(return_value=None))

    async def generate():
        return await Resolver(source).generate(kind, {"prompt": "tree", "source": "fal", "model": fal.model},
                                               replace(CONTEXT, spend_prompt=asked))

    output = await generate()
    if refused:
        assert output["status"] == "refused" and "update AI Shuffle on worker-a" in output["error"]
        assert "Nothing was submitted" in output["error"]
        for step in (peer.request, asked, source.reserve, source.execute):
            step.assert_not_awaited()
        row["capabilities"]["generation_jobs"] = 1
        output = await generate()
    assert output["status"] == "completed"


async def test_a_worker_says_how_it_records_the_request_it_prepared(network, monkeypatch):
    from app.core import generation_jobs

    row, _ = network
    row["capabilities"]["fal_estimates"] = 2
    fal = replace(ENTRY, source="fal", account="fal-ai", verified=False)
    reply = {"version": peer.WIRE_VERSION, "candidate": asdict(fal), "priced_by": "account-a"}
    monkeypatch.setattr(peer, "request", AsyncMock(return_value=reply))
    assert (await peer.prepare(fal, {}, "tree", CONTEXT)).request_version is None, "an older version says nothing"
    monkeypatch.setattr(peer, "request", AsyncMock(return_value={**reply, "request_version": generation_jobs.REQUEST_VERSION}))
    assert (await peer.prepare(fal, {}, "tree", CONTEXT)).request_version == generation_jobs.REQUEST_VERSION


async def test_a_refused_request_also_says_how_it_is_recorded(network, monkeypatch):
    """It may have been paid for already, and is looked up like any other."""
    from app.core import generation_jobs

    row, _ = network
    row["capabilities"]["fal_estimates"] = 2
    fal = replace(ENTRY, source="fal", account="fal-ai", verified=False)
    refusal = ValueError("steps is not a number")
    refusal.candidate = fal
    monkeypatch.setattr(Sources, "local_catalog", AsyncMock(return_value=[fal]))
    monkeypatch.setattr(Sources, "prepare", AsyncMock(side_effect=refusal))

    async def request(worker, operation, **body):
        return await peer.handle({"version": peer.WIRE_VERSION, "operation": operation, **body}, "asking-worker")
    monkeypatch.setattr(peer, "request", request)
    with pytest.raises(ValueError, match="steps is not a number") as refused:
        await peer.prepare(fal, {}, "tree", CONTEXT)
    assert refused.value.candidate.request_version == generation_jobs.REQUEST_VERSION


async def test_older_protocol_request_is_refused_on_receiver():
    with pytest.raises(ValueError, match="Update that worker"):
        await peer.handle({"version": 0, "operation": "execute"}, "peer-worker")


async def test_changed_or_old_peer_reply_is_refused(network, monkeypatch):
    from app.network import control
    monkeypatch.setattr(control, "call", AsyncMock(return_value={"version": 0}))
    with pytest.raises(ValueError, match="Update that worker"):
        await peer.request(ENTRY.worker, "catalog")


async def test_ambiguous_network_failure_never_submits_again(network, monkeypatch):
    from app.network import control
    call = AsyncMock(side_effect=control.MaybeApplied("timeout"))
    monkeypatch.setattr(control, "call", call)
    with pytest.raises(ValueError, match="Do not automatically retry"):
        await peer.request(ENTRY.worker, "execute")
    call.assert_awaited_once()


async def test_peer_receiver_rechecks_options_price_budget_and_claim(monkeypatch):
    from app.services import generation_sources
    from app.mcp.node_worker import NodeWorker
    from app.network import runners
    monkeypatch.setattr(runners, "self_device_id", lambda: ENTRY.worker)
    monkeypatch.setattr(generation_sources.Sources, "local_catalog", AsyncMock(return_value=[ENTRY]))
    monkeypatch.setattr(generation_sources.Sources, "prepare", AsyncMock(return_value=ENTRY))
    execute = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(generation_sources.Sources, "execute_local", execute)
    monkeypatch.setattr(NodeWorker, "shutdown", AsyncMock())
    reserve = AsyncMock(return_value=False)
    monkeypatch.setattr(peer, "reserve", reserve)
    monkeypatch.setattr(peer, "claim", lambda command: True)
    body = {"version": peer.WIRE_VERSION, "operation": "execute", "source": ENTRY.account, "kind": "image", "model": ENTRY.model,
            "options": ENTRY.options, "prompt": "tree", "price": PRICE, "session_id": "session", "command_id": "request"}
    output = await peer.handle(body, "origin-worker")
    assert not output["result"]["success"]
    execute.assert_not_awaited()
    reserve.return_value = True
    output = await peer.handle(body, "origin-worker")
    assert output["result"]["success"]
    execute.assert_awaited_once()
    for changed in ("0", "0.04", "0.06"):
        with pytest.raises(ValueError, match="price changed"):
            await peer.handle({**body, "price": {**PRICE, "total": changed}}, "origin-worker")
    execute.assert_awaited_once()
    # The same money written differently ("0.050") is the same price.
    output = await peer.handle({**body, "price": {**PRICE, "amount": "0.050", "total": "0.0500"}}, "origin-worker")
    assert output["result"]["success"] and execute.await_count == 2


@pytest.mark.parametrize("detach", [False, True])
async def test_a_job_still_running_reads_well_on_an_older_worker(monkeypatch, detach):
    """That worker cannot collect: its chat gets the facts as the error text."""
    from app.mcp.node_worker import NodeWorker
    from app.network import runners

    fal = Sources._priced(replace(ENTRY, source="fal", account="fal-ai", kind="video", model="fal-ai/x"), PRICE, "k")
    job = {"job_id": "j", "request_id": "req-1", "model": fal.model, "price": "$0.05"}
    monkeypatch.setattr(runners, "self_device_id", lambda: ENTRY.worker)
    monkeypatch.setattr(Sources, "local_catalog", AsyncMock(return_value=[fal]))
    monkeypatch.setattr(Sources, "prepare", AsyncMock(return_value=fal))
    monkeypatch.setattr(Sources, "fal_key", AsyncMock(return_value="k"))
    monkeypatch.setattr(Sources, "execute_local", AsyncMock(
        return_value={"success": False, "status": "submitted", "job": job, "message": "Call getGeneration"}))
    monkeypatch.setattr(NodeWorker, "shutdown", AsyncMock())
    monkeypatch.setattr(peer, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(peer, "claim", lambda command: True)
    output = (await peer.handle({
        "version": peer.WIRE_VERSION, "operation": "execute", "source": "fal", "kind": "video", "model": fal.model, "options": {},
        "prompt": "tree", "price": PRICE, "priced_by": fal.priced_by, "session_id": "session",
        "command_id": "00000000-0000-4000-8000-000000000001", **({"detach": True} if detach else {})}, "origin-worker"))["result"]
    if detach:
        assert "error" not in output and output["job"] == job
        # Ended at once, it still names its job: the asking worker collects it by that ID.
        Sources.execute_local.return_value = {"success": True}
        ended = await peer.handle({
            "version": peer.WIRE_VERSION, "operation": "execute", "source": "fal", "kind": "video", "model": fal.model, "options": {},
            "prompt": "tree", "price": PRICE, "priced_by": fal.priced_by, "session_id": "session",
            "command_id": "00000000-0000-4000-8000-000000000001", "detach": True}, "origin-worker")
        assert ended["result"]["job"] == {"job_id": "00000000-0000-4000-8000-000000000001"}
    else:
        assert all(fact in output["error"] for fact in ("req-1", "fal-ai/x", "$0.05", "still working", "Do not submit it again"))
        assert "getGeneration" not in output["error"]


@pytest.mark.parametrize("approved_for, now, told", [
    ("k", "rotated", "key was changed"), ("k", None, "turned off"), ("another", "k", "key was changed after this run was approved"),
    (None, "k", "Update AI Shuffle on the worker this chat runs on")],
    ids=["rotated now", "turned off now", "approved for another account", "asked by an older worker"])
async def test_a_worker_runs_a_model_only_on_the_account_that_was_approved(monkeypatch, approved_for, now, told):
    from app.core import fal_credential
    from app.mcp.node_worker import NodeWorker
    from app.network import runners
    from app.services.fal_pricing import FalRates
    from app.services.fal_schema import ModelSchema, ParamField, schema_service

    keys = ["k"]
    fal = replace(ENTRY, source="fal", account="fal-ai", model="fal-ai/x", options={})
    schema = ModelSchema(fal.model, [ParamField("prompt", is_primary_text=True)], "prompt")

    async def price(self, model, options, *, key, **_):
        assert key == keys[-1]
        if len(keys) == 1:
            keys.append(now)
        return dict(PRICE)

    monkeypatch.setattr(runners, "self_device_id", lambda: ENTRY.worker)
    monkeypatch.setattr(fal_credential, "api_key", lambda user=None: keys[-1])
    monkeypatch.setattr("app.core.provider.subscription_images.plan_images_configured", lambda: False)
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    monkeypatch.setattr(Sources, "local_catalog", AsyncMock(return_value=[fal]))
    monkeypatch.setattr(Sources, "fal_price", price)
    claimed, reserve, submit = [], AsyncMock(return_value=True), AsyncMock()
    monkeypatch.setattr(peer, "claim", lambda command: claimed.append(command) or True)
    monkeypatch.setattr(peer, "reserve", reserve)
    monkeypatch.setattr(NodeWorker, "submit", submit)
    named = {"priced_by": FalRates._scope(approved_for)} if approved_for else {}
    # An answer, not an exception: that would reach the chat as "refused" only.
    output = (await peer.handle({
        "version": peer.WIRE_VERSION, "operation": "execute", "source": "fal", "kind": "image", "model": fal.model, "options": {},
        "prompt": "tree", "price": PRICE, "session_id": "session", "command_id": "00000000-0000-4000-8000-000000000002", **named},
        "origin-worker"))["result"]
    assert output["success"] is False and told in output["error"] and "Nothing was submitted" in output["error"]
    assert claimed == []
    reserve.assert_not_awaited()
    submit.assert_not_awaited()


async def test_reported_overrun_goes_to_founder_not_each_account_worker(network, monkeypatch):
    from app.network import engine, control
    monkeypatch.setattr(engine, "load_context", lambda: SimpleNamespace(founder_device_id="peer-worker", device_id="local-worker"))
    call = AsyncMock(return_value={"version": peer.WIRE_VERSION, "recorded": True})
    monkeypatch.setattr(control, "call", call)
    await peer.record_overrun("0.01")
    assert call.call_args.args[:2] == ("peer-worker", "generation")
    assert call.call_args.args[2] == {"version": peer.WIRE_VERSION, "operation": "record-overrun", "amount": "0.01"}


async def test_founder_receiver_records_actual_cost_without_authorizing_submission(monkeypatch):
    from app.network import engine
    from app.core import generation_budget
    monkeypatch.setattr(engine, "load_context", lambda: None)
    record = []
    monkeypatch.setattr(generation_budget, "record_overrun", lambda amount: record.append(amount))
    result = await peer.handle({"version": peer.WIRE_VERSION, "operation": "record-overrun", "amount": "0.01"}, "account-worker")
    assert result == {"version": peer.WIRE_VERSION, "recorded": True}
    assert record == ["0.01"]


@pytest.mark.parametrize("operation", ["catalog", "prepare", "execute"])
async def test_holding_worker_applies_its_own_plan_image_rule(monkeypatch, operation):
    # Worker B's Image generation is the ChatGPT plan: it never spends on a
    # fal image its own generateImage would refuse, whoever asks.
    from app.services import generation_sources
    from app.mcp.node_worker import NodeWorker
    from app.network import runners
    from app.core.provider import subscription_images as sub
    fal = Candidate("fal", "fal-ai", "peer-worker", "fal-ai/flux/dev", "image", False, options={}, price=PRICE)
    monkeypatch.setattr(runners, "self_device_id", lambda: "peer-worker")
    monkeypatch.setattr(generation_sources.Sources, "local_catalog", AsyncMock(return_value=[fal, ENTRY]))
    execute = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(generation_sources.Sources, "execute_local", execute)
    monkeypatch.setattr(NodeWorker, "shutdown", AsyncMock())
    monkeypatch.setattr(peer, "reserve", AsyncMock(return_value=True))
    monkeypatch.setattr(peer, "claim", lambda command: True)
    monkeypatch.setattr(sub, "plan_images_configured", lambda: True)
    body = {"version": peer.WIRE_VERSION, "operation": operation, "source": "fal-ai", "kind": "image", "model": fal.model,
            "options": {}, "prompt": "tree", "price": PRICE, "session_id": "session", "command_id": "request"}
    if operation == "catalog":
        output = await peer.handle(body, "origin-worker")
        assert [c["source"] for c in output["candidates"]] == ["chatgpt"]
    else:
        with pytest.raises(ValueError, match="not generated with fal.ai"):
            await peer.handle(body, "origin-worker")
    execute.assert_not_awaited()


async def test_one_malformed_peer_reply_marks_only_that_peer_unavailable(monkeypatch):
    from app.network import runners
    monkeypatch.setattr(runners, "other_workers", lambda: [{"device_id": "p1", "online": True}, {"device_id": "p2", "online": True}])
    good = asdict(replace(ENTRY, worker="p2"))
    async def reply(worker, operation, **body):
        return {"version": peer.WIRE_VERSION, "candidates": [{"source": "fal"}] if worker == "p1" else [good]}
    monkeypatch.setattr(peer, "request", reply)
    entries = await peer.catalog("image")
    assert [(c.worker, c.available) for c in entries] == [("p1", False), ("p2", True)]
    assert "nothing from it was used" in entries[0].reason


async def test_holding_worker_serves_pages_for_an_operation(monkeypatch):
    from app.services import generation_sources
    from app.mcp.node_worker import NodeWorker
    from app.network import runners
    fal = Candidate("fal", "fal-ai", "peer-worker", "fal-ai/i2v", "video", False, options={}, price=PRICE)
    monkeypatch.setattr(runners, "self_device_id", lambda: "peer-worker")
    page = AsyncMock(return_value=([fal], 9, {"fal-ai/i2v": {"name": "I2V"}}))
    monkeypatch.setattr(generation_sources.Sources, "fal_page", page)
    monkeypatch.setattr(NodeWorker, "shutdown", AsyncMock())
    body = {"version": peer.WIRE_VERSION, "operation": "catalog", "kind": "video", "source": "fal",
            "media_operation": "image-to-video", "page": {"offset": 20, "limit": 20}, "query": "kling"}
    output = await peer.handle(body, "origin-worker")
    assert output["page"] == {"total": 9, "offset": 20, "details": {"fal-ai/i2v": {"name": "I2V"}}, "serves": True}
    assert output["media_operation"] == "image-to-video"
    assert page.await_args.kwargs == {"operation": "image-to-video", "query": "kling", "offset": 20, "limit": 20}
    # A worker without fal for this kind says so instead of sending an empty page.
    page.return_value = None
    output = await peer.handle(body, "origin-worker")
    assert output["page"] == {"total": 0, "offset": 20, "details": {}, "serves": False} and output["candidates"] == []
    page.return_value = ([], 0, {})
    assert (await peer.handle(body, "origin-worker"))["page"]["serves"] is True
    with pytest.raises(ValueError, match="Unknown generation operation"):
        await peer.handle({**body, "media_operation": "rm -rf"}, "origin-worker")
    with pytest.raises(ValueError, match="page"):
        await peer.handle({**body, "page": {"offset": -1, "limit": 20}}, "origin-worker")


async def test_older_peer_text_rows_are_not_offered_for_another_operation(monkeypatch):
    from app.network import runners
    monkeypatch.setattr(runners, "other_workers", lambda: [{"device_id": "p1", "online": True}])
    fal = asdict(Candidate("fal", "fal-ai", "p1", "fal-ai/t2v", "video", False, price=PRICE))
    plan = asdict(replace(ENTRY, worker="p1", kind="video"))
    sent = []

    async def old_peer(worker, operation, **body):
        sent.append(body)
        return {"version": peer.WIRE_VERSION, "candidates": [fal, plan]}  # no media_operation echo
    monkeypatch.setattr(peer, "request", old_peer)
    assert await peer.catalog("video", operation="image-to-video") == []
    assert sent[-1]["media_operation"] == "image-to-video"
    # Its text rows still serve a text call, and a named model of any category.
    assert [c.source for c in await peer.catalog("video")] == ["fal", "chatgpt"]
    assert len(await peer.catalog("video", operation="image-to-video", model="fal-ai/t2v")) == 2


@pytest.mark.parametrize("founder_is_current", [True, False])
async def test_a_cap_refusal_names_the_worker_that_keeps_the_limit(monkeypatch, founder_is_current):
    """The founder checked the cap, so its figures are given and the change is made there."""
    from app.core.generation_resolver import DAILY_CAP_MESSAGE

    me, founder = SimpleNamespace(device_id="b", founder_device_id="a"), SimpleNamespace(device_id="a", founder_device_id="a")
    here = [me]
    monkeypatch.setattr(peer.engine, "load_context", lambda: here[0])
    monkeypatch.setattr(peer.runners, "find", lambda _: {"device_id": "a", "device_name": "worker-a", "online": True,
                                                          "capabilities": {"generation": peer.WIRE_VERSION}})

    async def call(worker, action, body, timeout, on_dispatch):
        assert (worker, action, body["operation"]) == ("a", peer.ACTION, "cap-refusal")
        if not founder_is_current:
            raise peer.control.ControlRefused("Unknown generation kind.")
        here[0] = founder
        return await peer.handle(body, "b")

    monkeypatch.setattr(peer.control, "call", call)
    text = await peer.cap_refusal("0.25")
    assert text.endswith(" That limit is kept on the worker worker-a; change it there.")
    assert "daily spending cap was reached" in text and "Limit per day in Settings > Usage > Spending" in text
    assert ("estimated at $0.25" in text) if founder_is_current else text.startswith(DAILY_CAP_MESSAGE)


GROK_VIDEO = Candidate("fal", "fal-ai", "peer-worker", "xai/grok-imagine-video", "video", False, options={"duration": 6},
                       price={"currency": "USD", "unit": "video", "amount": "0.06", "total": "0.06", "status": "estimated"})


async def test_a_worker_that_prices_fal_by_its_base_rate_runs_no_fal_model(network, monkeypatch):
    """Its real reply: protocol 2, $0.06 for a request fal bills at $0.84."""
    from app.network import control
    row, _ = network
    row["device_name"] = "Studio"
    asked = []

    async def old_peer(worker, action, body, **kw):
        asked.append(body["operation"])
        fal, plan = asdict(GROK_VIDEO), asdict(replace(ENTRY, kind="video"))
        named = {"priced_by": "account-a"} if row["capabilities"].get("fal_estimates") else {}
        return {"catalog": {"version": 2, "candidates": [fal, plan]}, "prepare": {"version": 2, "candidate": fal, **named},
                "execute": {"version": 2, "result": {"success": True}}}[body["operation"]]
    monkeypatch.setattr(control, "call", old_peer)
    listed, plan = await peer.catalog("video")
    assert not listed.available and listed.price["total"] is None and listed.reason == "Update Studio to run fal.ai models there."
    assert plan.available and plan.price["total"] == "0.05"  # its own accounts are unaffected
    asked.clear()
    for attempt in (peer.prepare(GROK_VIDEO, {}, "a fox", CONTEXT), peer.execute(GROK_VIDEO, "a fox", CONTEXT)):
        with pytest.raises(ValueError, match="^Update Studio to run fal.ai models there.$"):
            await attempt
    assert asked == []
    source = Sources(SimpleNamespace(call=AsyncMock()), CONTEXT)
    monkeypatch.setattr(source, "local_catalog", AsyncMock(return_value=[]))
    output = await Resolver(source).generate("video", {"prompt": "a fox", "source": "fal", "model": GROK_VIDEO.model}, CONTEXT)
    assert output["status"] == "refused" and "Update Studio to run fal.ai models there." in output["error"]
    assert "execute" not in asked and "prepare" not in asked
    # Updated, the same worker runs it.
    row["capabilities"] |= {"fal_estimates": 2, "generation_jobs": 1}
    prepared = await peer.prepare(GROK_VIDEO, {}, "a fox", CONTEXT)
    assert prepared.price["total"] == "0.06" and prepared.priced_by == "account-a"
    assert (await peer.execute(GROK_VIDEO, "a fox", CONTEXT))["success"]


async def test_what_is_wrong_with_a_request_is_told_by_the_worker_that_would_run_it(network, monkeypatch):
    from app.network import control
    from app.services import generation_sources

    monkeypatch.setattr(generation_sources.Sources, "local_catalog", AsyncMock(return_value=[ENTRY]))
    monkeypatch.setattr(generation_sources.Sources, "prepare", AsyncMock(
        side_effect=ValueError("Local file not found (image_url: a.png). Nothing was submitted.")))

    async def call(worker, action, body, **kw):
        try:
            return await peer.handle(body, "origin-worker")
        except ValueError:  # the network link does not carry a worker's own exception text
            raise RuntimeError("The other worker failed.") from None
    monkeypatch.setattr(control, "call", call)
    with pytest.raises(ValueError, match="Local file not found"):
        await peer.prepare(ENTRY, {"image_url": "a.png"}, "tree", CONTEXT)
