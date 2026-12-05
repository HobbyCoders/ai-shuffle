import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from fluid.tools.builtins.usage import _payload, handler
from fluid.tools.registry import ToolCtx


@pytest.mark.asyncio
async def test_get_usage_reports_used_and_remaining_for_claude_and_provider() -> None:
    snapshot = {
        "available": True,
        "fetched_at": 2_000_000_000,
        "windows": [{"type": "five_hour", "utilization": 25, "resets_at": "r"}],
        "providers": [{
            "provider_id": "codex",
            "status": "fresh",
            "fetched_at": 2_000_000_000_000,
            "windows": [{"type": "requests", "utilization": 40, "resets_at": "p"}],
        }],
    }
    payload = json.loads((await handler(
        {}, ToolCtx(extra={"usage_snapshot": lambda: snapshot})
    )).text)
    assert payload["windows"][0]["remaining_percent"] == 25
    assert payload["windows"][0]["used_percent"] == 75
    assert payload["windows"][0]["resets_at"] == "r"
    assert payload["providers"][0]["windows"][0]["used_percent"] == 40
    assert payload["providers"][0]["windows"][0]["remaining_percent"] == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["subscription", "account", "provider"])
@pytest.mark.parametrize("utilization,expected", [
    (0, 0.0), (100, 100.0), (-10, 0.0), (130, 100.0), (25.126, 25.13),
])
async def test_percentage_order_and_aliases_on_the_wire(scope, utilization, expected) -> None:
    raw_window = {"type": "five_hour", "utilization": utilization}
    snapshot = {"available": True, "providers": []}
    if scope == "subscription":
        snapshot["windows"] = [raw_window]
    elif scope == "account":
        snapshot["snapshots"] = [{"available": True, "windows": [raw_window]}]
    else:
        snapshot["providers"] = [{"provider_id": "test", "windows": [raw_window]}]
        expected = round(100 - expected, 2)
    body = json.loads((await handler(
        {}, ToolCtx(extra={"usage_snapshot": lambda: snapshot})
    )).text)
    container = (body if scope == "subscription" else
                 body["accounts" if scope == "account" else "providers"][0])
    window = container["windows"][0]
    assert list(window)[:4] == ["type", "left_percent", "remaining_percent", "used_percent"]
    assert window["left_percent"] == window["remaining_percent"] == expected
    assert window["used_percent"] == round(100 - expected, 2)


@pytest.mark.asyncio
async def test_provider_snapshot_can_be_available_when_claude_is_unavailable() -> None:
    snapshot = {
        "available": False,
        "fetched_at": None,
        "windows": [],
        "providers": [{"provider_id": "codex", "status": "stale", "fetched_at": 2_000_000_000_000}],
    }
    payload = json.loads((await handler(
        {}, ToolCtx(extra={"usage_snapshot": lambda: snapshot})
    )).text)
    assert payload["available"] is True
    assert payload["claude_available"] is False
    assert payload["freshness"] == "stale"


def test_unread_provider_rows_are_reported_unavailable_not_empty(monkeypatch) -> None:
    import fluid.tools.builtins.usage as usage

    monkeypatch.setattr(usage, "_last_providers", None, raising=False)
    out = _payload({"available": False, "fetched_at": None, "windows": [], "providers": None})
    assert out["providers"] == []
    assert out["providers_unavailable"] is True
    assert "temporarily unavailable" in out["providers_reason"]
    assert "does not mean no providers" in out["providers_reason"]
    assert "temporarily unavailable" in out["reason"]


def test_an_empty_provider_list_still_means_none_configured(monkeypatch) -> None:
    import fluid.tools.builtins.usage as usage

    monkeypatch.setattr(usage, "_last_providers", [{"provider_id": "old"}], raising=False)
    out = _payload({"available": False, "fetched_at": None, "windows": [], "providers": []})
    assert out["providers"] == []
    assert "providers_unavailable" not in out
    assert out["reason"] == "no cached subscription usage is available"


def test_claude_freshness_follows_the_oldest_window_like_the_panel() -> None:
    """One CLI event dates one window. The panel shows "Updated 20m ago" for a
    bucket whose other window was last reported 20 minutes ago; the tool must
    not call the same data fresh because ``fetched_at`` moved."""
    now = time.time()
    out = _payload({
        "available": True,
        "fetched_at": now - 5,
        "windows": [
            {"type": "five_hour", "utilization": 60, "observed_at": int((now - 5) * 1000)},
            {"type": "seven_day", "utilization": 90, "observed_at": int((now - 1200) * 1000)},
        ],
        "snapshots": [{
            "instance_id": "a", "available": True, "fetched_at": int((now - 5) * 1000),
            "windows": [{"type": "seven_day", "utilization": 90, "observed_at": int((now - 1200) * 1000)}],
        }],
    })
    assert out["claude_freshness"] == "stale"
    assert out["freshness"] == "stale"
    assert out["accounts"][0]["freshness"] == "stale"
    assert out["windows"][1]["observed_at"] == int((now - 1200) * 1000)
    # A window persisted before per-window dating has an unknown age: the
    # snapshot's fresh fetched_at does not date it.
    legacy = _payload({"available": True, "fetched_at": now - 5,
                       "windows": [{"type": "five_hour", "utilization": 60}]})
    assert legacy["claude_freshness"] == "unknown"
    assert "observed_at" not in legacy["windows"][0]
    assert legacy["windows"][0]["freshness"] == "unknown"


