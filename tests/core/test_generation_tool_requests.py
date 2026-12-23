"""The Python compatibility check mirrors the request each Node media tool
really builds. Both sides are pinned to tools/tests/fixtures/
generation-tool-requests.json (Node: tools/tests/generation-tool-requests.test.mjs),
so a routing change in one cannot drift silently from the other."""

import json
from pathlib import Path

import pytest

from app.core import generation_operations as ops
from app.services.fal_schema import ModelSchema, ParamField

FIXTURE = Path(__file__).resolve().parents[2] / "tools" / "tests" / "fixtures" / "generation-tool-requests.json"
CASES, ARGUMENTS = (json.loads(FIXTURE.read_text())[key] for key in ("cases", "arguments"))
IDS = [f"{c['tool']}:{c['model']}:{c.get('references', 1)}" for c in CASES]


def _schema(case: dict) -> ModelSchema:
    def prop(name):
        return {"type": "array", "items": {"type": "string"}} if name.endswith("_urls") else {"type": "string"}
    fields = [ParamField(name, type="array" if name.endswith("_urls") else "string", required=name in case["required"],
                         is_primary_text=name == "prompt") for name in case["declared"]]
    return ModelSchema(case["model"], fields, "prompt" if "prompt" in case["declared"] else None,
                       input_schema={"type": "object", "properties": {n: prop(n) for n in case["declared"]},
                                     "required": case["required"]})


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_tool_request_matches_the_node_tool(case):
    op = ops.OPERATIONS[case["operation"]]
    assert case["tool"] in op.tools
    route = ops.tool_request(op, case["model"], set(case["declared"]), case.get("references", 1))
    if case.get("refused"):
        assert isinstance(route, str)
        return
    assert route.endpoint == case["endpoint"]
    assert sorted(route.sends) == sorted(case["sends"])


def test_every_argument_the_node_tool_uses_is_accepted():
    """No more, except those the tool schema offers although Node drops them."""
    from app.services.generation_sources import EDIT_TOOLS

    inert = {"imageTo3D": {"topology", "enable_pbr", "wait_for_completion"}}
    assert {tool: set(row[4]) - inert.get(tool, set()) for tool, row in EDIT_TOOLS.items()} == {
        tool: set(names) for tool, names in ARGUMENTS.items()}


async def test_the_quote_counts_every_reference(monkeypatch, tmp_path):
    """The priced request holds as many images as the Node tool sends."""
    from types import SimpleNamespace

    from app.core.generation_resolver import Candidate, RunContext
    from app.services.fal_schema import schema_service
    from app.services.generation_sources import EditSource

    case = next(c for c in CASES if c.get("references"))
    twin = _schema({**case, "model": case["endpoint"], "declared": case["sends"], "required": case["sends"]})

    async def get_schema(model, *_):
        return twin if model == case["endpoint"] else None

    quoted = []

    async def fal_price(model, options, **_):
        quoted.append((model, len(options["image_urls"])))

    monkeypatch.setattr(schema_service, "get_schema", get_schema)
    images = [f"{n}.png" for n in range(case["references"])]
    for name in images:
        (tmp_path / name).write_bytes(b"x")
    edit = EditSource(SimpleNamespace(), RunContext(session_id="s"), case["tool"], {"prompt": "x", "reference_images": images},
                      env={"FAL_KEY": "fake"}, cwd=str(tmp_path))
    monkeypatch.setattr(edit, "fal_price", fal_price)
    prepared = await edit.prepare(Candidate("fal", "fal-ai", "w", case["model"], "image", False), {}, "x")
    assert quoted == [(case["endpoint"], case["references"])]
    assert prepared.model == edit.run["model"] == case["endpoint"] and edit.run["reference_images"] == images


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_compatible_only_when_the_real_request_fits(case):
    problem = ops.input_problem(ops.OPERATIONS[case["operation"]], _schema(case))
    assert (problem is None) is case["compatible"], problem


def test_every_media_tool_has_a_pinned_case():
    tools = {tool for op in ops.OPERATIONS.values() if not op.native for tool in op.tools}
    assert tools <= {c["tool"] for c in CASES}


def test_a_saved_option_fills_a_required_plain_field_but_never_a_file_input():
    edit = ops.OPERATIONS["edit-image"]
    case = {"model": "fal-ai/example/edit", "declared": ["prompt", "image_url", "style", "mask_url"],
            "required": ["prompt", "image_url", "style"]}
    assert ops.input_problem(edit, _schema(case)) == "This model needs style, which editImage does not send."
    assert ops.input_problem(edit, _schema(case), {"style": "anime"}) is None
    masked = {**case, "required": ["prompt", "image_url", "mask_url"]}
    assert "mask_url" in ops.input_problem(edit, _schema(masked), {"mask_url": "https://example.com/m.png"})
