"""Prices from fal's own estimate of the exact request, and what stands in when
there is none. fal's replies are faked in their real shape; nothing is run."""
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.generation_confirmations import spend_request, unpriced_question
from app.core.generation_resolver import FAL_RUN_SECONDS, PEER_RUN_SECONDS, RUN_TOOL_SECONDS, Resolver, same_price
from app.mcp import ai_tools_sdk as sdk  # before a test swaps httpx.AsyncClient, which mcp reads on import
from app.services import fal_pricing
from app.services.fal_catalog import CatalogModel, catalog_service
from app.services.fal_pricing import estimate, typical_cost  # the real ones (conftest stubs the module's)
from app.services.fal_schema import SAMPLE_MEDIA, ModelSchema, ParamField, normalize_openapi, schema_service
from app.services.generation_sources import Sources
from tests.services.test_generation_sources import CONTEXT, backend  # noqa: F401 - fixture

MODEL = "fake/model"
DURATION = ParamField("duration", type="enum", default="auto", enum=["auto", "5", "10"], description="Duration in seconds")
RESOLUTION = ParamField("resolution", type="enum", default="720p", enum=["480p", "720p"])


def complete(total, confidence="exact"):
    return {"status": "complete", "error": None, "cost_total": total, "per_request": {"confidence": confidence, "components": []}}


def refused(kind, *problems):
    return {"status": "unavailable", "cost_total": None, "per_request": None, "error": {"type": kind, "message": "", "errors": [
        {"loc": ["body", *loc], "msg": msg, "type": "value_error", "input": "echoed"} for loc, msg in problems]}}


NOT_SUPPORTED, NO_QUANTITY = refused("not_supported"), refused("quantity_unavailable")


@pytest.fixture
def fal(backend, monkeypatch):  # noqa: F811
    """``fal(replies, fields)``: a backend whose fal gives these estimates in turn."""
    monkeypatch.delattr(backend, "fal_price")
    monkeypatch.setattr(fal_pricing, "estimate", estimate)
    monkeypatch.setattr(fal_pricing, "typical_cost", typical_cost)
    real, backend.asked = httpx.AsyncClient, []

    def build(replies, *fields, unit="seconds", rate=0.06, usual=0, prompt=True, supported=None, category="text-to-video"):
        text = [ParamField("prompt", is_primary_text=True, required=prompt == "required")] if prompt else []
        declared = ModelSchema(MODEL, [*text, *fields], "prompt" if prompt else None)
        monkeypatch.setattr(schema_service, "get_schema", AsyncMock(return_value=declared))
        model = CatalogModel(MODEL, "Fake", category, "", output_type=category.rsplit("-", 1)[-1],
                             details_for="", no_estimate_at=9e9 if supported is False else 0)
        monkeypatch.setattr(catalog_service, "_estimated", {MODEL} if supported else set())
        monkeypatch.setattr(catalog_service, "_cache", [model])
        monkeypatch.setattr(catalog_service, "find", AsyncMock(return_value=model))
        left = list(replies)

        def reply(request):
            if request.method == "GET":
                return httpx.Response(200, json={"prices": [
                    {"endpoint_id": MODEL, "unit_price": rate, "unit": unit, "currency": "USD"}]})
            body = json.loads(request.content)
            if ("estimate_type" in body) == ("expand" in request.url.params):
                return httpx.Response(400, json={"error": {"type": "validation_error"}})
            if "estimate_type" in body:
                return httpx.Response(200, json={"total_cost": usual, "currency": "USD"})
            backend.asked.append(body["items"][0]["input"])
            answer = left.pop(0)
            return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json={"items": [answer]})
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reply), **kw))
        return backend
    return build


async def priced(source, options=None, prompt="a fox"):
    return await source.fal_price(MODEL, {"resolution": "720p"} if options is None else options, prompt=prompt, fresh=True)


async def test_fals_estimate_of_the_exact_request_is_the_price(fal):
    source = fal([complete("0.840000000")], RESOLUTION)
    price = await priced(source)
    assert price["status"] == "estimated" and price["total"] == "0.84"  # the listed rate alone says 0.06
    assert source.asked == [{"resolution": "720p", "prompt": "a fox"}]
    assert catalog_service.supports_estimate(MODEL)


async def test_an_approximate_estimate_keeps_the_token_margin_and_says_so(fal):
    price = await priced(fal([complete("0.10", "approximate")]))
    assert price["total"] == "0.115" and "15% margin" in price["basis"]


