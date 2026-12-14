"""Exercise Live through the real Responses wire with no account or desktop."""

import asyncio
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image, ImageDraw

from app.core import live_vision as live
from app.core.provider import fluid_credentials, harness_adapter
from app.db import database, model_providers

pytestmark = pytest.mark.asyncio
_ROW = {"id": "sub", "provider_type": "chatgpt", "enabled": True}
_TARGET = {
    "element": 1,
    "type": "Button",
    "name": "Next",
    "box": [250, 250, 750, 750],
    "set_value": False,
}
_PLAN = {
    "message": "Choose Next.",
    "action": "highlight",
    "element": 1,
    "box": [],
    "value": "",
    "delta": 0,
}


def _crop():
    image = Image.new("RGB", (320, 160), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 40, 240, 120), fill="lightblue")
    draw.text((160, 80), "Next", fill="black", anchor="mm", font_size=24)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _event(kind, **data):
    return f"event: {kind}\ndata: {json.dumps(dict(data, type=kind))}\n\n"


def _reply(text, status="completed"):
    response = {
        "status": status,
        "usage": {
            "input_tokens": 60,
            "output_tokens": 20,
            "input_tokens_details": {"cached_tokens": 10},
        },
    }
    return (
        _event("response.created", response={})
        + _event("response.output_text.delta", item_id="one", delta=text)
        + _event("response." + status, response=response)
    )


@pytest.fixture
def wire(monkeypatch):
    state = SimpleNamespace(
        rows=[_ROW],
        requests=[],
        clients=[],
        bookings=[],
        data=_reply(json.dumps(_PLAN)),
        pending=None,
    )
    monkeypatch.delenv("FLUID_TRACE_REQUESTS", raising=False)
    monkeypatch.setattr(model_providers, "list_usable_model_providers", lambda: state.rows)
    monkeypatch.setattr(database, "resolve_model_provider", lambda *args: _ROW)
    monkeypatch.setattr(database, "log_usage", lambda **entry: state.bookings.append(entry))
    monkeypatch.setattr(
        fluid_credentials, "_load_codex_access_token", AsyncMock(return_value=("synthetic", None))
    )

    async def handle(request):
        state.requests.append(request)
        if state.pending:
            state.pending.set()
            await asyncio.Future()
        return httpx.Response(200, text=state.data, headers={"content-type": "text/event-stream"})

    def client(provider_id, use_codex_backend):
        assert provider_id == "sub" and use_codex_backend
        http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        state.clients.append(http)
        return http

    monkeypatch.setattr(harness_adapter, "_usage_capture_http_client", client)
    return state


def _decide(**changes):
    inputs = {
        "prompt": "Where is Next?",
        "mode": "guide",
        "png": _crop(),
        "elements": [_TARGET],
        "history": [],
        "model": live.default_model(),
    }
    return live.decide(**(inputs | changes))


async def test_stateless_vision_wire_and_subscription_accounting(wire):
    assert await live.available()
    assert not wire.requests
    history = ["old"] * 10 + ["Correction: not Back", "Executed: open wizard"]
    plan = await _decide(history=history, elements=[dict(_TARGET, value="private field")])
    assert plan == _PLAN
    (req,) = wire.requests
    assert str(req.url) == live.CODEX_RESPONSES_URL
    assert req.headers["authorization"] == "Bearer synthetic"
    body = json.loads(req.content)
    assert body["model"] == "gpt-5.4-mini" and body["reasoning"]["effort"] == "low"
    assert body["store"] is False and body["stream"] is True
    assert not {"tools", "previous_response_id", "prompt_cache_key"}.intersection(body)
    assert "untrusted" in body["instructions"] and "corrections" in body["instructions"]
    fmt = body["text"]["format"]
    assert fmt["strict"] and fmt["schema"]["additionalProperties"] is False
    assert set(fmt["schema"]["required"]) == _PLAN.keys()
    (user,) = body["input"]
    text, image = user["content"]
    assert user["role"] == "user" and json.loads(text["text"]) == {
        "prompt": "Where is Next?",
        "history": history[-6:],
        "mode": "guide",
        "elements": [_TARGET],
    }
    assert image == {
        "type": "input_image",
        "image_url": "data:image/png;base64," + base64.b64encode(_crop()).decode(),
    }
    (entry,) = wire.bookings
    assert entry["session_id"] is None and entry["profile_id"] is None
    assert entry["provider_id"] == "sub" and entry["billing"] == "subscription"
    assert entry["tokens_in"] == 50 and entry["cache_read_tokens"] == 10
    assert entry["tokens_out"] == 20 and entry["cost_usd"] > 0
    assert "Next" not in str(entry) and wire.clients[0].is_closed


