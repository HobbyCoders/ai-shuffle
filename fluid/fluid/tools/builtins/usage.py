"""Read the host's last observed subscription/provider usage snapshot."""

from __future__ import annotations

import inspect
import json
import time
from datetime import datetime, timezone
from typing import Any

from fluid.tools.registry import ToolCtx, ToolOutcome, ToolSpec


_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}

SPEC = ToolSpec(
    name="GetUsage",
    description=(
        "Read the latest cached subscription and provider usage observed by "
        "the host. Reports percent left (used_percent is 100 minus left), "
        "reset timestamps, "
        "source, freshness, and unavailable data explicitly. "
        "Quote percentages as 'left': subscription rows in the Usage popover "
        "show the same left number; some API-key provider windows and Settings "
        "meters currently display used. "
        "This is read-only "
        "and never refreshes a provider or reads credentials. Session token "
        "usage, when supplied by the host, is reported separately."
    ),
    input_schema=_SCHEMA,
    risk="safe",
)


# The last provider rows this process read successfully. A host reports
# ``providers: null`` when it could not read its provider rows (as opposed to
# ``[]``, no providers), and the tool then reports these instead of "none".
_last_providers: list[dict[str, Any]] | None = None


def _percent(value: Any) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return round(max(0.0, min(100.0, value)), 2)


def _reset_passed(resets_at: Any) -> bool:
    """True when ``resets_at`` (epoch s, epoch ms or ISO 8601) is in the past."""
    if resets_at is None or isinstance(resets_at, bool):
        return False
    try:
        stamp = float(resets_at)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(str(resets_at).strip().replace("Z", "+00:00"))
        except ValueError:
            return False
        # Host timestamps are UTC; a zone-less one must not read as local time.
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        stamp = parsed.timestamp()
    else:
        if stamp >= 1e12:
            stamp /= 1000.0
    return stamp <= time.time()


def _window(raw: Any, *, source: str, remaining_input: bool) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    value = _percent(raw.get("utilization"))
    if value is None:
        return None
    remaining = value if remaining_input else 100.0 - value
    rolled_over = _reset_passed(raw.get("resets_at"))
    if rolled_over:
        remaining = 100.0
    window = {
        "type": str(raw.get("type") or "unknown"),
        "left_percent": round(remaining, 2),
        "remaining_percent": round(remaining, 2),
        "used_percent": round(100.0 - remaining, 2),
        "resets_at": raw.get("resets_at"),
        "source": source,
    }
    if rolled_over:
        window["rolled_over"] = True
    observed_at = _epoch_seconds(raw.get("observed_at"))
    if observed_at is not None:
        window["observed_at"] = raw.get("observed_at")
    elif source == "claude_subscription":
        # A Claude window is dated per report; without its own stamp the
        # reading's age is unknown (the snapshot's fetched_at does not date it).
        window["freshness"] = "unknown"
    return window


def _no_five_hour_plan(provider: Any, plan: Any) -> bool:
    """Whether a plan has no 5-hour window (Claude Ultra, ChatGPT Pro tiers).

    Mirrors the usage panel's ``planHasNoFiveHourLimit``
    (docs/specs/usage-panel.md). An unknown plan keeps every window.
    """
    value = str(plan or "").strip().lower()
    if not value:
        return False
    kind = str(provider or "").strip().lower()
    if kind in ("claude", "anthropic"):
        return value == "ultra"
    if kind == "chatgpt":
        return value.startswith("pro")
    return False


def _plan_windows(windows: list[dict[str, Any]], no_five_hour: bool) -> list[dict[str, Any]]:
    """Leave out a 5-hour window past its reset on a plan without one.

    Presentation only, as in the usage panel: the cached observation is
    kept, and a live 5-hour window (reset still ahead) is still reported.
    """
    if not no_five_hour:
        return windows
    return [w for w in windows if not (w.get("type") == "five_hour" and w.get("rolled_over"))]


def _rechecked(window: dict[str, Any]) -> dict[str, Any]:
    """A formatted window re-read against the clock now.

    A replayed row was formatted when it was read; a reset that has passed
    since then reads as refilled, exactly as ``_window`` would format it now.
    """
    if window.get("rolled_over") or not _reset_passed(window.get("resets_at")):
        return window
    return {**window, "left_percent": 100.0, "remaining_percent": 100.0,
            "used_percent": 0.0, "rolled_over": True}