async def test_a_length_the_model_picks_is_priced_at_its_longest(fal):
    source = fal([NO_QUANTITY, complete("1.4")], DURATION)
    price = await priced(source, {"duration": "auto"})
    assert price["total"] == "1.4" and "duration up to 10" in price["basis"]
    assert [asked["duration"] for asked in source.asked] == ["auto", "10"]


async def test_a_partly_priced_run_is_unknown_and_reserves_what_is_certain(fal, monkeypatch):
    part = {**NO_QUANTITY, "status": "partial", "error": None, "cost_total": "4.230000000"}
    source = fal([part] * 2, ParamField("video_url", type="file", is_file=True), rate=0.141)
    ask, reserve = AsyncMock(return_value=None), AsyncMock(return_value=True)
    monkeypatch.setattr(source, "reserve_amount", reserve)
    output = await Resolver(source).generate("video", {
        "prompt": "a fox", "source": "fal", "model": MODEL, "options": {"video_url": "https://example.com/a.mp4"}},
        replace(CONTEXT, spend_prompt=ask))
    assert output["status"] == "completed", output
    assert output["price"]["total"] is None
    assert "at least $4.23" in output["price"]["detail"]
    reserve.assert_awaited_once_with(Decimal("4.23"))


PART = {**NO_QUANTITY, "status": "partial", "error": None, "cost_total": "4.230000000"}


@pytest.mark.parametrize("second,least", [
    (NO_QUANTITY, "4.23"), (NOT_SUPPORTED, "4.23"), ({**PART, "cost_total": "1"}, "4.23"), ({**PART, "cost_total": "9"}, "9")])
async def test_the_least_a_run_costs_is_the_most_either_estimate_could_price(fal, second, least):
    price = await priced(fal([PART, second], DURATION), {"duration": "auto"})
    assert price["total"] is None and price["at_least"] == least and price["rate"]["amount"] == "0.06"


async def test_a_model_once_estimated_never_falls_back_to_its_base_rate(fal):
    price = await priced(fal([NOT_SUPPORTED], DURATION, supported=True), {"duration": "5"})
    assert price["total"] is None and catalog_service.supports_estimate(MODEL)
    price = await priced(fal([NO_QUANTITY, NOT_SUPPORTED], DURATION), {"duration": "auto"})
    assert price["total"] is None and price["reason"] == "billed_by_usage"


async def test_a_model_fal_cannot_estimate_is_priced_by_its_rate(fal):
    price = await priced(fal([NOT_SUPPORTED], DURATION), {"duration": "5"})
    assert price["total"] == "0.30" and catalog_service.supports_estimate(MODEL) is False


@pytest.mark.parametrize("reply", [
    NO_QUANTITY, refused("estimate_unavailable"), httpx.Response(500), complete(None), complete("0")])
@pytest.mark.parametrize("supported", [True, None])
async def test_a_missing_estimate_is_never_replaced_by_the_base_rate(fal, reply, supported):
    price = await priced(fal([reply], RESOLUTION, supported=supported))
    assert price["status"] == "unknown" and price["total"] is None and price["reason"] in (
        "billed_by_usage", "pricing_request_failed")


async def test_an_input_fal_refuses_is_named_before_anything_is_paid(fal):
    source = fal([refused("invalid_input", (["start_image_url"], "start_image_url or end_image_url is required."))])
    output = await Resolver(source).generate("video", {"prompt": "a fox", "source": "fal", "model": MODEL}, CONTEXT)
    assert output["status"] == "refused" and output["error"] == (
        "fal.ai refuses start_image_url: start_image_url or end_image_url is required.")
    source.node.call.assert_not_awaited()
    # fal looks at the input only of models it estimates.
    assert catalog_service.supports_estimate(MODEL)


@pytest.mark.parametrize("header", ["audio/wav;name=take%201.wav;base64", 'audio/wav;name="my take.wav";base64',
                                    "audio/wav; name=take 1.wav; base64", ";charset=utf-8", ""])
