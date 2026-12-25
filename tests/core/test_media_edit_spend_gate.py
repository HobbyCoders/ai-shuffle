"""Editing, animating, extending and transforming media passes the same price
confirmation and daily cap as generating it.

Each case drives the real path: the ai-tools server a session gets, registered
as each engine registers it, called the way that engine calls a tool, with the
real resolver, budget table and price code. Only fal's answers, the Node worker
and the owner's permission prompt are fakes; nothing leaves the process.
"""
import asyncio
import base64
import hashlib
import json
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.core import fal_credential, generation_budget, spending_limits
from app.core.agent_types import PermissionResultAllow
from app.core.generation_operations import OPERATIONS
from app.core.generation_resolver import RunContext, bind_turn_context, clear_turn_context
from app.core.provider.fluid_tool_bridge import acp_bridge_deferred, register_recorded_sdk_servers
from app.mcp import ai_tools_sdk as sdk
from app.services import fal_pricing
from app.services.fal_schema import ModelSchema, ParamField, schema_from_input, schema_service
from app.services.generation_sources import EDIT_TOOLS
from tests.shared_fixtures import end_generation_jobs, own_generation_tasks, seed_session

SID = "media-edit-gate"
ALL_TOOLS = {key: True for row in sdk.TOOL_CONFIG_MAP.values() for key in row.get("config_keys", [row.get("config_key")])}
ENGINES = ("native", "claude", "antigravity")

# tool -> (call arguments, the setting that names its model, that model, its media field)
EDITS = {
    "editImage": ({"prompt": "add a hat", "image_path": "in.png"}, "IMAGE_EDIT_MODEL", "vendor/edit", "image_urls"),
    "generateWithReference": ({"prompt": "same hero", "reference_images": ["in.png", "two.png"]},
                              "IMAGE_EDIT_MODEL", "vendor/edit", "image_urls"),
    "imageToVideo": ({"prompt": "it waves", "image_path": "in.png"}, "I2V_MODEL", "vendor/image-to-video", "image_url"),
    "extendVideo": ({"video_path": "in.mp4"}, "VIDEO_MODEL", "vendor/extend", "video_url"),
    "audioToAudio": ({"audio_path": "in.wav"}, "AUDIO_TO_AUDIO_MODEL", "vendor/remix", "audio_url"),
    "imageTo3D": ({"image_path": "in.png"}, "IMAGE_TO_3D_MODEL", "vendor/mesh", "image_url"),
}


REAL_API_KEY = fal_credential.api_key  # the rig replaces it


# Models that make something from a prompt alone; each has a version for files.
TEXT_MODELS = {"fal-ai/nano-banana-2": "fal-ai/nano-banana-2/edit", "vendor/text-to-video": "vendor/image-to-video",
               "vendor/text-to-3d": "vendor/image-to-3d"}


def model_schema(endpoint, *extra):
    fields = [ParamField("prompt", is_primary_text=True)]
    if endpoint in TEXT_MODELS:
        return ModelSchema(endpoint, [*fields, *extra], "prompt")
    for name in ("image_url", "image_urls", "video_url", "audio_url"):
        if name in {media for *_, model, media in EDITS.values() if model == endpoint} or endpoint not in {
                model for *_, model, _ in EDITS.values()}:
            fields.append(ParamField(name, type="array" if name.endswith("s") else "file", is_file=not name.endswith("s")))
    return ModelSchema(endpoint, [*fields, *extra], "prompt")


class Rig:
    """One session's ai-tools server with fake fal answers."""

    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch, self.cwd = monkeypatch, tmp_path
        self.sent = []           # what reached the provider process
        self.reply = {"success": True, "image_url": "/api/generated-images/by-path?path=out.png", "file_path": "out.png"}
        self.rate = {"unit_price": "0.04", "unit": "image", "currency": "USD"}
        self.extra_fields = ()
        self.asked = AsyncMock(return_value=None)
        self.held = self.before_send = None
        for *_, params in EDIT_TOOLS.values():  # the Node worker inherits the app's environment
            monkeypatch.delenv(params or "FAL_KEY", raising=False)
        for name in {name for _, names, *_ in EDIT_TOOLS.values() for name in names} | {"VIDEO_DURATION", "VIDEO_ASPECT_RATIO"}:
            monkeypatch.delenv(name, raising=False)
        for name in ("in.png", "two.png", "in.mp4", "in.wav"):
            (tmp_path / name).write_bytes(b"x")

        async def submit(name, args, timeout, leaving, *, credential):
            if self.before_send:
                await self.before_send()
            leaving()
            self.sent.append((name, args))
            self.paid_with.append(credential)
            if self.held:
                await self.held.wait()
            return self.reply if "submit_unknown" in self.reply else {"result": dict(self.reply)}

        async def rows(endpoints, key, *, fresh=False):
            assert fresh, "an admitted price is fal's current rate"
            self.priced_with.append(key)
            if self.after_price:
                self.after_price()
            return {e: self.rate and {**self.rate, "endpoint_id": e} for e in endpoints}

        async def get_schema(endpoint, key=None, force=False):
            return model_schema(endpoint, *self.extra_fields)

        monkeypatch.setattr(sdk, "NodeWorker", lambda **kw: SimpleNamespace(submit=submit))
        monkeypatch.setattr(fal_pricing.rates, "rows", rows)
        monkeypatch.setattr(schema_service, "get_schema", get_schema)
        self.key = "fake"        # the fal key in Settings now; None is off
        self.paid_with, self.priced_with, self.after_price = [], [], None
        monkeypatch.setattr("app.core.fal_credential.is_enabled", lambda: True)
        monkeypatch.setattr("app.core.fal_credential.api_key", lambda user=None: self.key)

    def context(self, **kw):
        return replace(RunContext(session_id=SID, unattended=False, owner=True, requires_active_turn=True,
                                  turn_source="user", spend_prompt=self.asked), **kw)

    def registry(self, context, env=None):
        from fluid.tools.registry import ToolRegistry

        server = sdk.create_ai_tools_server(ALL_TOOLS, "unused", tool_env={"FAL_KEY": "fake", **(env or {})},
                                            tool_cwd=str(self.cwd), generation_context=context)
        registry = ToolRegistry()
        register_recorded_sdk_servers(registry, {"ai-tools": server})
        return registry

    async def call(self, tool, args=None, *, env=None, engine="native", context=None, bind=True, registry=None):
        from fluid.tools.mcp.bundled_server import _answer
        from fluid.tools.registry import ToolCtx

        given, setting, model, _ = EDITS[tool]
        context = context or self.context()
        registry = registry or self.registry(context, {setting: model} if env is None else env)
        if bind:
            bind_turn_context(SimpleNamespace(aih_generation_context=context), session_id=SID)
        name, args = f"mcp__ai-tools__{tool}", {**given, **(args or {})}
        ctx = ToolCtx(cwd=str(self.cwd))
        if engine == "native":
            text = (await registry.dispatch(name, args, ctx)).text
        elif engine == "claude":
            text = (await _answer(registry, ctx, {"op": "call", "name": name, "arguments": args}))["text"]
        else:
            text = (await _answer(registry, ctx, {"op": "call", "name": "CallTool", "arguments": {"name": name, "input": args}},
                                  call_through=acp_bridge_deferred()))["text"]
        return json.loads(text[text.index("{"):text.rindex("}") + 1])


@pytest.fixture
async def rig(monkeypatch, tmp_path):
    monkeypatch.setattr("app.core.wakeup_service._arm", lambda row, delay: None)  # a job's wake starts no turn here
    yield Rig(monkeypatch, tmp_path)
    await end_generation_jobs()
    from app.core.generation_resolver import turn_context

    clear_turn_context(SID, expected=turn_context(SID))