def _epoch_seconds(value: Any) -> float | None:
    """Epoch seconds from an epoch-seconds or epoch-ms stamp, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return None
    if stamp != stamp or stamp <= 0 or stamp in (float("inf"), float("-inf")):
        return None
    # App snapshots use seconds for Claude and milliseconds for provider rows
    # and per-window observations.
    return stamp / 1000.0 if stamp > 10_000_000_000 else stamp


def _oldest_observation(fetched_at: Any, windows: Any) -> Any:
    """When the least recently reported Claude window was observed.

    One CLI event dates one window, so a snapshot's ``fetched_at`` (moved by
    any window) overstates the others' freshness. The usage panel dates the
    section by its oldest window; the tool does the same. A window without its
    own ``observed_at`` (persisted before windows were dated) has an unknown
    age: it must not borrow ``fetched_at``, which any other window's report
    advances, so the result is ``None`` (freshness "unknown"). A window whose
    reset has passed reads as refilled, not as its old report, so its age does
    not date the others.
    """
    # A row with neither a reading nor a stamp is junk, not an undated window.
    rows = [
        w for w in windows or ()
        if isinstance(w, dict) and ("observed_at" in w or _percent(w.get("utilization")) is not None)
        and not _reset_passed(w.get("resets_at"))
    ]
    if not rows:
        return fetched_at
    stamps = [_epoch_seconds(w.get("observed_at")) for w in rows]
    known = [s for s in stamps if s is not None]
    if len(known) < len(stamps):
        return None
    return min(known)


def _freshness(fetched_at: Any, *, available: bool = True) -> str:
    if not available:
        return "unavailable"
    if not fetched_at:
        return "unknown"
    try:
        stamp = float(fetched_at)
        # App snapshots use seconds for Claude and milliseconds for provider
        # rows. Normalize only for this status calculation.
        if stamp > 10_000_000_000:
            stamp /= 1000.0
        return "stale" if time.time() - stamp > 300 else "fresh"
    except (TypeError, ValueError):
        return "unknown"


def _reader_window(window: dict[str, Any]) -> dict[str, Any]:
    """A window as the tool returns it. ``remaining_percent`` repeated
    ``left_percent`` and ``source`` repeated what the containing row says
    (top-level and account windows: the Claude subscription; provider
    windows: that provider's snapshot)."""
    return {k: v for k, v in window.items()
            if v is not None and k not in ("remaining_percent", "source")}


def _reader_row(row: dict[str, Any]) -> dict[str, Any]:
    """An account or provider row without null fields, its constant
    ``source`` label, or a ``status`` that only repeats ``freshness``."""
    out = {k: v for k, v in row.items() if v is not None and k != "source"}
    if out.get("status") == out.get("freshness"):
        out.pop("status", None)
    if isinstance(out.get("windows"), list):
        out["windows"] = [_reader_window(w) for w in out["windows"] if isinstance(w, dict)]
    return out


def _payload(raw: Any) -> dict[str, Any]:
    """The GetUsage result: every reading, without repeated labels or nulls."""
    full = _full_payload(raw)
    return {
        **full,
        "windows": [_reader_window(w) for w in full["windows"]],
        "accounts": [_reader_row(a) for a in full["accounts"]],
        "providers": [_reader_row(p) for p in full["providers"]],
    }


def _full_payload(raw: Any) -> dict[str, Any]:
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump(mode="json")
    if not isinstance(raw, dict):
        raise TypeError("usage snapshot callback returned an invalid value")

    claude_available = bool(raw.get("available"))
    # This install's Claude plan, when the host knows it without a probe. It
    # describes the local sign-in only: the top-level windows and the self
    # install's account, never another install's.
    claude_plan = raw.get("claude_plan") if isinstance(raw.get("claude_plan"), str) else None
    claude_no_five_hour = _no_five_hour_plan("claude", claude_plan)
    self_instance_id = raw.get("self_instance_id")
    windows = _plan_windows([
        item for value in raw.get("windows") or ()
        if (item := _window(value, source="claude_subscription", remaining_input=True))
    ], claude_no_five_hour)
    # Another install signed in to the same subscription (equal, present
    # account keys) has the same plan; an unknown or different key keeps
    # every window.
    self_account_key = next((
        a.get("account_key") for a in raw.get("snapshots") or ()
        if isinstance(a, dict) and self_instance_id is not None
        and a.get("instance_id") == self_instance_id
    ), None)

    def _shares_self_plan(account: dict[str, Any]) -> bool:
        if self_instance_id is not None and account.get("instance_id") == self_instance_id:
            return True
        key = account.get("account_key")
        return isinstance(key, str) and bool(key) and key == self_account_key

    accounts: list[dict[str, Any]] = []
    for account in raw.get("snapshots") or ():
        if not isinstance(account, dict):
            continue
        account_fetched_at = account.get("fetched_at")
        accounts.append({
            "instance_id": account.get("instance_id"),
            "device_name": account.get("device_name"),
            "available": bool(account.get("available")),
            "source": "cached_host_snapshot",
            "freshness": _freshness(
                _oldest_observation(account_fetched_at, account.get("windows")),
                available=bool(account.get("available")),
            ),
            "fetched_at": account_fetched_at,
            "windows": _plan_windows([
                item for value in account.get("windows") or ()
                if (item := _window(value, source="claude_subscription", remaining_input=True))
            ], claude_no_five_hour and _shares_self_plan(account)),
        })
    claude_available = claude_available or any(
        account.get("available") is True for account in accounts
    )
    global _last_providers
    providers_unread = "providers" in raw and raw["providers"] is None
    providers: list[dict[str, Any]] = []
    for provider in raw.get("providers") or ():
        if not isinstance(provider, dict):
            continue
        fetched_at = provider.get("fetched_at")
        status = provider.get("status") or _freshness(fetched_at)
        entry: dict[str, Any] = {
            "provider_id": provider.get("provider_id"),
            "provider_name": provider.get("provider_name"),
            "provider_type": provider.get("provider_type"),
            "plan_type": provider.get("plan_type"),
            "source": "cached_provider_snapshot",
            "status": status,
            "freshness": status if status in {"fresh", "stale", "unavailable", "unknown"}
            else _freshness(fetched_at),
            "fetched_at": fetched_at,
            "windows": _plan_windows([
                item for value in provider.get("windows") or ()
                if (item := _window(value, source="provider_snapshot", remaining_input=False))
            ], _no_five_hour_plan(provider.get("provider_type"), provider.get("plan_type"))),
        }
        # Credits are already a redacted API model; do not expose provider raw
        # blobs or any credential-shaped data if a host callback is extended.
        credits = provider.get("credits")
        if isinstance(credits, dict):
            entry["credits"] = {
                key: credits[key]
                for key in ("unlimited", "balance_remaining", "limit_remaining", "limit", "balance", "usage",
                            "total_available", "total_credits", "total_usage", "spend_month", "currency")
                if key in credits
            }
        providers.append(entry)
    if providers_unread:
        # Replayed rows are what was read last time, not what the host holds
        # now: never label them fresh (their fetched_at still says when).
        providers = []
        for cached in _last_providers or ():
            entry = dict(cached)
            # Re-check resets against now: a window that reset since the last
            # read is refilled, and on a plan without a 5-hour window it is
            # left out, as on a successful read.
            entry["windows"] = _plan_windows(
                [_rechecked(w) for w in entry.get("windows") or () if isinstance(w, dict)],
                _no_five_hour_plan(entry.get("provider_type"), entry.get("plan_type")),
            )
            entry["source"] = "last_known_provider_snapshot"
            entry["last_known"] = True
            if entry.get("freshness") == "fresh":
                entry["freshness"] = "stale"
            if entry.get("status") == "fresh":
                entry["status"] = "stale"
            providers.append(entry)
    else:
        _last_providers = [dict(entry) for entry in providers]

    fetched_at = raw.get("fetched_at")
    provider_available = any(
        entry.get("status") in {"fresh", "stale"}
        or bool(entry.get("windows"))
        or bool(entry.get("credits"))
        for entry in providers
    )
    available = claude_available or provider_available
    claude_freshness = _freshness(
        _oldest_observation(fetched_at, raw.get("windows")), available=claude_available,
    )
    provider_freshness = {entry["freshness"] for entry in providers}
    aggregate_freshness = (
        claude_freshness
        if claude_available and claude_freshness != "unavailable"
        else "fresh" if "fresh" in provider_freshness
        else "stale" if "stale" in provider_freshness
        else "unknown" if available
        else "unavailable"
    )
    result: dict[str, Any] = {
        "available": available,
        "claude_available": claude_available,
        "source": "cached_host_snapshot",
        "freshness": aggregate_freshness,
        "claude_freshness": claude_freshness,
        "fetched_at": fetched_at,
        "provider_refreshing": bool(raw.get("provider_refreshing")),
        "windows": windows,
        "accounts": accounts,
        "providers": providers,
        **({"claude_plan": claude_plan} if claude_plan else {}),
        "session_usage": raw.get("session_usage") if isinstance(raw.get("session_usage"), dict) else {
            "available": False,
            "reason": "host did not provide session usage in this snapshot",
        },
    }
    if providers_unread:
        result["providers_unavailable"] = True
        result["providers_reason"] = (
            "provider usage rows are temporarily unavailable (the host could "
            "not read them); "
            + ("these are the last values read" if providers
               else "this does not mean no providers are configured")
        )
    if not available and not windows:
        result["reason"] = (
            "provider usage rows are temporarily unavailable and no cached "
            "subscription usage is available" if providers_unread
            else "no cached subscription usage is available"
        )
    return result


async def handler(input: dict[str, Any], ctx: ToolCtx) -> ToolOutcome:
    callback = (ctx.extra or {}).get("usage_snapshot")
    if callback is None:
        return ToolOutcome(text=json.dumps({
            "available": False,
            "claude_available": False,
            "source": "standalone",
            "freshness": "unavailable",
            "windows": [],
            "accounts": [],
            "providers": [],
            "session_usage": {"available": False},
            "reason": "no usage snapshot host is configured",
        }, separators=(",", ":")))
    try:
        raw = callback()
        if inspect.isawaitable(raw):
            raw = await raw
        return ToolOutcome(text=json.dumps(_payload(raw), separators=(",", ":")))
    except Exception:
        return ToolOutcome(text=json.dumps({
            "available": False,
            "source": "host_snapshot",
            "freshness": "unavailable",
            "windows": [],
            "accounts": [],
            "providers": [],
            "session_usage": {"available": False},
            "reason": "usage snapshot is unavailable",
        }, separators=(",", ":")), is_error=True)