@pytest.mark.parametrize("lead", ["data:", " \nDATA:"])
async def test_inline_data_never_reaches_the_estimate_whatever_its_header_holds(fal, header, lead):
    value = f"{lead}{header},QUJD"
    source = fal([complete("0.1")], ParamField("tracks", type="array"), ParamField("image_urls", type="array"),
                 ParamField("inputs", type="array"))
    await priced(source, {"tracks": [{"url": value}], "image_urls": [value],
                          "inputs": [{"text": value + "x" * 90}, {"text": "Data: a fox, running"}]}, prompt=value)
    [sent] = source.asked
    assert "QUJD" not in json.dumps(sent)
    assert sent["tracks"] == [{"url": SAMPLE_MEDIA}] and sent["image_urls"] == [SAMPLE_MEDIA]
    # Text can be billed by its length, so a stand-in for it is as long.
    assert [len(sent["prompt"]), len(sent["inputs"][0]["text"])] == [len(value), len(value) + 90]
    assert sent["inputs"][1] == {"text": "Data: a fox, running"}


async def test_fal_is_sent_no_path_or_file_bytes_and_a_refused_sample_is_not_the_callers_fault(fal):
    source = fal([refused("invalid_input", (["image_urls", 0], "Could not download the image."))],
                 ParamField("image_urls", type="array"), ParamField("mask_url", type="file", is_file=True),
                 ParamField("loras", type="array"), ParamField("voice"))
    price = await priced(source, {
        "image_urls": ["/home/me/a.png", "data:image/png;base64,AAAA", "https://example.com/b.png"], "mask_url": "mask.png",
        "loras": [{"path": "owner/style", "scale": 1}, {"path": "~/my.safetensors"}], "voice": "alloy"})
    assert price["reason"] == "depends_on_input" and price["total"] is None
    assert source.asked[0] == {
        "prompt": "a fox", "image_urls": [SAMPLE_MEDIA, SAMPLE_MEDIA, "https://example.com/b.png"], "mask_url": SAMPLE_MEDIA,
        "loras": [{"path": "owner/style", "scale": 1}, {"path": SAMPLE_MEDIA}], "voice": "alloy"}


@pytest.mark.parametrize("prompt", ["data:text/plain;base64,QUJD", "C:/clips/take.wav", "Data: a fox, running"])
async def test_the_main_input_is_held_to_the_same_file_rule(fal, prompt):
    source = fal([complete("0.1")])
    declared = schema_service.get_schema.return_value
    declared.fields[0].name = declared.primary_text_field = "audio_url" if prompt.startswith("C:") else "text"
    await priced(source, {}, prompt)
    [sent] = source.asked[0].values()
    # Text may be billed by its length, so its stand-in is as long.
    assert sent == {"d": "x" * len(prompt), "C": SAMPLE_MEDIA, "D": prompt}[prompt[0]]


async def test_the_usual_cost_informs_the_approval_but_is_never_a_price(fal, monkeypatch):
    source = fal([NOT_SUPPORTED] * 3, unit="video segments", rate=0.0001, usual=33.33)
    price = await priced(source, {})
    assert price["reason"] == "unsupported_unit" and price["typical"] == "0.003333" and price["total"] is None
    ask, reserve = AsyncMock(return_value=None), AsyncMock(return_value=True)
    monkeypatch.setattr(source, "reserve_amount", reserve)
    args = {"prompt": "a fox", "source": "fal", "model": MODEL}
    output = await Resolver(source).generate("video", args, replace(CONTEXT, spend_prompt=ask))
    assert output["status"] == "completed", output
    candidate = ask.await_args.args[1]
    assert "usually about $0.0034 per run, can be more" in unpriced_question("video", candidate)
    assert "typical" not in spend_request("video", candidate, "a fox")  # shown, not approved
    reserve.assert_awaited_once_with(Decimal("0.003333"))
    source.node.call.reset_mock()
    refused_run = await Resolver(source).generate("video", args, replace(CONTEXT, unattended=True, job_choice={
        "source": "fal", "model": MODEL}))
    assert refused_run["status"] == "refused" and refused_run["reason"] == "price_unavailable", refused_run
    source.node.call.assert_not_awaited()


async def test_an_unread_unit_without_a_usual_cost_stays_refused(fal):
    source = fal([NOT_SUPPORTED], unit="video segments", rate=0.0001)
    ask = AsyncMock(return_value=None)
    output = await Resolver(source).generate("video", {"prompt": "a fox", "source": "fal", "model": MODEL},
                                             replace(CONTEXT, spend_prompt=ask))
    assert output["status"] == "refused" and "typical" not in output["price"]
    ask.assert_not_awaited()