def spent():
    return Decimal(str(spending_limits.status()["spent_today_usd"]))


def test_every_media_tool_is_covered():
    assert set(EDITS) == {tool for op in OPERATIONS.values() if not op.native for tool in op.tools}


# ---- The two reported gaps, on every engine ----

@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("tool", EDITS)
async def test_an_edit_above_the_threshold_asks_first(rig, tool, engine):
    rig.rate["unit_price"] = "0.25"
    rig.asked.return_value = "Declined."
    output = await rig.call(tool, engine=engine)
    rig.asked.assert_awaited_once()
    assert rig.sent == [], "the edit ran without the owner's approval"
    assert output["status"] == "refused" and output["reason"] == "declined"
    assert spent() == 0


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("tool", EDITS)
async def test_an_edit_that_would_pass_the_daily_cap_does_not_run(rig, tool, engine):
    assert generation_budget.reserve("19.99")
    output = await rig.call(tool, engine=engine)
    assert rig.sent == [], "the edit ran past the daily cap"
    assert output["status"] == "refused" and output["reason"] == "daily_cap"


# ---- A paid edit whose call was cut off ----

@pytest.mark.parametrize("tool", EDITS)
async def test_a_paid_edit_is_found_though_fal_refuses_its_price_now(rig, monkeypatch, tool):
    seed_session(SID)
    rig.held = asyncio.Event()
    call = asyncio.create_task(rig.call(tool))
    while not rig.sent:
        await asyncio.sleep(0)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    rig.held.set()
    await asyncio.gather(*own_generation_tasks())

    async def refuses(items, key, **kw):
        return [{"endpoint_id": e, "status": "unavailable", "error": {"type": "invalid_input", "errors": [
            {"loc": ["body", "style"], "msg": "is required"}]}} for e, _ in items]
    monkeypatch.setattr(fal_pricing, "estimate", refuses)
    paid = spent()
    again = await rig.call(tool)
    assert again["status"] == "completed" and "Nothing new was submitted" in again["message"], again
    assert len(rig.sent) == 1 and spent() == paid


# ---- A call cut before its paid request left ("Send now", Stop) ----

GENERATED = {  # the other tools that buy at fal: a prompt alone, a text answer, a model that takes no prompt
    "generateVideo": {"prompt": "a robot", "source": "fal", "model": "vendor/text-to-video"},
    "runFalModel text": {"endpoint_id": "vendor/captions", "output_type": "text", "input": {"prompt": "what is it?", "image_url": "https://x.test/a.png"}},
    "runFalModel no prompt": {"endpoint_id": "vendor/upscale", "output_type": "image", "input": {"image_url": "https://x.test/a.png"}},
}


@pytest.mark.parametrize("engine", ["native", "claude"])
@pytest.mark.parametrize("cut", ["pricing", "sending", None])
@pytest.mark.parametrize("tool", [*EDITS, *GENERATED])
async def test_a_paid_tool_cut_before_it_sends_buys_nothing(rig, monkeypatch, tool, cut, engine):
    from app.db import generation_jobs as store
    from app.services.fal_catalog import CatalogModel, catalog_service
    from fluid.tools.mcp.bundled_server import _answer, _answering
    from fluid.tools.registry import ToolCtx

    async def get_schema(endpoint, key=None, force=False):
        if endpoint == "vendor/upscale":
            return ModelSchema(endpoint, [ParamField("image_url", type="file", is_file=True)], None)
        return model_schema(endpoint)

    async def find(model, key=None):
        kind = {"vendor/captions": "text", "vendor/upscale": "image"}.get(model, "video")
        return CatalogModel(model, model, "any", "", output_type=kind)

    monkeypatch.setattr(schema_service, "get_schema", get_schema)
    monkeypatch.setattr(catalog_service, "find", find)
    seed_session(SID)
    given, setting, model, _ = EDITS.get(tool) or (GENERATED[tool], "UNUSED", "", None)
    context = rig.context()
    registry = rig.registry(context, {setting: model})
    bind_turn_context(SimpleNamespace(aih_generation_context=context), session_id=SID)
    name, ctx, left = f"mcp__ai-tools__{tool.split()[0]}", ToolCtx(cwd=str(rig.cwd)), []

    async def ask():
        if engine == "native":
            return (await registry.dispatch(name, given, ctx)).text
        with _answering(lambda: bool(left)):  # what the bridge knows of a Claude Code CLI that closed its connection
            return (await _answer(registry, ctx, {"op": "call", "name": name, "arguments": given}))["text"]

    calling = asyncio.create_task(ask())

    def end():
        left.append(True)
        if engine == "native":
            calling.cancel()

    async def before_send():
        end()
        await asyncio.sleep(0.02)  # Node starts

    if cut == "pricing":
        rig.after_price = end
    elif cut == "sending":
        rig.before_send = before_send
    done = (await asyncio.gather(calling, return_exceptions=True))[0]
    while own := own_generation_tasks():
        await asyncio.gather(*own, return_exceptions=True)
        await asyncio.sleep(0)
    if cut:
        assert left and isinstance(done, asyncio.CancelledError), done
        assert (rig.sent, store.for_session(SID)) == ([], [])
    else:
        assert len(rig.sent) == 1 and rig.paid_with == ["fake"], done


# Jobs as the version before this one stored them: no version, and its own way
# of writing a request down (its own code, run on these calls). Whether one is
# the call made now cannot be told, so it is looked at before anything is bought.
SHA = " sha256:2d711642b726b04401627ca9fbac32f5"
WAVES = {"prompt": "it waves", "image_path": "in.png"}
VEO = "vendor/image-to-video"


def bought_before(tool="imageToVideo", model=VEO, options=None, prompt="it waves", job="paid-before", **row):
    from app.db import generation_jobs as store

    kind = {"editImage": "image", "generateWithReference": "image", "audioToAudio": "audio", "imageTo3D": "3d"}.get(tool, "video")
    choice = {"source": "fal", "account": "fal-ai", "worker": "local", "model": model,
              "options": {"duration": 5, "aspect_ratio": "16:9", "image_path": "in.png" + SHA} if options is None else options}
    asked = hashlib.sha256(json.dumps([kind, {**choice, "worker": None}, prompt], sort_keys=True).encode()).hexdigest()
    store.create({"id": job, "instance_id": "i", "session_id": SID, "tool": tool, "kind": kind, "endpoint": model, "request_id": f"r-{job}",
                  "status": "completed", "result": {"success": True, "image_url": f"/{job}.png"}, "created_at": time.time(),
                  "spec": {"choice": choice, "price": {"currency": "USD", "unit": "item", "amount": "0.5", "total": "0.5", "status": "estimated"},
                           "raw": True, "asked": asked}, **row})


async def shown(rig, job="paid-before", context=None):
    """The agent shows a job with getGeneration."""
    from fluid.tools.registry import ToolCtx

    context = context or rig.context()
    bind_turn_context(SimpleNamespace(aih_generation_context=context), session_id=SID)
    text = (await rig.registry(context).dispatch("mcp__ai-tools__getGeneration", {"job_id": job}, ToolCtx(cwd=str(rig.cwd)))).text
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


@pytest.fixture
def video(rig):
    seed_session(SID)
    rig.rate["unit_price"] = "0.25"  # a run the owner has to approve
    rig.extra_fields = (ParamField("duration", type="enum", enum=["5", "10"], default="5"), ParamField("aspect_ratio", default="16:9"))
    return rig