def test_a_fable_window_past_its_reset_does_not_date_the_reading() -> None:
    """An Opus-only week never reports the Fable bucket again. Once its reset
    passes it reads as refilled, so its old report no longer makes the whole
    Claude reading stale, matching the panel."""
    now = time.time()
    out = _payload({
        "available": True,
        "fetched_at": now - 5,
        "windows": [
            {"type": "five_hour", "utilization": 99, "observed_at": int((now - 5) * 1000)},
            {"type": "seven_day_overage_included", "utilization": 19,
             "resets_at": int(now - 86400), "observed_at": int((now - 6 * 86400) * 1000)},
        ],
    })
    fable = next(w for w in out["windows"] if w["type"] == "seven_day_overage_included")
    assert fable["rolled_over"] is True and fable["remaining_percent"] == 100.0
    assert out["claude_freshness"] == "fresh"


def test_zone_less_reset_is_read_as_utc(monkeypatch) -> None:
    """A zone-less ISO reset must not be interpreted in the host's timezone."""
    import fluid.tools.builtins.usage as usage

    class WestOfUtc(datetime):
        def timestamp(self):
            if self.tzinfo is None:
                return self.replace(tzinfo=timezone(timedelta(hours=-8))).timestamp()
            return super().timestamp()

    # Windows has no tzset. Model only naive timestamp conversion, retaining
    # real ISO parsing and aware datetime arithmetic on every platform.
    monkeypatch.setattr(usage, "datetime", WestOfUtc)
    passed = datetime.fromtimestamp(time.time() - 60, timezone.utc).replace(tzinfo=None)
    pending = datetime.fromtimestamp(time.time() + 600, timezone.utc).replace(tzinfo=None)
    assert WestOfUtc.fromisoformat(passed.isoformat()).timestamp() > time.time()
    out = _payload({"available": True, "fetched_at": time.time(), "windows": [
        {"type": "five_hour", "utilization": 10, "resets_at": passed.isoformat()},
        {"type": "seven_day", "utilization": 10, "resets_at": pending.isoformat()},
    ]})
    rolled, live = out["windows"]
    assert rolled.get("rolled_over") is True and rolled["remaining_percent"] == 100.0
    assert "rolled_over" not in live and live["remaining_percent"] == 10.0


def _plan_snapshot(*, claude_plan=None, codex_plan="pro") -> dict:
    now = int(time.time())
    passed, ahead = str(now - 60), str(now + 3600)
    claude_windows = [
        {"type": "five_hour", "utilization": 64, "resets_at": passed},
        {"type": "seven_day", "utilization": 58, "resets_at": str(now + 86_400)},
    ]
    snapshot = {
        "available": True,
        "fetched_at": now,
        "self_instance_id": "self",
        "windows": claude_windows,
        "snapshots": [
            {"instance_id": "self", "available": True, "fetched_at": now, "windows": claude_windows},
            {"instance_id": "office-pc", "device_name": "Office PC", "available": True,
             "fetched_at": now, "windows": claude_windows},
        ],
        "providers": [
            {"provider_id": "codex", "provider_type": "chatgpt", "plan_type": codex_plan,
             "status": "fresh", "fetched_at": now * 1000,
             "windows": [
                 {"type": "five_hour", "utilization": 90, "resets_at": passed},
                 {"type": "seven_day", "utilization": 12, "resets_at": ahead},
             ]},
            {"provider_id": "codex-live", "provider_type": "chatgpt", "plan_type": codex_plan,
             "status": "fresh", "fetched_at": now * 1000,
             "windows": [{"type": "five_hour", "utilization": 30, "resets_at": ahead}]},
        ],
    }
    if claude_plan:
        snapshot["claude_plan"] = claude_plan
    return snapshot


def _types(windows: list[dict]) -> list[str]:
    return [w["type"] for w in windows]