def test_a_failed_look_up_of_the_usual_cost_is_no_price_change():
    price = fal_pricing.unknown("billed_by_usage", row={"unit_price": 1, "unit": "units", "currency": "USD"})
    assert same_price({**price, "typical": "0.02"}, price) and not same_price({**price, "at_least": "2"}, price)


# ---- Models that need no prompt, or answer with text ----

async def run_fal(source, monkeypatch, **args):
    from app.services import generation_sources
    monkeypatch.setattr(generation_sources, "Sources", lambda *a, **kw: source)
    tools = {t.name: t for t in sdk._create_unified_tools(None, CONTEXT)}
    reply = await tools["runFalModel"].handler({"endpoint_id": MODEL, **args})
    return json.loads(reply["content"][0]["text"])


async def test_a_model_without_a_text_input_runs_without_a_made_up_prompt(fal, monkeypatch):
    source = fal([NOT_SUPPORTED], ParamField("image_url", type="file", is_file=True, required=True), prompt=False,
                 unit="images", rate=0.01, category="image-to-image")
    monkeypatch.setattr(source, "reserve", AsyncMock(return_value=True))
    output = await run_fal(source, monkeypatch, input={"image_url": "https://example.com/a.png"})
    assert output["status"] == "completed", output
    source.node.call.assert_awaited_once_with("runFalModel", {
        "endpoint_id": MODEL, "output_type": "image", "input": {"image_url": "https://example.com/a.png"}})


async def test_a_missing_required_prompt_is_named_and_a_model_kept_out_of_the_four_tools_rule(fal, monkeypatch):
    source = fal([], prompt="required")
    output = await run_fal(source, monkeypatch, input={"prompt": " "})
    assert output["status"] == "refused" and "needs a text prompt in prompt" in output["error"]
    # Without runFalModel's leave no source runs promptless.
    for args in ({"source": "fal", "model": MODEL}, {"source": "plan-a"}):
        plain = await Resolver(source).generate("image", {"prompt": "", **args}, CONTEXT)
        assert plain["status"] == "refused" and "nonempty prompt" in plain["error"]
    source.node.call.assert_not_awaited()


async def test_a_text_model_returns_its_reply_data(fal, monkeypatch):
    source = fal([complete("0.001")], ParamField("audio_url", type="file", is_file=True, required=True), prompt=False,
                 category="speech-to-text")
    monkeypatch.setattr(source, "reserve", AsyncMock(return_value=True))
    source.node.call.return_value = {"success": True, "data": {"text": "hello"}, "model_used": MODEL}
    output = await run_fal(source, monkeypatch, input={"audio_url": "https://example.com/a.wav"}, output_type="text")
    assert output["status"] == "completed" and output["result"]["data"] == {"text": "hello"}
    assert source.node.call.await_args.args[1]["output_type"] == "text"


async def test_an_unavailable_model_says_why(fal, monkeypatch):
    source = fal([])
    catalog_service.get(MODEL).unavailable = "fal.ai publishes no inputs for this model, so it cannot be run."
    output = await run_fal(source, monkeypatch, input={"prompt": "a fox"})
    assert output["error"] == "fal.ai publishes no inputs for this model, so it cannot be run. Nothing was submitted."


async def test_a_peer_accepts_an_empty_prompt_only_for_fal(fal, monkeypatch):
    from app.network import generation
    source = fal([NOT_SUPPORTED], ParamField("image_url", type="file", is_file=True), prompt=False, unit="images", rate=0.01,
                 category="image-to-image")
    candidate = (await source.local_catalog("image", source="fal", model=MODEL))[0]
    monkeypatch.setattr("app.services.generation_sources.Sources", lambda *a, **kw: source)
    body = {"version": generation.WIRE_VERSION, "operation": "prepare", "candidate": candidate.choice() | {"kind": "image"},
            "kind": "image", "options": {"image_url": "https://example.com/a.png"}, "prompt": "",
            "context": {"session_id": "s", "owner": True, "unattended": False}}
    monkeypatch.setattr(source, "local_catalog", AsyncMock(return_value=[candidate]))
    reply = await generation.handle(body, "worker-b")
    assert "0.01" in json.dumps(reply)
    monkeypatch.setattr(source, "local_catalog", AsyncMock(return_value=[replace(candidate, source="openai", verified=True)]))
    with pytest.raises(ValueError):
        await generation.handle(body, "worker-b")


# ---- Schemas ----