@pytest.mark.parametrize("stored,call", [
    ({}, {}),  # the same request: main stored 5 where this version stores "5"
    ({"model": "vendor/other/image-to-video"}, {}),
    ({}, {"duration": 10}),
    ({}, {"prompt": "it sleeps"}),
    # Main put a text whose name it took for a file in the options, and no prompt.
    ({"tool": "runFalModel", "options": {"scene": "it waves", "image_url": "https://example.invalid/a.png"}, "prompt": ""}, {}),
], ids=["same", "another model", "an extra argument", "another prompt", "the prompt in the options"])
async def test_a_job_from_before_the_update_is_shown_before_anything_is_bought(video, stored, call):
    bought_before(**stored)
    held = await video.call("imageToVideo", call)
    assert held["status"] == "refused" and held["reason"] == "interrupted_job" and [j["job_id"] for j in held["jobs"]] == ["paid-before"]
    for fact in ("Nothing was submitted", "paid-before", stored.get("model", VEO), "completed", "$0.5", "already paid for", "getGeneration"):
        assert fact in held["error"], held["error"]
    assert ("this same prompt" in held["error"]) == ("prompt" not in stored and "prompt" not in call)
    assert "image_url" not in held and "result" not in held, "never another job's file as the answer to this call"
    video.asked.assert_not_awaited()
    assert video.sent == [] and spent() == 0
    found = await shown(video)
    assert found["status"] == "completed" and found["result"]["image_url"] == "/paid-before.png"
    ran = await video.call("imageToVideo", call)
    assert ran["status"] == "completed" and len(video.sent) == 1 and spent() == Decimal("0.25"), "looked at, so the call runs"


@pytest.mark.parametrize("row", [
    {"tool": "editImage"}, {"session_id": "another-chat"}, {"api_user_id": "someone"}, {"told": True}, {"status": "failed", "error": "no face"},
    {"requested_by": "worker-b"}], ids=str)
async def test_a_call_is_not_held_back_for_a_job_that_is_none_of_its_business(video, row):
    seed_session("another-chat")
    bought_before(**row)
    assert (await video.call("imageToVideo"))["status"] == "completed" and len(video.sent) == 1


async def test_two_jobs_from_before_the_update_are_one_step(video):
    bought_before(job="first")
    bought_before(job="second", model="vendor/other")
    held = await video.call("imageToVideo")
    assert "2 video jobs" in held["error"] and {j["job_id"] for j in held["jobs"]} == {"first", "second"}
    await shown(video, "first")
    assert [j["job_id"] for j in (await video.call("imageToVideo"))["jobs"]] == ["second"], "that one may be the paid one"
    await shown(video, "second")
    assert (await video.call("imageToVideo"))["status"] == "completed" and len(video.sent) == 1


async def test_a_job_that_is_gone_or_cannot_be_looked_at_never_blocks_the_chat(video):
    from app.db import generation_jobs as store

    bought_before(job="gone")
    assert (await video.call("imageToVideo"))["reason"] == "interrupted_job"
    store.delete("gone")
    assert (await shown(video, "gone"))["status"] == "refused"
    assert (await video.call("imageToVideo"))["status"] == "completed"
    # An agent without getGeneration can only ask again: twice, then the call runs.
    bought_before(job="unseen")
    assert [(await video.call("imageToVideo")).get("reason") for _ in range(3)] == ["interrupted_job", "interrupted_job", None]
    assert (await video.call("imageToVideo", {"prompt": "it sleeps"}))["reason"] == "interrupted_job", "that is another request"


async def test_an_unattended_call_is_held_back_the_same_way(video):
    video.rate["unit_price"] = "0.04"
    context = video.context(unattended=True, spend_prompt=None)
    bought_before()
    assert (await video.call("imageToVideo", context=context))["reason"] == "interrupted_job"
    assert video.sent == [] and spent() == 0
    await shown(video, context=context)
    assert (await video.call("imageToVideo", context=context))["status"] == "completed"


async def test_an_approval_is_not_used_up_by_a_job_from_before_the_update(video):
    context = video.context(spend_prompt=None)
    receipt = (await video.call("imageToVideo", context=context))["retry"]
    bought_before()
    assert (await video.call("imageToVideo", receipt, context=context))["reason"] == "interrupted_job" and video.sent == []
    await shown(video, context=context)
    assert (await video.call("imageToVideo", receipt, context=context))["status"] == "completed" and len(video.sent) == 1


async def test_an_option_the_model_does_not_declare_is_refused_whatever_was_bought_before(video):
    bought_before("imageTo3D", "vendor/mesh", {"image_path": "in.png" + SHA}, "Image to 3D")
    refused = await video.call("imageTo3D", {"topology": "quad"})
    assert "does not declare topology" in refused["error"] and "jobs" not in refused and "job" not in refused


async def test_a_job_of_this_version_answers_only_its_own_request(rig):
    """One model stood for another in the version before: never here."""
    seed_session(SID)
    rig.held = asyncio.Event()
    call = asyncio.create_task(rig.call("editImage", {"model": "fal-ai/nano-banana-pro/edit"}))
    while not rig.sent:
        await asyncio.sleep(0)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    rig.held.set()
    await asyncio.gather(*own_generation_tasks())
    other = await rig.call("editImage", {"model": "google/nano-banana-3/edit"})
    assert other["status"] == "completed" and "message" not in other and [args["model"] for _, args in rig.sent] == [
        "fal-ai/nano-banana-pro/edit", "google/nano-banana-3/edit"]
    assert "Nothing new was submitted" in (await rig.call("editImage", {"model": "fal-ai/nano-banana-pro/edit"}))["message"]


@pytest.mark.parametrize("label_first", [False, True], ids=["none, then the label", "the label, then none"])
@pytest.mark.parametrize("tool,op", [(op.tools[0], op) for op in OPERATIONS.values() if op.tools and op.tools[0] in (
    "extendVideo", "audioToAudio", "imageTo3D")], ids=lambda value: value if isinstance(value, str) else "")
async def test_no_prompt_is_another_request_than_a_prompt_like_the_tools_label(rig, tool, op, label_first):
    seed_session(SID)
    first, other = ({"prompt": op.label}, {}) if label_first else ({}, {"prompt": op.label})
    rig.held = asyncio.Event()
    call = asyncio.create_task(rig.call(tool, first))
    while not rig.sent:
        await asyncio.sleep(0)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    rig.held.set()
    await asyncio.gather(*own_generation_tasks())
    assert "message" not in await rig.call(tool, other)
    assert [args["input"].get("prompt") for _, args in rig.sent] == [first.get("prompt"), other.get("prompt")]
    assert "Nothing new was submitted" in (await rig.call(tool, first))["message"] and len(rig.sent) == 2


async def test_an_edit_of_a_changed_file_is_another_request_though_fal_refuses_it(rig, monkeypatch):
    seed_session(SID)
    rig.held = asyncio.Event()
    call = asyncio.create_task(rig.call("editImage"))
    while not rig.sent:
        await asyncio.sleep(0)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)
    rig.held.set()
    await asyncio.gather(*own_generation_tasks())
    (rig.cwd / "in.png").write_bytes(b"another picture")
    monkeypatch.setattr(fal_pricing, "quote", AsyncMock(side_effect=ValueError("fal.ai refuses style.")))
    again = await rig.call("editImage")
    assert again["status"] == "refused" and "refuses style" in again["error"] and "job" not in again


# ---- The rest of the guard, unchanged from generating ----

@pytest.mark.parametrize("tool", EDITS)
async def test_an_approved_edit_runs_once_on_the_chosen_model(rig, tool):
    rig.rate["unit_price"] = "0.25"
    output = await rig.call(tool)
    rig.asked.assert_awaited_once()
    given, _, model, _ = EDITS[tool]
    # One provider call, with the call's own arguments and the owner's model.
    assert len(rig.sent) == 1 and rig.sent[0][0] == tool
    sent = rig.sent[0][1]
    assert sent["input"].get("prompt") == given.get("prompt") and sent["model"] == model
    assert all(sent[name] == value for name, value in given.items() if name != "prompt")
    assert output["status"] == "completed" and output["choice"]["model"] == model
    assert output["result"]["image_url"] and spent() == Decimal("0.25"), "reserved once, not twice"