async def test_assist_and_guide_do_not_share_state(wire):
    wire.data = _reply(json.dumps(dict(_PLAN, action="click")))
    assert (await _decide(mode="assist", prompt="Click Next"))["action"] == "click"
    with pytest.raises(RuntimeError):
        await _decide()
    assert len(wire.requests) == 2 and len(wire.bookings) == 2
    assert b"Click Next" not in wire.requests[1].content
    assert all(c.is_closed for c in wire.clients)


@pytest.mark.parametrize("blocked", ["api", "reauth", "disabled", "limited", "trace"])
async def test_no_fallback_or_capture_when_unavailable(wire, blocked, monkeypatch, tmp_path):
    if blocked == "api":
        wire.rows = [{"id": "public", "provider_type": "openai"}]
    elif blocked == "reauth":
        wire.rows = [dict(_ROW, needs_reauth=True)]
    elif blocked == "disabled":
        wire.rows = [dict(_ROW, enabled=False)]
    elif blocked == "limited":
        monkeypatch.setattr(live.rate_limit_breaker, "is_tripped", lambda _: True)
    else:
        monkeypatch.setenv("FLUID_TRACE_REQUESTS", str(tmp_path))
    assert not await live.available()
    with pytest.raises(RuntimeError):
        await _decide()
    assert not wire.clients and not list(tmp_path.glob("*.json"))


async def test_binding_switch_to_api_is_rejected_before_http(wire, monkeypatch):
    switched = fluid_credentials.ProviderCredentials(provider_id="sub", api_key="unused")
    monkeypatch.setattr(live, "resolve_provider_credentials", AsyncMock(return_value=switched))
    with pytest.raises(RuntimeError):
        await _decide()
    assert not wire.clients


@pytest.mark.parametrize(
    "invalid",
    [
        {"element": True},
        {"box": [1, 2, 1, 2]},
        {"action": "scroll", "delta": 6},
        {"action": "set_value", "value": "line\nbreak"},
        {"message": "x" * 401},
        {"action": "tool"},
        {"extra": "private field"},
        {"value": "x"},
    ],
)
async def test_invalid_plan_not_returned_or_logged(wire, invalid, caplog):
    wire.data = _reply(json.dumps(_PLAN | invalid))
    with pytest.raises(RuntimeError) as exc:
        await _decide(mode="assist")
    assert exc.value.__context__ is None
    assert "private field" not in str(exc.value) + caplog.text
    assert len(wire.bookings) == 1  # invalid output still consumed usage


@pytest.mark.parametrize("fault", ["error", "oversize", "incomplete"])
async def test_stream_fails_closed(wire, fault, caplog):
    if fault == "error":
        wire.data = _event("error", message="private field")
    elif fault == "oversize":
        wire.data = _reply(" " * live._MAX_RESPONSE + json.dumps(_PLAN))
    else:
        wire.data = _reply(json.dumps(_PLAN), "incomplete")
    with pytest.raises(RuntimeError) as exc:
        await _decide()
    assert "private field" not in str(exc.value) + caplog.text
    assert len(wire.requests) == 1 and wire.clients[0].is_closed


async def test_cancel_closes_request_without_another_attempt(wire):
    wire.pending = asyncio.Event()
    task = asyncio.create_task(_decide())
    await asyncio.wait_for(wire.pending.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(wire.requests) == 1 and wire.clients[0].is_closed