def schema_of(properties, **rules):
    return normalize_openapi(MODEL, {"components": {"schemas": {"ModelInput": {
        "type": "object", "properties": properties, **rules}}}})


@pytest.mark.parametrize("options,error", [
    ({}, "missing image_urls"),
    ({"image_urls": []}, "image_urls needs at least 1 item(s)"),
    ({"image_urls": ["a"], "scale": 99}, "scale must be at most 4"),
    ({"image_urls": ["a"], "mode": "secret-value"}, "mode must be one of fast, best"),
    ({"image_urls": ["a"], "voice": {"id": 7}}, "voice.id must be string"),
    ({"image_urls": ["a"], "colour": "secret-value"}, "Unknown model option: colour"),
])
def test_refusals_name_the_field_and_rule_never_the_value(options, error):
    declared = schema_of({
        "prompt": {"type": "string"}, "image_urls": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "scale": {"type": "number", "maximum": 4}, "mode": {"type": "string", "enum": ["fast", "best"]},
        "voice": {"type": "object", "properties": {"id": {"type": "string"}}}}, required=["image_urls"])
    with pytest.raises(ValueError) as caught:
        declared.validate_options(options, "")
    assert error in str(caught.value) and "secret-value" not in str(caught.value) and "7" not in str(caught.value)


def test_the_required_text_is_the_prompt_not_an_optional_style_hint():
    declared = schema_of({"prompt": {"type": "string"}, "text": {"type": "string"}}, required=["text"])
    assert declared.primary_text_field == "text" and declared.needs_prompt
    assert schema_of({"prompt": {"type": "string"}, "text": {"type": "string"}}).primary_text_field == "prompt"


def test_text_length_counts_dialogue_turns_and_a_reply_is_billed_by_usage():
    row = {"unit_price": 0.1, "unit": "1000 characters", "currency": "USD"}
    dialogue = schema_of({"inputs": {"type": "array", "items": {"type": "object"}}})
    turns = {"inputs": [{"text": "x" * 1500, "voice": "alloy"}]}
    assert fal_pricing.price_from_row(row, dialogue, turns, None)["total"] == "0.2"
    assert fal_pricing.price_from_row(row, dialogue, {}, None)["reason"] == "needs_prompt"
    caption = schema_of({"image_url": {"type": "string"}})
    assert fal_pricing.price_from_row(row, caption, {}, None)["reason"] == "billed_by_usage"


# ---- A paid run's result is never lost ----

def test_a_reply_of_data_alone_is_a_result():
    output = Sources._artifact_result({"success": True, "data": {"voice_id": "v1"}, "model_used": MODEL}, "audio", "s")
    assert output == {"success": True, "data": {"voice_id": "v1"}, "model_used": MODEL}


def test_long_data_is_cut_and_kept_whole_as_an_artifact(monkeypatch):
    from app.core import artifact_store
    kept = []
    monkeypatch.setattr(artifact_store, "store_bytes", lambda data, **kw: kept.append(data) or {"hash": "abc"})
    output = Sources._artifact_result({"success": True, "data": ["x" * 100_000]}, "text", "s")
    assert len(output["data"]) == 60_000 and output["data_truncated"] and output["data_url"].startswith("/api/v1/artifacts/abc?")
    assert json.loads(kept[0]) == ["x" * 100_000]


@pytest.mark.parametrize("with_paths", [True, False])
def test_a_file_too_large_for_the_chat_is_still_returned(monkeypatch, tmp_path, with_paths):
    from app.services import generation_sources
    monkeypatch.setattr(generation_sources, "ARTIFACT_BYTES", 3)
    path = tmp_path / "scene.glb"
    path.write_bytes(b"large")
    link, route = "https://v3.fal.media/files/scene.glb", f"/api/generated-files/by-path?path={path}"
    output = Sources._artifact_result({
        "success": True, "file_path": str(path), "output_url": route, "provider_url": link,
        "files": [{"key": "texture", "url": link}], "data": {"seed": 7}}, "3d", "s", with_paths)
    assert output["success"] and "Too large" in output["outputs"][0]["note"]
    assert output["output_url"] == (route if with_paths else link)
    assert output["data"] == {"seed": 7} and output["files"][0]["key"] == "texture"
    assert (str(path) in json.dumps(output)) is with_paths