@pytest.mark.parametrize("tool", EDITS)
async def test_a_cheap_edit_runs_without_asking(rig, tool):
    output = await rig.call(tool)
    assert output["status"] == "completed" and len(rig.sent) == 1 and spent() == Decimal("0.04")
    rig.asked.assert_not_awaited()


async def test_a_named_model_is_used_and_a_remembered_generation_pick_is_not(rig):
    pick = {"image": {"source": "fal", "model": "vendor/text-to-image"}}
    context = rig.context(remembered_choices=pick, last_choices=pick, job_choices=pick)
    await rig.call("editImage", context=context)
    await rig.call("editImage", {"model": "vendor/other-edit"}, context=context)
    assert [args["model"] for _, args in rig.sent] == ["vendor/edit", "vendor/other-edit"]


async def test_a_missing_source_is_refused_before_anyone_is_asked(rig):
    rig.rate["unit_price"] = "0.25"
    output = await rig.call("editImage", {"image_path": "gone.png"})
    assert output["status"] == "refused" and "gone.png" in output["error"]
    rig.asked.assert_not_awaited()
    assert rig.sent == [] and spent() == 0


async def test_a_price_raised_while_the_owner_decides_is_not_submitted(rig):
    rig.rate["unit_price"] = "0.25"

    async def approve(*_):
        rig.rate["unit_price"] = "0.50"

    output = await rig.call("editImage", context=rig.context(spend_prompt=approve))
    assert output["reason"] == "price_changed" and rig.sent == [] and spent() == 0


@pytest.mark.parametrize("unattended,reason", [(False, "price_unavailable"), (True, "stored_choice_unpriced")])
async def test_an_edit_without_a_price_never_runs(rig, unattended, reason):
    rig.rate = None
    output = await rig.call("editImage", context=rig.context(unattended=unattended))
    assert output["reason"] == reason and output["price"]["status"] == "unknown"
    assert rig.sent == [] and spent() == 0


async def test_an_edit_billed_by_usage_needs_the_owners_approval(rig):
    rig.rate = {"unit_price": "0.001", "unit": "compute seconds", "currency": "USD"}
    rig.asked.return_value = "Declined."
    assert (await rig.call("imageTo3D"))["reason"] == "declined" and rig.sent == []
    rig.asked.return_value = None
    assert (await rig.call("imageTo3D"))["unpriced_approved"] is True and len(rig.sent) == 1


async def test_without_a_prompt_an_edit_needs_the_receipt(rig):
    rig.rate["unit_price"] = "0.25"
    context = rig.context(spend_prompt=None)
    first = await rig.call("editImage", context=context)
    assert first["status"] == "needs-confirmation" and rig.sent == []
    assert (await rig.call("editImage", {"confirmed": True}, context=context))["status"] == "needs-confirmation"
    retry = first["retry"]
    # The receipt is for the file it was issued for.
    assert (await rig.call("editImage", {**retry, "image_path": "two.png"}, context=context))["status"] == "needs-confirmation"
    assert rig.sent == [] and spent() == 0
    again = await rig.call("editImage", context=context)
    retry = {key: again["retry"][key] for key in ("model", "confirmed", "confirmation_token")}
    assert (await rig.call("editImage", retry, context=context))["status"] == "completed"
    assert (await rig.call("editImage", retry, context=context))["status"] == "needs-confirmation"
    assert len(rig.sent) == 1


# ---- Unattended and background turns ----

@pytest.mark.parametrize("engine", ENGINES)
async def test_an_unattended_edit_never_asks_and_stays_under_the_threshold(rig, engine):
    context = rig.context(unattended=True, turn_source="automation", spend_prompt=None)
    assert (await rig.call("imageToVideo", engine=engine, context=context))["status"] == "completed"
    rig.rate["unit_price"] = "0.25"
    output = await rig.call("imageToVideo", {"confirmed": True, "confirmation_token": "x" * 32}, engine=engine, context=context)
    assert output["status"] == "skipped" and output["reason"] == "needs_confirmation"
    assert "confirmation_token" not in output and len(rig.sent) == 1


async def test_an_unattended_edit_runs_only_the_model_chosen_in_settings(rig):
    context = rig.context(unattended=True, turn_source="wakeup", spend_prompt=None)
    assert (await rig.call("editImage", {"model": "vendor/other"}, context=context))["reason"] == "named_choice_differs_from_stored"
    none_saved = await rig.call("editImage", env={}, context=context)
    assert none_saved["reason"] == "no_stored_choice" and "Settings" in none_saved["message"]
    assert rig.sent == []


async def test_an_edit_between_turns_is_skipped(rig):
    output = await rig.call("editImage", bind=False)
    assert output["reason"] == "no_active_turn" and rig.sent == []


# ---- Failures, routing and the ChatGPT plan ----

@pytest.mark.parametrize("reply", [{"success": False, "error": "boom"}, {"submit_unknown": True, "error": "worker died"}])
async def test_a_failed_edit_keeps_its_reservation_like_a_failed_generation(rig, reply):
    # The provider may have billed it, so the day keeps counting it.
    rig.reply = reply
    output = await rig.call("editImage")
    assert output["status"] == "failed" and "Do not call again" in output["result"]["error"]
    assert spent() == Decimal("0.04") and len(rig.sent) == 1


async def test_a_cancelled_edit_is_counted_once_and_blocks_nothing(rig):
    seed_session(SID)  # a job whose chat is gone is dropped
    rig.held = asyncio.Event()
    call = asyncio.create_task(rig.call("editImage"))
    while not rig.sent:
        await asyncio.sleep(0.01)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert spent() == Decimal("0.04")
    rig.held.set()  # the submission itself was not cancelled
    while own := own_generation_tasks():  # until the job has ended and the chat was told
        await asyncio.gather(*own)
    again = await rig.call("editImage")
    assert again["status"] == "completed" and "Nothing new was submitted" in again["message"]
    assert len(rig.sent) == 1 and spent() == Decimal("0.04"), "the same edit is the one already paid for"
    other = await rig.call("editImage", {"prompt": "add a scarf"})
    assert other["status"] == "completed" and len(rig.sent) == 2 and spent() == Decimal("0.08")


@pytest.mark.parametrize("tool,configured", [("editImage", "fal-ai/nano-banana-2"), ("imageToVideo", "vendor/text-to-video"),
                                             ("imageTo3D", "vendor/text-to-3d")])
async def test_a_text_models_version_for_files_is_priced_shown_and_run(rig, tool, configured):
    rig.rate["unit_price"] = "0.25"
    output = await rig.call(tool, env={EDITS[tool][1]: configured})
    _, candidate, _ = rig.asked.await_args.args
    assert candidate.model == output["choice"]["model"] == rig.sent[0][1]["model"] == TEXT_MODELS[configured]


@pytest.mark.parametrize("field,used", [("scale", False), ("instruction", True)])
async def test_a_prompt_the_model_cannot_take_is_said_to_be_unused(rig, monkeypatch, field, used):
    schema = schema_from_input("vendor/edit", {"type": "object", "properties": {"image_url": {"type": "string"}, field: {"type": "string" if used else "integer"}}})
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    output = await rig.call("editImage")
    assert output["status"] == "completed" and rig.sent[0][1]["input"] == ({field: "add a hat"} if used else {})
    assert ("the prompt is not used" in (output.get("message") or "")) is not used


