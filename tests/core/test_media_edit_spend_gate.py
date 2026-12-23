"""Editing, animating, extending and transforming media passes the same price
confirmation and daily cap as generating it.

Each case drives the real path: the ai-tools server a session gets, registered
as each engine registers it, called the way that engine calls a tool, with the
real resolver, budget table and price code. Only fal's answers, the Node worker
and the owner's permission prompt are fakes; nothing leaves the process.
"""
import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import generation_budget, spending_limits
from app.core.generation_operations import OPERATIONS
from app.core.generation_resolver import RunContext, bind_turn_context, clear_turn_context
from app.core.provider.fluid_tool_bridge import acp_bridge_deferred, register_recorded_sdk_servers
from app.mcp import ai_tools_sdk as sdk
from app.services import fal_pricing
from app.services.fal_schema import ModelSchema, ParamField, schema_service
from app.services.generation_sources import EDIT_TOOLS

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


def model_schema(endpoint, *extra):
    fields = [ParamField("prompt", is_primary_text=True)]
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
        for *_, params in EDIT_TOOLS.values():  # the Node worker inherits the app's environment
            monkeypatch.delenv(params or "FAL_KEY", raising=False)
        for name in {name for _, names, *_ in EDIT_TOOLS.values() for name in names} | {"VIDEO_DURATION", "VIDEO_ASPECT_RATIO"}:
            monkeypatch.delenv(name, raising=False)
        for name in ("in.png", "two.png", "in.mp4", "in.wav"):
            (tmp_path / name).write_bytes(b"x")

        async def call(name, args, timeout=300):
            self.sent.append((name, args))
            if isinstance(self.reply, BaseException):
                raise self.reply
            return dict(self.reply)

        async def rows(endpoints, key, *, fresh=False):
            assert fresh, "an admitted price is fal's current rate"
            return {e: self.rate and {**self.rate, "endpoint_id": e} for e in endpoints}

        async def get_schema(endpoint, key=None, force=False):
            return model_schema(endpoint, *self.extra_fields)

        monkeypatch.setattr(sdk, "NodeWorker", lambda **kw: SimpleNamespace(call=call))
        monkeypatch.setattr(fal_pricing.rates, "rows", rows)
        monkeypatch.setattr(schema_service, "get_schema", get_schema)
        monkeypatch.setattr("app.core.fal_credential.is_enabled", lambda: True)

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

    async def call(self, tool, args=None, *, env=None, engine="native", context=None, bind=True):
        from fluid.tools.mcp.bundled_server import _answer
        from fluid.tools.registry import ToolCtx

        given, setting, model, _ = EDITS[tool]
        context = context or self.context()
        registry = self.registry(context, {setting: model} if env is None else env)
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
def rig(monkeypatch, tmp_path):
    yield Rig(monkeypatch, tmp_path)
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


# ---- The rest of the guard, unchanged from generating ----

@pytest.mark.parametrize("tool", EDITS)
async def test_an_approved_edit_runs_once_on_the_chosen_model(rig, tool):
    rig.rate["unit_price"] = "0.25"
    output = await rig.call(tool)
    rig.asked.assert_awaited_once()
    given, _, model, _ = EDITS[tool]
    # One provider call, with the call's own arguments and the owner's model.
    assert rig.sent == [(tool, {**given, "model": model})]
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
    retry = {key: first["retry"][key] for key in ("model", "confirmed", "confirmation_token")}
    # The receipt is for this source file only.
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

@pytest.mark.parametrize("reply", [{"success": False, "error": "boom"}, RuntimeError("worker died")])
async def test_a_failed_edit_keeps_its_reservation_like_a_failed_generation(rig, reply):
    # The provider may have billed it, so the day keeps counting it.
    rig.reply = reply
    output = await rig.call("editImage")
    assert output["status"] == "failed" and "Do not call again" in output["result"]["error"]
    assert spent() == Decimal("0.04") and len(rig.sent) == 1


async def test_a_cancelled_edit_is_counted_once_and_blocks_nothing(rig):
    rig.reply = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await rig.call("editImage")
    assert spent() == Decimal("0.04")
    rig.reply = {"success": True, "image_url": "/x"}
    assert (await rig.call("editImage"))["status"] == "completed"


@pytest.mark.parametrize("tool,configured,runs", [
    ("generateWithReference", "fal-ai/flux-pro/kontext", "fal-ai/flux-pro/kontext/multi"),
    ("editImage", "fal-ai/nano-banana-2", "fal-ai/nano-banana-2/edit"),
    ("imageToVideo", "vendor/text-to-video", "vendor/image-to-video"),
    ("imageTo3D", "vendor/text-to-3d", "vendor/image-to-3d"),
])
async def test_the_price_is_for_the_endpoint_the_tool_really_calls(rig, tool, configured, runs):
    output = await rig.call(tool, env={EDITS[tool][1]: configured})
    assert output["choice"]["model"] == runs and rig.sent[0][1]["model"] == runs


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