NODE_RESULTS = json.loads((Path(__file__).parents[2] / "tools/tests/fixtures/run-fal-model-results.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", NODE_RESULTS)
@pytest.mark.parametrize("state", ["kept", "storage_error", "copy_missing"])
@pytest.mark.parametrize("with_paths", [True, False])
def test_every_file_of_a_paid_run_is_returned_whatever_fails_here(monkeypatch, tmp_path, case, state, with_paths):
    """The executor's own results (its test pins the same file): what it saved is
    kept with the chat, and anything else is fal's link. A worker's path and
    by-path route stay on it."""
    from app.core import artifact_store

    def store(data, **kw):
        if state == "storage_error":
            raise OSError("No space left on device")
        return {"hash": "abc"}
    monkeypatch.setattr(artifact_store, "store_bytes", store)
    result = json.loads(json.dumps(NODE_RESULTS[case]["result"]).replace("/made/", f"{tmp_path.as_posix()}/"))
    kind, items = NODE_RESULTS[case]["output_type"], result.get("outputs") or [result]
    for item in items:
        if item.get("file_path") and state != "copy_missing":
            Path(item["file_path"]).write_bytes(b"made")
    output = Sources._artifact_result(result, kind, "s", with_paths)
    assert output["success"] and len(output["outputs"]) == len(items)
    for item, shown in zip(items, output["outputs"]):
        if item.get("file_path") and state == "kept":
            assert shown["url"].startswith("/api/v1/artifacts/abc")
        elif item.get("file_path") and state == "storage_error" and with_paths:
            assert "by-path" in shown["url"] and "could not be kept" in shown["note"]
        else:
            assert shown["url"] == item["provider_url"] and "fal.ai's own link" in shown["note"]
    if not with_paths:
        assert tmp_path.as_posix() not in json.dumps(output) and "by-path" not in json.dumps(output)
    if kind == "3d":  # a thumbnail is never offered as the product
        assert output["output_url"].endswith("m.glb") and output["files"] == [{"key": "thumbnail", "url": items[0]["provider_url"].replace("m.glb", "t.png")}]


async def test_a_run_past_its_limit_may_still_bill_and_is_not_retried(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from app.mcp.node_worker import NodeWorker
    worker = NodeWorker.__new__(NodeWorker)
    worker.__dict__.update(_lock=asyncio.Lock(), _started=True, _pending={}, _process=SimpleNamespace(
        returncode=None, stdin=SimpleNamespace(write=lambda data: None, drain=AsyncMock())))
    late = await worker.call("runFalModel", {}, timeout=0.01)
    assert "may still finish this run and bill it" in late["error"] and "Do not call again" in late["error"]
    assert "bill" not in (await worker.call("other", {}, timeout=0.01))["error"]
    # Nor does a worker process that dies during the run say what became of it.
    lost = asyncio.create_task(worker.call("runFalModel", {}))
    while not worker._pending:
        await asyncio.sleep(0)
    worker._process.stdout = SimpleNamespace(readline=AsyncMock(return_value=b""))
    await worker._read_responses()
    assert "may still finish this run and bill it" in (await lost)["error"]


def test_every_limit_above_a_run_is_longer_than_the_run():
    from app.core.provider.fluid_tool_bridge import generation_call_timeouts
    from app.core.provider.harness_adapter import _codemode_kernel_config

    assert FAL_RUN_SECONDS == 1800 < PEER_RUN_SECONDS < RUN_TOOL_SECONDS
    bounds = generation_call_timeouts(300)
    assert bounds["runFalModel"] == bounds["generateVideo"] == RUN_TOOL_SECONDS and "searchModels" not in bounds
    assert set(generation_call_timeouts(None).values()) == {None}
    assert _codemode_kernel_config().host_call_timeouts["mcp__ai-tools__runFalModel"] == RUN_TOOL_SECONDS


async def test_an_estimate_is_one_figure_for_the_run_and_a_rate_is_per_item(fal):
    images = ParamField("num_images", type="integer", default=4, minimum=1, maximum=4)
    estimated = await fal([complete("0.6")], images).fal_price(MODEL, {"num_images": 4}, prompt="x", fresh=True)
    assert (estimated["unit"], estimated["amount"], estimated["total"]) == ("run", "0.6", "0.6")
    rated = await fal([NOT_SUPPORTED], images, unit="images", rate=0.15).fal_price(MODEL, {"num_images": 4}, prompt="x", fresh=True)
    assert (rated["unit"], Decimal(rated["amount"]), Decimal(rated["total"])) == ("item", Decimal("0.15"), Decimal("0.6"))