async def test_several_references_need_a_model_that_takes_them(rig, monkeypatch):
    fields = {"fal-ai/flux-pro/kontext": ParamField("image_url", type="file", is_file=True),
              "fal-ai/flux-pro/kontext/multi": ParamField("image_urls", type="array")}

    async def get_schema(endpoint, key=None, force=False):
        return ModelSchema(endpoint, [ParamField("prompt", is_primary_text=True), fields[endpoint]], "prompt")

    monkeypatch.setattr(schema_service, "get_schema", get_schema)
    # Nobody chose a model: the tool's own default follows the call.
    await rig.call("generateWithReference", env={})
    await rig.call("generateWithReference", {"reference_images": ["in.png"]}, env={})
    assert [args["model"] for _, args in rig.sent] == ["fal-ai/flux-pro/kontext/multi", "fal-ai/flux-pro/kontext"]
    # A chosen one is never swapped for another.
    output = await rig.call("generateWithReference", env={"IMAGE_EDIT_MODEL": "fal-ai/flux-pro/kontext"})
    assert output["status"] == "refused" and "takes one source image; 2 were given" in output["error"] and len(rig.sent) == 2


@pytest.mark.parametrize("model", ["vendor/edit", "fal-ai/nano-banana-2/edit"])
async def test_more_references_than_the_tool_takes_are_refused_before_a_price(rig, model):
    names = [f"{n}.png" for n in range(15)]
    for name in names:
        (rig.cwd / name).write_bytes(b"x")
    output = await rig.call("generateWithReference", {"reference_images": names, "model": model})
    assert output["status"] == "refused" and "at most 14 images; 15 were given" in output["error"]
    assert rig.sent == rig.priced_with == []
    assert (await rig.call("generateWithReference", {"reference_images": names[:14], "model": model}))["status"] == "completed"


async def test_the_approval_is_for_the_very_request_that_runs(rig, monkeypatch):
    """Its defaults, what is left out and the file's digest; what fal declares
    by the time the owner answers changes nothing."""
    from app.core import generation_confirmations

    def upscaler(scale):
        return schema_from_input("vendor/edit", {"type": "object", "required": ["image_url"], "properties": {
            "image_url": {"type": "string"}, "scale": {"type": "integer", "default": scale}}})

    get_schema = AsyncMock(return_value=upscaler(4))
    monkeypatch.setattr(schema_service, "get_schema", get_schema)
    asked = {}

    async def route(request, _ask):
        asked.update(request)
        get_schema.return_value = upscaler(2)
        return PermissionResultAllow()

    monkeypatch.setattr("app.core.provider_agent_approvals.route_permission", route)
    rig.rate["unit_price"] = "0.25"

    async def on_the_prompt(kind, candidate, prompt):
        return await generation_confirmations.ask_on_prompt(SID, "p", kind, candidate, prompt)

    output = await rig.call("editImage", context=rig.context(spend_prompt=on_the_prompt))
    unused = "vendor/edit takes no text, so the prompt is not used."
    assert asked["title"].endswith(unused) and asked["tool_input"]["note"] == unused
    assert asked["tool_input"]["options"] == {"scale": 4, "image_path": "in.png" + SHA} == output["choice"]["options"]
    assert rig.sent[0][1]["input"] == {"scale": 4} and output["message"] == unused


async def test_an_unset_length_is_priced_at_the_models_default(rig):
    rig.rate = {"unit_price": "0.01", "unit": "second", "currency": "USD"}
    rig.extra_fields = (ParamField("duration", type="integer", default=5, minimum=3, maximum=15,
                                   description="Duration of the video in seconds"),)
    assert (await rig.call("extendVideo"))["price"]["total"] == "0.05"


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("tool", ["editImage", "generateWithReference"])
async def test_an_edit_on_the_chatgpt_plan_is_free_and_never_asks(rig, monkeypatch, tool, engine):
    from app.core.provider import subscription_images as sub

    plan = AsyncMock(return_value={"content": [{"type": "text", "text": json.dumps({"success": True, "image_url": "/plan"})}]})
    monkeypatch.setattr(sub, "run", plan)
    rig.rate = None
    assert generation_budget.reserve("20")  # nothing is left under the cap
    output = await rig.call(tool, env={"IMAGE_EDIT_MODEL": sub.SUBSCRIPTION_IMAGE_MODEL}, engine=engine)
    assert output["success"] is True and output["image_url"] == "/plan"
    plan.assert_awaited_once()
    rig.asked.assert_not_awaited()
    assert rig.sent == [] and spent() == Decimal("20")


# ---- One normalized request is both quoted and submitted ----

KLING = "fal-ai/kling-video/v3/image-to-video"
DURATION = ParamField("duration", type="enum", enum=["5", "10"], default="5", description="Duration of the video in seconds")


@pytest.mark.parametrize("given,total,sent", [({}, "0.60", "5"), ({"duration": 3}, "0.60", "5"), ({"duration": 7}, "1.20", "10"),
                                              ({"duration": "10"}, "1.20", "10"), ({"duration": 6.0}, "1.20", "10")])
async def test_the_length_quoted_is_the_length_submitted(rig, given, total, sent):
    rig.rate = {"unit_price": "0.12", "unit": "second", "currency": "USD"}
    rig.extra_fields = (DURATION, ParamField("aspect_ratio", default="16:9"))
    output = await rig.call("imageToVideo", given, env={"I2V_MODEL": KLING})
    assert Decimal(output["price"]["total"]) == Decimal(total) == spent()
    assert rig.sent[0][1]["input"]["duration"] == sent == output["choice"]["options"]["duration"]


@pytest.mark.parametrize("declared,made", [
    ({"type": "integer", "minimum": 3, "maximum": 15, "default": 6}, 15), ({"type": "string", "enum": ["4s", "6s", "8s"]}, "8s"),
    ({"type": "string", "const": "8s", "default": "8s"}, "8s"), ({"anyOf": [{"type": "integer", "maximum": 12}, {"type": "null"}]}, 12),
    ({"anyOf": [{"type": "string", "const": "8s"}, {"type": "null"}]}, "8s"), ({"anyOf": [{"const": "4s"}, {"const": "8s"}]}, "8s"),
    ({"anyOf": [{"$ref": "#/components/schemas/Length"}, {"type": "null"}]}, "8s")])
async def test_a_length_past_the_longest_runs_the_longest_and_says_so(rig, monkeypatch, declared, made):
    seconds = int(str(made).rstrip("s"))
    rig.rate = {"unit_price": "0.12", "unit": "second", "currency": "USD"}
    schema = schema_from_input("vendor/image-to-video", {"type": "object", "properties": {"prompt": {"type": "string"}, "image_url": {"type": "string"},
                               "duration": {**declared, "description": "Duration of the video in seconds"}},
                               "components": {"schemas": {"Length": {"type": "string", "const": "8s"}}}})
    monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=schema))
    output = await rig.call("imageToVideo", {"duration": 20})
    said = f"does not make a video of 20 seconds, so this one is {seconds} seconds"
    _, candidate, _ = rig.asked.await_args.args
    assert said in candidate.notice and said in candidate.price["basis"] and said in output["message"]
    assert rig.sent[0][1]["input"]["duration"] == made and Decimal(output["price"]["total"]) == Decimal("0.12") * seconds == spent()
    assert (await rig.call("imageToVideo", {"duration": seconds})).get("message") in (None, ""), "nothing was changed"


@pytest.mark.parametrize("duration", [5.5, "5.5", 0, -5, True, "long", [5], float("nan")])
async def test_a_length_that_is_not_whole_seconds_is_refused(rig, duration):
    rig.extra_fields = (DURATION,)
    output = await rig.call("imageToVideo", {"duration": duration}, env={"I2V_MODEL": KLING})
    assert output["status"] == "refused" and "whole number of seconds" in output["error"]
    rig.asked.assert_not_awaited()
    assert rig.sent == [] and spent() == 0


