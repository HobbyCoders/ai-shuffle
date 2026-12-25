"""Which request a tool that works on a file makes, one case per rule. Python
decides it (EditSource) and Node only puts the files in; both are held to
tools/tests/fixtures/generation-tool-requests.json (Node:
tools/tests/generation-tool-requests.test.mjs)."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft7Validator

from app.core import generation_operations as ops
from app.core.generation_resolver import Candidate, RunContext
from app.services.fal_schema import SAMPLE_MEDIA, ModelSchema, ParamField, schema_from_input, schema_service
from app.services.generation_sources import EditSource

FIXTURE = Path(__file__).resolve().parents[2] / "tools" / "tests" / "fixtures" / "generation-tool-requests.json"
CASES = json.loads(FIXTURE.read_text())["cases"]
IDS = [f"{c['tool']}: {c['rule']}" for c in CASES]


@pytest.fixture
def quoted(monkeypatch):
    """What fal is asked to price."""
    asked = []

    async def fal_key(_):
        return "fake"

    async def fal_price(_, model, options, *, prompt=None, **kw):
        asked.append((model, options, prompt))
        return {"status": "estimated", "total": "0.01"}

    monkeypatch.setattr(EditSource, "fal_key", fal_key)
    monkeypatch.setattr(EditSource, "fal_price", fal_price)
    return asked


async def prepare(monkeypatch, tmp_path, case):
    async def get_schema(model, *_, **__):
        return schema_from_input(model, case["schemas"][model]) if model in case["schemas"] else None

    monkeypatch.setattr(schema_service, "get_schema", get_schema)
    count = case.get("sources", 1)
    for n in range(count):
        (tmp_path / f"{n}.png").write_bytes(b"x")
    names = [f"{n}.png" for n in range(count)]
    tool = case["tool"]
    media = {"generateWithReference": "reference_images", "extendVideo": "video_path", "audioToAudio": "audio_path"}.get(tool, "image_path")
    given = names if tool == "generateWithReference" else names[0]
    edit = EditSource(SimpleNamespace(), RunContext(session_id="s", owner=True), tool, {**case.get("args", {}), media: given},
                      env=case.get("settings", {}), cwd=str(tmp_path))
    prepared = await edit.prepare(Candidate("fal", "fal-ai", "w", case["model"], ops.OPERATIONS[case["operation"]].kind, False),
                                  {}, edit.admission()[0]["prompt"])
    assert edit.run.pop(media) == given
    return edit, prepared


@pytest.mark.parametrize("case", CASES, ids=IDS)
async def test_the_request_is_the_one_the_node_tool_is_pinned_to(case, monkeypatch, tmp_path, quoted):
    if refused := case.get("refused"):
        with pytest.raises(ValueError) as problem:
            await prepare(monkeypatch, tmp_path, case)
        assert refused in str(problem.value) and "Nothing was submitted" in str(problem.value) and quoted == []
        return
    edit, prepared = await prepare(monkeypatch, tmp_path, case)
    request = case["request"]
    assert edit.run == request and prepared.model == request["model"], "what runs is what the approval names"
    # The very same input is priced, and it is one the model accepts.
    files = [SAMPLE_MEDIA] * case.get("sources", 1)
    body = {**request["input"], request["source_field"]: files if request["source_list"] else files[0]}
    [(model, options, prompt)] = quoted
    text = schema_from_input(model, case["schemas"][model]).primary_text_field
    assert model == request["model"] and {**options, **({text: prompt} if prompt else {})} == body
    Draft7Validator(case["schemas"][model]).validate(body)


@pytest.mark.parametrize("case", [c for c in CASES if c.get("sources", 1) == 1], ids=lambda c: f"{c['tool']}: {c['rule']}")
def test_the_picker_offers_exactly_what_runs(case):
    """For the model itself: a text model is not offered for a file, whatever version it has."""
    schema = schema_from_input(case["model"], case["schemas"][case["model"]])
    problem = ops.input_problem(ops.OPERATIONS[case["operation"]], schema)
    runs_itself = "request" in case and case["request"]["model"] == case["model"]
    assert (problem is None) is runs_itself, problem


def test_every_tool_that_works_on_a_file_has_a_case():
    assert {t for op in ops.OPERATIONS.values() if not op.native for t in op.tools} == {c["tool"] for c in CASES}


async def test_the_same_call_is_the_same_request(monkeypatch, tmp_path, quoted):
    """An interrupted paid job is found by it."""
    first, again = [(await prepare(monkeypatch, tmp_path, CASES[0]))[0].identity for _ in range(2)]
    changed = {**CASES[0], "args": {"prompt": "y"}}
    assert first == again != (await prepare(monkeypatch, tmp_path, changed))[0].identity


def test_a_saved_option_fills_a_required_plain_field_but_never_a_file_input():
    def schema(*required):
        fields = [ParamField(name, type="string", required=name in required, is_primary_text=name == "prompt")
                  for name in ("prompt", "image_url", "style", "mask_url")]
        return ModelSchema("vendor/edit", fields, "prompt", input_schema={
            "type": "object", "properties": {f.name: {"type": "string"} for f in fields}, "required": list(required)})

    edit = ops.OPERATIONS["edit-image"]
    assert "needs style, which editImage does not send" in ops.input_problem(edit, schema("prompt", "image_url", "style"))
    assert ops.input_problem(edit, schema("prompt", "image_url", "style"), {"style": "anime"}) is None
    assert "mask_url" in ops.input_problem(edit, schema("prompt", "image_url", "mask_url"), {"mask_url": "https://example.com/m.png"})
