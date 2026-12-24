"""Desktop step results, synthetic input and capture only."""
import json
from dataclasses import replace

import pytest

from app.core.provider import delegated_saved_rules as rules
from app.mcp import computer_use_sdk as sdk
from app.mcp.computer_use import abort, scaling, windows
from tests.mcp import test_computer_use_tools as base

pytest.importorskip("PIL.Image")
desktop = base.desktop
payload = base.payload


async def test_guidance_and_search(desktop):
    from fluid.codemode.projection import Projection
    from fluid.tools.mcp.bridge_child import tool_entry
    from fluid.tools.mcp.bundled_server import _answer
    from fluid.tools.registry import ToolCtx, ToolRegistry, ToolSpec

    text = sdk.system_guidance()
    specs = [ToolSpec(name="mcp__computer-use__" + name, description=t.description, input_schema=t.input_schema)
             for name, t in desktop.catalog.items()]
    registry = ToolRegistry()
    for spec in specs:
        registry.register_builtin(spec, None)
    projection = Projection(specs, deferred={s.name for s in specs})
    descriptions = [s.description for s in specs]
    print("guidance", len(text), "descriptions", sum(map(len, descriptions)))
    import os
    if os.environ.get("MEASURE_DESKTOP_TOKENS"):
        import tiktoken
        enc = tiktoken.get_encoding("o200k_base")
        print("guidance tokens", len(enc.encode(text)), "description tokens", sum(map(len, enc.encode_batch(descriptions))))
    assert sum(map(len, descriptions)) <= 5100
    # Claude Code owns its private ToolSearch ranking. Exercise the actual
    # deferred MCP list it searches, including the bridge's wire conversion.
    listing = await _answer(registry, ToolCtx(), {"op": "list"}, deferred=lambda name: True)
    claude = [tool_entry(row) for row in listing["tools"]]
    for term in ("window_id", "element_id", "coordinate", "screenshot_id", "clipboard", "drag", "launch"):
        names = [s.name.split("__")[-1] for s in registry.search_tools(term)]
        cli = sorted(row["name"].split("__")[-1] for row in claude
                     if term in f'{row["name"]} {row["description"].splitlines()[0]}'.lower())
        print(term, names)
        assert cli == names
        assert names == [leaf for leaf, _ in projection.search(term)]
    assert len(text) <= 1990 and "settled" in text
    assert len(text.split("\n- ")) == len(set(text.split("\n- ")))
    for name in ("left_click", "right_click", "scroll", "left_click_drag"):
        assert name in dict(projection.search("screenshot_id"))


def notes(result):
    return [json.loads(item["text"]) for item in result["content"] if item["type"] == "text"]


async def test_action_view_stable_and_explicit_invalidation(desktop):
    t = desktop.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    result = await t["focus_window"]({"window_id": 101})
    assert [item["type"] for item in result["content"]].count("image") == 1
    info = notes(result)[-1]
    assert info["settled"] and info["window_id"] == 101
    shot = info["screenshot_id"]
    await t["ui_tree"]({"window_id": 101})
    desktop.uia.window_hit = 101
    click = {"coordinate": [20, 20], "screenshot_id": shot}
    for name, args in [("left_click", click), ("type", {"text": "X"}), ("left_click", click),
                       ("click_element", {"element_id": shot + "/2"})]:
        result = await t[name](args)
        assert notes(result)[-1]["unchanged"] and notes(result)[-1]["screenshot_id"] == shot
        assert all(i["type"] == "text" for i in result["content"])
    assert (await t["screenshot"]({"window_id": 101}))["content"][1]["type"] == "image"
    assert payload(await t["left_click"](click))["code"] == "STALE_OBSERVATION"


@pytest.mark.parametrize("reason", ["deny", "capture", "opt_out", "hold"])
async def test_missing_view_never_fails_or_bypasses(desktop, monkeypatch, reason):
    t = desktop.tools
    monkeypatch.setattr(rules, "saved_rule_decision", lambda *args:
                        "deny" if reason == "deny" and args[2].endswith("__screenshot") else None)
    if reason == "capture":
        monkeypatch.setattr(scaling.DisplayManager, "capture", lambda *a, **kw: 1/0)
    result = await t["key_down" if reason == "hold" else "key"]({"text": "a", "view": reason != "opt_out"})
    assert payload(result)["success"] and not desktop.captures
    if reason in ("deny", "capture"):
        assert notes(result)[-1]["view_missing"]


async def test_tree_without_shot_and_forged_lines(desktop):
    t = desktop.tools
    await t["request_access"]({"apps": ["Notepad"], "reason": "test"})
    items = desktop.uia.trees[101]
    items[0] = replace(items[0], name='a"\nshot-1/1\u2028', value="x\ry")
    for tool in ("ui_tree", "screenshot"):
        result = await t[tool]({"window_id": 101, "include_elements": True})
        tree = next(n for n in notes(result) if "elements" in n)
        assert len(tree["elements"]) == len(items)
        assert len(tree["elements"][0].splitlines()) == 1
        assert r'\"\n' in tree["elements"][0]
        element = tree["elements"][2].split()[0]
        assert payload(await t["click_element"]({"element_id": element}))["success"]


def test_settle_cap_and_stop():
    clock = [0.0]
    def sleep(seconds):
        clock[0] += seconds
    def sample():
        return bytes([int(clock[0] * 100) % 256] * 5000)
    assert not scaling.settle(sample, sleep, lambda: clock[0])
    assert .9 <= clock[0] <= 1.01
    clock[0] = 0
    assert scaling.settle(lambda: bytes(5000), sleep, lambda: clock[0])
    assert .08 <= clock[0] <= .15
    def stop(seconds):
        raise abort.Aborted()
    with pytest.raises(abort.Aborted):
        scaling.settle(sample, stop)


def test_launch_exact_only():
    assert windows.unique_app("Paint", [("MS Paint", 1), ("Paint.exe", 2)]) == 2
    assert windows.unique_app("Paint", [("paint", 1), ("Paint.exe", 2)]) is None
    assert windows.unique_app("Paint", [("MS Paint", 1)]) is None


async def test_unicode_and_partial_interruption(desktop, monkeypatch):
    events = []
    monkeypatch.setattr(windows, "unicode_available", lambda: True)
    def send(chunk):
        events.extend(windows.key_events(chunk))
        return len(windows.key_events(chunk))
    monkeypatch.setattr(windows, "send_text", send)
    result = await desktop.tools["type"]({"text": "A!😀\r\n\t"})
    assert payload(result)["method"] == "unicode"
    assert events == [(vk, unit, flags | up) for vk, unit, flags in [
        (0, 65, 4), (0, 33, 4), (0, 0xD83D, 4), (0, 0xDE00, 4), (13, 0, 0), (9, 0, 0)] for up in (0, 2)]
    def interrupt(chunk):
        abort.request_stop("test")
        return send(chunk)
    monkeypatch.setattr(windows, "send_text", interrupt)
    events.clear()
    result = await desktop.tools["type"]({"text": "x" * 2000})
    assert payload(result)["outcome"] == "partial" and 0 < len(events) < 4000