@pytest.mark.parametrize("tool,extra", [
    ("imageToVideo", {"resolution": "1080p"}), ("imageToVideo", {"generate_audio": True}),
    ("imageToVideo", {"extra_params": {"num_videos": 4}}), ("editImage", {"number_of_images": 4}),
    ("editImage", {"image_size": "4K"}), ("generateWithReference", {"number_of_images": 4}),
    ("extendVideo", {"duration": 15}), ("audioToAudio", {"extra_params": {"duration": 600}}),
    ("imageTo3D", {"target_polycount": 300000}), ("imageTo3D", {"topology": "quad"}), ("imageTo3D", {"enable_pbr": True}),
])
async def test_an_argument_the_quote_does_not_carry_is_refused(rig, tool, extra):
    output = await rig.call(tool, extra)
    assert output["status"] == "refused" and next(iter(extra)) in output["error"]
    assert rig.sent == [] and spent() == 0


async def test_3d_options_the_model_declares_are_approved_and_sent(rig):
    rig.rate["unit_price"] = "0.25"
    rig.extra_fields = (ParamField("topology", type="enum", enum=["quad", "triangle"]), ParamField("enable_pbr", type="boolean"))
    given = {"topology": "quad", "enable_pbr": True}
    output = await rig.call("imageTo3D", given)
    _, candidate, _ = rig.asked.await_args.args
    assert output["status"] == "completed"
    assert given.items() <= candidate.options.items() and given.items() <= rig.sent[0][1]["input"].items()
    refused = await rig.call("imageTo3D", {"topology": "hexagon"})
    assert refused["status"] == "refused" and "quad, triangle" in refused["error"] and len(rig.sent) == 1


async def test_waiting_for_the_result_is_the_apps_option_not_the_models(rig):
    assert (await rig.call("imageTo3D", {"wait_for_completion": False}))["status"] == "completed"
    assert "wait_for_completion" not in json.dumps(rig.sent)


async def test_a_length_the_model_does_not_declare_is_refused(rig):
    output = await rig.call("imageToVideo", {"duration": 10})
    assert output["status"] == "refused" and "duration" in output["error"] and rig.sent == []


async def test_saved_options_are_quoted_and_only_the_quoted_ones_are_sent(rig):
    rig.extra_fields = (ParamField("num_images", type="integer", default=1),)
    env = {"IMAGE_EDIT_MODEL": "vendor/edit", "IMAGE_EDIT_MODEL_PARAMS": json.dumps({"num_images": 2, "undeclared": "4K"})}
    output = await rig.call("editImage", env=env)
    assert output["price"]["total"] == "0.08"
    assert rig.sent[0][1]["input"] == {"prompt": "add a hat", "num_images": 2}


# ---- Approval is for the file's contents ----

@pytest.mark.parametrize("tool,name", [("editImage", "in.png"), ("generateWithReference", "two.png"), ("extendVideo", "in.mp4"),
                                       ("audioToAudio", "in.wav")])
async def test_a_file_replaced_while_the_owner_decides_is_not_submitted(rig, tool, name):
    rig.rate["unit_price"] = "0.25"

    async def approve(*_):
        (rig.cwd / name).write_bytes(b"other")

    output = await rig.call(tool, context=rig.context(spend_prompt=approve))
    assert output["status"] == "refused" and "changed" in output["error"] and name in output["error"]
    assert rig.sent == [] and spent() == 0


async def test_a_receipt_does_not_cover_a_replaced_file(rig):
    rig.rate["unit_price"] = "0.25"
    context = rig.context(spend_prompt=None)
    first = await rig.call("editImage", context=context)
    (rig.cwd / "in.png").write_bytes(b"other")
    retry = first["retry"]
    output = await rig.call("editImage", retry, context=context)
    assert output["status"] == "refused" and "changed" in output["error"] and "in.png" in output["error"]
    assert rig.sent == [] and spent() == 0


async def test_a_file_replaced_at_the_last_moment_is_not_submitted(rig, monkeypatch):
    real = generation_budget.reserve

    def reserve(amount):
        (rig.cwd / "in.png").write_bytes(b"other")
        return real(amount)

    monkeypatch.setattr(generation_budget, "reserve", reserve)
    output = await rig.call("editImage")
    assert output["status"] == "refused" and "changed" in output["error"] and rig.sent == []


# ---- A warm session follows Settings ----

@pytest.mark.parametrize("changed,reconnects", [
    ({}, False), ({"i2v_model": "vendor/new-image-to-video"}, True), ({"video_duration": "10"}, True),
])
async def test_a_warm_session_is_rebuilt_when_the_media_settings_change(rig, monkeypatch, tmp_path, changed, reconnects):
    from app.core import environment, fal_credential, query_options
    from app.core.session_pool import SessionState, requires_reconnect

    saved = {"i2v_model": "vendor/image-to-video"}
    monkeypatch.setattr(environment.database, "get_system_setting", lambda name, *a: saved.get(name))
    monkeypatch.setattr(fal_credential, "api_key", lambda *a: "fake")
    monkeypatch.setattr(query_options, "get_security_instructions", lambda *a, **kw: "")
    monkeypatch.setattr(query_options, "_ai_tools_available", lambda *a, **kw: True)
    envs = []

    def servers(**kw):
        envs.append(kw["tool_env"])
        return {}

    monkeypatch.setattr(query_options, "_build_mcp_servers_dict_with_ai_tools", servers)
    profile = {"id": "p", "config": {"model": "claude-sonnet-4-5", "cwd": str(tmp_path), "tools_preset": "claude_code"}}

    def turn():
        return query_options.build_options_from_profile(profile=profile)[0]

    state = SessionState(adapter=SimpleNamespace(), connect_options=turn())
    saved.update(changed)
    second = turn()
    assert requires_reconnect(state, second) is reconnects
    assert "vendor/" not in second.aih_ai_tools_credential_fingerprint
    # The pool keeps the first turn's tools unless it reconnects.
    media = {k: v for k, v in envs[1 if reconnects else 0].items() if k.startswith(("I2V_", "VIDEO_"))}
    rig.extra_fields = (ParamField("duration", type="integer", default=5),)
    monkeypatch.setitem(EDITS, "imageToVideo", (EDITS["imageToVideo"][0], "I2V_MODEL", saved["i2v_model"], "image_url"))
    await rig.call("imageToVideo", env=media)
    assert rig.sent[0][1]["model"] == saved["i2v_model"]
    assert rig.sent[0][1]["input"]["duration"] == int(saved.get("video_duration", 5))


# ---- Inline media stays out of every result ----

INLINE = "data:audio/wav;base64," + base64.b64encode(bytes(range(256)) * 256).decode()  # 64 KiB of audio


async def test_inline_audio_survives_the_display_cut(rig):
    from app.core.query_streaming import truncate_large_payload

    rig.reply = {"success": True, "audio_url": "/api/generated-audio/by-path?path=out.wav", "filename": "out.wav"}
    output = await rig.call("audioToAudio", {"audio_path": INLINE})
    assert rig.sent[0][1]["audio_path"] == INLINE
    shown = truncate_large_payload([{"type": "text", "text": json.dumps(output, indent=2)}], tool_name="mcp__ai-tools__audioToAudio")
    output["choice"]["worker"] = "worker-a"
    assert len(shown) < 2000
    # frontend/src/lib/utils/media.test.ts reads the player from this same result.
    assert json.loads(shown)["result"] == output["result"]
    assert output == json.loads((Path(__file__).parents[1] / "fixtures" / "media_edit_result.json").read_text())