@pytest.mark.parametrize("plan", ["pro", "prolite", "PRO"])
def test_chatgpt_pro_leaves_out_a_passed_five_hour_window(plan: str) -> None:
    providers = {p["provider_id"]: p for p in _payload(_plan_snapshot(codex_plan=plan))["providers"]}
    assert _types(providers["codex"]["windows"]) == ["seven_day"]
    # A live 5-hour window is still reported.
    assert _types(providers["codex-live"]["windows"]) == ["five_hour"]


def test_claude_ultra_applies_to_the_self_install_only() -> None:
    payload = _payload(_plan_snapshot(claude_plan="ultra"))
    assert payload["claude_plan"] == "ultra"
    assert _types(payload["windows"]) == ["seven_day"]
    accounts = {a["instance_id"]: a for a in payload["accounts"]}
    assert _types(accounts["self"]["windows"]) == ["seven_day"]
    # Another install's sign-in is not known: every window stays.
    assert _types(accounts["office-pc"]["windows"]) == ["five_hour", "seven_day"]


@pytest.mark.parametrize("plan", [None, "max", 7])
def test_unknown_or_other_claude_plan_keeps_every_window(plan) -> None:
    payload = _payload(_plan_snapshot(claude_plan=plan))
    assert "claude_plan" not in payload or payload["claude_plan"] == "max"
    assert _types(payload["windows"]) == ["five_hour", "seven_day"]
    assert all(_types(a["windows"]) == ["five_hour", "seven_day"] for a in payload["accounts"])


def test_claude_ultra_keeps_a_live_five_hour_window() -> None:
    snapshot = _plan_snapshot(claude_plan="ultra")
    snapshot["windows"][0] = {**snapshot["windows"][0], "resets_at": str(int(time.time()) + 3600)}
    assert _types(_payload(snapshot)["windows"]) == ["five_hour", "seven_day"]


@pytest.mark.parametrize("plan,kept", [("pro", ["seven_day"]), ("plus", ["five_hour", "seven_day"])])
def test_replayed_provider_windows_are_rechecked_across_a_reset(monkeypatch, plan, kept) -> None:
    """A failed read after a reset must not replay the window as still live."""
    import fluid.tools.builtins.usage as usage

    monkeypatch.setattr(usage, "_last_providers", None, raising=False)
    start = time.time()
    reset = int(start) + 60
    good = _payload({
        "available": False, "fetched_at": None, "windows": [],
        "providers": [{
            "provider_id": "codex", "provider_type": "chatgpt", "plan_type": plan,
            "fetched_at": start * 1000,
            "windows": [
                {"type": "five_hour", "utilization": 90, "resets_at": str(reset)},
                {"type": "seven_day", "utilization": 20, "resets_at": str(reset + 86_400)},
            ],
        }],
    })
    assert _types(good["providers"][0]["windows"]) == ["five_hour", "seven_day"]
    assert good["providers"][0]["windows"][0]["left_percent"] == 10

    monkeypatch.setattr(usage.time, "time", lambda: reset + 1)
    out = _payload({"available": False, "fetched_at": None, "windows": [], "providers": None})
    (replayed,) = out["providers"]
    assert replayed["last_known"] is True
    assert _types(replayed["windows"]) == kept
    if "five_hour" in kept:
        assert replayed["windows"][0]["rolled_over"] is True
        assert replayed["windows"][0]["left_percent"] == 100
    assert replayed["windows"][-1]["left_percent"] == 80
    # The cache keeps the values as read.
    assert usage._last_providers[0]["windows"][0]["left_percent"] == 10


@pytest.mark.parametrize("self_key,peer_key,peer_types", [
    ("acct-1", "acct-1", ["seven_day"]),
    ("acct-1", "acct-2", ["five_hour", "seven_day"]),
    ("acct-1", None, ["five_hour", "seven_day"]),
    (None, None, ["five_hour", "seven_day"]),
    ("", "", ["five_hour", "seven_day"]),
])
def test_claude_ultra_applies_to_installs_on_the_same_account(self_key, peer_key, peer_types) -> None:
    snapshot = _plan_snapshot(claude_plan="ultra")
    self_row, peer_row = snapshot["snapshots"]
    if self_key is not None:
        self_row["account_key"] = self_key
    if peer_key is not None:
        peer_row["account_key"] = peer_key
    accounts = {a["instance_id"]: a for a in _payload(snapshot)["accounts"]}
    assert _types(accounts["self"]["windows"]) == ["seven_day"]
    assert _types(accounts["office-pc"]["windows"]) == peer_types


def test_shared_account_rule_needs_an_ultra_plan() -> None:
    snapshot = _plan_snapshot(claude_plan="max")
    for row in snapshot["snapshots"]:
        row["account_key"] = "acct-1"
    accounts = {a["instance_id"]: a for a in _payload(snapshot)["accounts"]}
    assert _types(accounts["office-pc"]["windows"]) == ["five_hour", "seven_day"]