async def test_inline_audio_stays_out_of_the_approval_and_the_retry(rig):
    rig.rate["unit_price"] = "0.25"
    rig.asked.return_value = "Declined."
    refused = await rig.call("audioToAudio", {"audio_path": INLINE})
    _, candidate, _ = rig.asked.await_args.args
    waiting = await rig.call("audioToAudio", {"audio_path": INLINE}, context=rig.context(spend_prompt=None))
    assert waiting["status"] == "needs-confirmation"
    for text in (json.dumps(refused), json.dumps(waiting), json.dumps(candidate.choice())):
        assert "base64" not in text and "sha256:" in text and len(text) < 3000
    retry = waiting["retry"]
    other = await rig.call("audioToAudio", {"audio_path": INLINE + "AAAA", **retry}, context=rig.context(spend_prompt=None))
    assert other["status"] == "needs-confirmation" and rig.sent == []


# ---- What the agent is told ----

@pytest.fixture
def generating(rig, monkeypatch):
    from app.services.fal_catalog import CatalogModel, catalog_service

    monkeypatch.setattr(catalog_service, "_cache", [
        CatalogModel(f"vendor/{name}", name, f"text-to-{kind}", "", output_type=kind)
        for name, kind in (("picture", "image"), ("clip", "video"), ("sound", "audio"), ("figure", "3d"))])
    monkeypatch.setattr(catalog_service, "_last_refresh", time.time())
    monkeypatch.setattr(spending_limits, "owner_timezone", lambda: (ZoneInfo("America/New_York"), "America/New_York"))
    monkeypatch.setitem(EDITS, "generateImage", ({"prompt": "a hat", "source": "fal", "model": "vendor/picture"}, "IMAGE_MODEL",
                                                "vendor/picture", "image_url"))
    return rig


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("tool", ["editImage", "generateImage"])
async def test_the_cap_refusal_says_the_price_the_setting_and_the_reset(generating, tool, engine):
    assert generation_budget.reserve("19.99")
    output = await generating.call(tool, engine=engine)
    reset = spending_limits.day_window()[2].astimezone(ZoneInfo("America/New_York"))
    assert output["reason"] == "daily_cap" and output["error"] == (
        "Not started: the daily spending cap was reached. This run is estimated at $0.04, and $19.99 of today's $20.00 limit "
        "is already spent or reserved. Nothing was submitted or charged. Tell the user they can wait for the reset at "
        f"{reset:%Y-%m-%d %H:%M} (America/New_York), or change Limit per day in Settings > Usage > Spending. "
        "Do not call again before then unless they say the limit was changed.")
    assert generating.sent == []


async def test_the_cap_refusal_of_an_unbounded_run_claims_no_estimate(generating):
    generating.rate = {"unit_price": "0.02", "unit": "compute seconds", "currency": "USD"}
    assert generation_budget.reserve("19.99")
    output = await generating.call("imageTo3D")
    assert output["reason"] == "daily_cap" and "This run's total is not known in advance" in output["error"]


PIN = "Settings > Default models > Generation catalog > fal.ai models"


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("tool,where", [
    ("generateImage", "Settings > Default models > Images"), ("editImage", f"{PIN} (pin one for image editing)"),
    ("imageToVideo", f"{PIN} (pin one for image to video)"), ("extendVideo", None),
])
async def test_the_unpriced_refusal_says_why_and_where_to_choose(generating, tool, where, engine):
    generating.rate = None
    output = await generating.call(tool, engine=engine)
    model = EDITS[tool][2]
    choose = f"name one in the request, or choose one in {where}" if where else "name one in the request"
    assert output["reason"] == "price_unavailable" and output["error"] == (
        f"Not started: {model} has no known price (fal lists no price for this model), and nothing runs without one. "
        f"Nothing was submitted or charged. Tell the user to use a model with a known price: {choose}.")
    assert generating.sent == []


@pytest.mark.parametrize("tool,where", [("editImage", PIN), ("extendVideo", None)])
async def test_an_unattended_unpriced_edit_names_the_control_that_exists(generating, tool, where):
    generating.rate = None
    context = generating.context(unattended=True, turn_source="automation", spend_prompt=None)
    message = (await generating.call(tool, context=context))["message"]
    assert "has no known price" in message and "Nothing was submitted" in message
    assert where in message if where else "Settings" not in message and "in a chat" in message


# ---- A negative prompt still works ----

NEGATIVE = ParamField("negative_prompt", type="string", default="low quality")


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("tool", ["imageToVideo", "extendVideo"])
async def test_a_negative_prompt_is_approved_and_sent(rig, tool, engine):
    rig.rate["unit_price"], rig.extra_fields = "0.25", (NEGATIVE,)
    given, setting, model, _ = EDITS[tool]
    env = {setting: model, "I2V_MODEL_PARAMS": json.dumps({"negative_prompt": "saved"})}
    output = await rig.call(tool, {"negative_prompt": "blurry, watermark"}, engine=engine, env=env)
    _, candidate, _ = rig.asked.await_args.args
    assert output["status"] == "completed"
    assert candidate.options["negative_prompt"] == output["choice"]["options"]["negative_prompt"] == "blurry, watermark"
    assert rig.sent[0][1]["input"]["negative_prompt"] == "blurry, watermark"
    assert "saved" not in json.dumps(rig.sent[0][1])


async def test_a_saved_negative_prompt_is_used_when_the_call_has_none(rig):
    rig.extra_fields = (NEGATIVE,)
    env = {"I2V_MODEL": "vendor/image-to-video", "I2V_MODEL_PARAMS": json.dumps({"negative_prompt": "saved"})}
    output = await rig.call("imageToVideo", env=env)
    assert rig.sent[0][1]["input"]["negative_prompt"] == "saved"
    assert output["choice"]["options"]["negative_prompt"] == "saved"


# ---- Unattended advice can be followed ----

@pytest.mark.parametrize("tool,where", [("editImage", PIN), ("extendVideo", None), ("generateImage", "Settings > Default models > Images")])
async def test_an_unattended_run_is_not_told_to_name_a_model_in_the_request(generating, tool, where):
    generating.rate = None
    model = EDITS[tool][2]
    stored = {"image": {"source": "fal", "model": model}} if tool == "generateImage" else {}
    context = generating.context(unattended=True, turn_source="automation", spend_prompt=None, remembered_choices=stored)
    output = await generating.call(tool, {"model": model}, context=context)
    assert output["status"] == "refused" and output["reason"] == "price_unavailable"
    assert "in the request" not in output["error"] and "has no known price" in output["error"]
    assert where in output["error"] if where else "Settings" not in output["error"] and "in a chat" in output["error"]


@pytest.mark.parametrize("unattended", [True, False])
@pytest.mark.parametrize("named", [True, False])
async def test_an_unpriced_job_choice_points_at_the_job(generating, unattended, named):
    generating.rate = None
    given = {"prompt": "a hat", **({"source": "fal", "model": "vendor/picture"} if named else {})}
    generating.monkeypatch.setitem(EDITS, "generateImage", (given, *EDITS["generateImage"][1:]))
    context = generating.context(unattended=unattended, turn_source="automation" if unattended else "user", spend_prompt=None,
                                 job_choices={"image": {"source": "fal", "model": "vendor/picture"}})
    output = await generating.call("generateImage", context=context)
    assert output["status"] == "refused" and output["reason"] == "price_unavailable"
    # An interactive call may name another model; an unattended job always runs its own.
    assert ("in the request" in output["error"]) is not unattended
    assert ("the job's Media generation settings (Automations)" in output["error"]) is (unattended or not named)
    assert ("Settings > Default models" in output["error"]) is (named and not unattended)


# ---- A source file that cannot be read ----

@pytest.mark.parametrize("step", ["is_file", "open"])
@pytest.mark.parametrize("late", [False, True])
async def test_an_unreadable_source_file_is_refused(rig, monkeypatch, step, late):
    rig.rate["unit_price"] = "0.25"
    real = getattr(Path, step)

    def denied(path, *args, **kw):
        if path.name == "in.png":
            raise PermissionError(13, "Permission denied")
        return real(path, *args, **kw)

    async def approve(*_):
        monkeypatch.setattr(Path, step, denied)

    if not late:
        monkeypatch.setattr(Path, step, denied)
    output = await rig.call("editImage", context=rig.context(spend_prompt=approve))
    assert output["status"] == "refused" and output["reason"] == "invalid_request"
    assert output["error"] == "Source file cannot be read: in.png"
    assert rig.sent == [] and spent() == 0


# ---- One fal account prices a run and pays for it ----

GENERATES = {"generateImage": "vendor/picture", "generateVideo": "vendor/clip", "generateAudio": "vendor/sound", "textTo3D": "vendor/figure"}
PAID = [*EDITS, *GENERATES, "runFalModel"]


@pytest.fixture
def paid(generating, monkeypatch):
    """Every tool that spends fal money, on a tool server built once for the whole turn."""
    for tool, model in GENERATES.items():
        monkeypatch.setitem(EDITS, tool, ({"prompt": "a hat", "source": "fal", "model": model}, "IMAGE_MODEL", model, "image_url"))
    monkeypatch.setitem(EDITS, "runFalModel", ({"endpoint_id": "vendor/picture", "input": {"prompt": "a hat"}}, "IMAGE_MODEL", "vendor/picture",
                                                "image_url"))
    return generating


def served(rig, tool, context=None):
    return rig.registry(context or rig.context(), {EDITS[tool][1]: EDITS[tool][2]})


@pytest.mark.parametrize("tool", PAID)
async def test_a_key_changed_after_the_tools_were_built_both_prices_and_pays(paid, tool):
    registry = served(paid, tool)
    assert (await paid.call(tool, registry=registry))["status"] == "completed"
    paid.key = "rotated"
    assert (await paid.call(tool, registry=registry))["status"] == "completed"
    assert paid.priced_with == paid.paid_with == ["fake", "rotated"]
    before, paid.key = spent(), None  # turned off in the same turn
    output = await paid.call(tool, registry=registry)
    assert output["status"] == "refused" and len(paid.sent) == 2 and spent() == before, output


@pytest.mark.parametrize("now", ["rotated", None], ids=["rotated", "turned off"])
@pytest.mark.parametrize("tool", PAID)
async def test_a_key_changed_between_the_price_and_the_submission_reserves_and_sends_nothing(paid, tool, now):
    paid.after_price = lambda: setattr(paid, "key", now)
    output = await paid.call(tool)
    assert output["status"] == "refused" and output["reason"] == "account_changed", output
    assert ("key was changed" if now else "turned off") in output["error"] and "Nothing was submitted" in output["error"]
    assert paid.sent == [] and spent() == 0 and "rotated" not in json.dumps(output)


@pytest.mark.parametrize("rate", [{"unit_price": "0.25", "unit": "image", "currency": "USD"},
                                  {"unit_price": "0.001", "unit": "compute seconds", "currency": "USD"}], ids=["above the threshold", "unbounded"])
async def test_an_approval_given_for_one_account_never_spends_anothers(paid, rate):
    async def approve_after_the_key_changed(*_):
        paid.key = "rotated"

    paid.rate = rate
    paid.asked.side_effect = approve_after_the_key_changed
    output = await paid.call("imageTo3D")
    assert output["reason"] == "account_changed" and paid.sent == [] and spent() == 0


@pytest.mark.parametrize("now", ["rotated", None], ids=["rotated", "turned off"])
async def test_an_unattended_run_is_held_to_the_account_that_priced_it(paid, now):
    context = paid.context(unattended=True, turn_source="automation", spend_prompt=None)
    registry = served(paid, "editImage", context)
    paid.key = "newer"
    assert (await paid.call("editImage", context=context, registry=registry))["status"] == "completed"
    assert paid.paid_with == ["newer"]
    paid.after_price = lambda: setattr(paid, "key", now)
    assert (await paid.call("editImage", context=context, registry=registry))["reason"] == "account_changed" and len(paid.sent) == 1


async def test_a_key_changed_as_the_run_leaves_still_sends_nothing(paid, monkeypatch):
    from app.services.generation_sources import Sources

    async def then_changed(amount, **_):
        paid.key = "rotated"
        return True

    monkeypatch.setattr(Sources, "_reserve", staticmethod(then_changed))
    output = await paid.call("generateImage")
    assert output["success"] is False and "key was changed" in json.dumps(output) and paid.sent == []


async def test_a_receipt_given_for_one_account_never_spends_anothers(paid):
    paid.rate = {"unit_price": "0.25", "unit": "image", "currency": "USD"}
    context = paid.context(spend_prompt=None)
    registry = served(paid, "generateImage", context)
    first = await paid.call("generateImage", context=context, registry=registry)
    paid.key = "rotated"
    again = await paid.call("generateImage", first["retry"], context=context, registry=registry)
    assert first["status"] == again["status"] == "needs-confirmation" and "paying account changed" in again["message"]
    assert paid.sent == [] and spent() == 0
    done = await paid.call("generateImage", again["retry"], context=context, registry=registry)
    assert done["status"] == "completed" and paid.paid_with == ["rotated"]


@pytest.mark.parametrize("tool", ["generateImage", "editImage"])
async def test_a_receipt_is_for_its_account_even_when_the_run_got_cheap(paid, tool):
    dear, cheap = ({"unit_price": price, "unit": "image", "currency": "USD"} for price in ("0.12", "0.10"))
    context = paid.context(spend_prompt=None)
    registry = served(paid, tool, context)

    async def receipt():
        paid.rate = dear
        asked = await paid.call(tool, context=context, registry=registry)
        paid.rate = cheap
        return asked["retry"]

    retry, paid.key = await receipt(), "rotated"
    refused = await paid.call(tool, retry, context=context, registry=registry)
    assert refused["reason"] == "account_changed" and "another account would pay" in refused["error"]
    assert paid.sent == [] and spent() == 0
    # Only cheaper, for another request, or not known: a run at this price needs no receipt.
    for change in ({}, {"prompt": "a scarf"}, {"confirmation_token": "x" * 32}):
        if change:
            paid.key = "rotated"
        retry = await receipt()
        if change:
            paid.key = "third"
        assert (await paid.call(tool, {**retry, **change}, context=context, registry=registry))["status"] == "completed"
    assert paid.paid_with == ["rotated", "third", "third"]


async def test_the_apps_own_environment_key_prices_pays_and_collects_for_the_owner_only(paid, monkeypatch):
    from app.api.auth import hash_api_key
    from app.core import generation_jobs
    from app.db import database

    monkeypatch.setattr("app.core.fal_credential.api_key", REAL_API_KEY)
    monkeypatch.setenv("FAL_KEY", "from-the-environment")
    for tool in ("generateImage", "editImage", "runFalModel"):
        assert (await paid.call(tool))["status"] == "completed"
    assert paid.priced_with == paid.paid_with == ["from-the-environment"] * 3
    assert generation_jobs._credential(None) == "from-the-environment"

    database.create_api_user("fal-user", "Fal User", hash_api_key("aih_fal_user"))
    database.set_user_credential_policy("fal-user", "fal_api_key", "user_provided")
    context = paid.context(owner=False, api_user_id="fal-user")
    refused = await paid.call("editImage", context=context)
    assert refused["status"] == "refused" and generation_jobs._credential("fal-user") is None

    monkeypatch.setattr("app.core.fal_credential.is_enabled", lambda: False)
    assert (await paid.call("editImage"))["status"] == "refused" and generation_jobs._credential(None) is None
    assert len(paid.sent) == 3
