"""#1386: forced-refresh cooldown, negative caching and cross-worker refreshes.

Every scenario runs on a fake clock and counts three things: poll passes,
budget claims (a DB write, or a round trip to the network coordinator) and
upstream provider requests. "Before" is the same scenario with the cooldown
set to zero, which is exactly the pre-cooldown behaviour.
"""

import asyncio
import time
import types
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core import provider_usage
from app.core import usage_polling as polling
from app.core.usage_limits import UsageLimitsMonitor
from app.db import database as db
from app.network import usage_budget

PROVIDER = "cooldown-router"


@pytest.fixture(autouse=True)
def _no_ambient_fal_credentials(monkeypatch):
    # These request counts cover only the seeded OpenRouter rows. An inherited
    # fal key also schedules the global billing poll, doubling the mock's calls
    # (and budget claims) without duplicating any OpenRouter request.
    for name in provider_usage.FAL_KEY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


class Clock:
    def __init__(self):
        # Real epoch base: failure rows are stamped with the real wall clock.
        self.now = float(int(time.time()))

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    from app.api import usage

    c = Clock()
    # The serializer must observe the same advanced clock as the producers;
    # future readings are deliberately stale after a real clock correction.
    monkeypatch.setattr(usage, "time", types.SimpleNamespace(time=c))
    monkeypatch.setattr(provider_usage, "time", types.SimpleNamespace(time=c, monotonic=c))
    monkeypatch.setattr(usage_budget, "time", types.SimpleNamespace(time=c))
    monkeypatch.setattr(polling.random, "uniform", lambda *_: 0)
    return c


@pytest.fixture
def counts(monkeypatch):
    counted = {"claims": 0}
    real = usage_budget.acquire

    async def acquire(key, interval=300):
        counted["claims"] += 1
        return await real(key, interval)

    monkeypatch.setattr(usage_budget, "acquire", acquire)
    return counted


@pytest.fixture
def upstream(monkeypatch):
    get = AsyncMock()
    client = Mock()
    client.get = get
    context = Mock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(polling.httpx, "AsyncClient", Mock(return_value=context))
    return get


def respond(upstream, status=200):
    body = {"data": {"usage": 1.0, "limit": 10.0}} if status == 200 else {}
    upstream.return_value = httpx.Response(
        status, json=body, request=httpx.Request("GET", "https://router.example.test/api/v1/key"))


@pytest.fixture
def provider():
    # A custom OpenRouter host: only the model-key reader applies.
    return db.create_model_provider(
        provider_id=PROVIDER, name="Router", provider_type="openrouter",
        base_url="https://router.example.test/api/v1",
        auth_token="model-key",  # plaintext rows are still read (migration compatibility)
    )


async def popover_opens(monitor, clock, *, every, until, cooldown):
    """Force a refresh every ``every`` seconds; return the passes started."""
    passes = 0
    start = clock.now
    while clock.now - start <= until:
        task = monitor.request_refresh(force=True, cooldown=cooldown)
        if task is not None:
            passes += 1
            await task
        clock.now += every
    return passes


@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown, expected", [
    # 201 opens over ten minutes. Before: every open ran a pass and claimed.
    (0, {"passes": 201, "claims": 201, "upstream": 3}),
    # After: one pass per 30 s. The 300 s budget kept upstream at t=0, 300
    # and 600 s either way.
    (30, {"passes": 21, "claims": 21, "upstream": 3}),
])
async def test_forced_refresh_respects_cooldown(provider, clock, counts, upstream,
                                                cooldown, expected):
    respond(upstream)
    passes = await popover_opens(provider_usage.ProviderUsageMonitor(), clock,
                                 every=3, until=600, cooldown=cooldown)
    assert {"passes": passes, "claims": counts["claims"], "upstream": upstream.await_count} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", provider_usage.FAL_KEY_ENV_VARS)
async def test_explicit_fal_key_polls_a_separate_endpoint(
    provider, clock, upstream, monkeypatch, env_name,
):
    """Two configured sources mean two requests, not a duplicate model-key poll."""
    monkeypatch.setenv(env_name, "dummy-fal-key")
    router_url = "https://router.example.test/api/v1/key"
    bodies = {
        router_url: {"data": {"usage": 1.0, "limit": 10.0}},
        provider_usage.FAL_BALANCE_URL: {"balance": 5.0},
    }

    def response(url, **_):
        return httpx.Response(200, json=bodies[url], request=httpx.Request("GET", url))

    upstream.side_effect = response
    monitor = provider_usage.ProviderUsageMonitor()
    await monitor.request_refresh(force=True, cooldown=30)
    assert sorted(call.args[0] for call in upstream.await_args_list) == sorted(bodies)
    snapshots = {s["provider_id"]: s for s in db.get_all_provider_usage_snapshots()}
    assert snapshots[PROVIDER]["credits"]["usage"] == 1.0
    assert snapshots[provider_usage.FAL_USAGE_PROVIDER_ID]["credits"]["balance_remaining"] == 5.0

    clock.now += 30
    await monitor.request_refresh(force=True, cooldown=30)
    assert upstream.await_count == 2  # Both sources are still budget-limited.
    clock.now += 270
    await monitor.request_refresh(force=True, cooldown=30)
    assert sorted(call.args[0] for call in upstream.await_args_list) == sorted(list(bodies) * 2)


@pytest.mark.asyncio
async def test_forced_refresh_serves_last_snapshot_with_cooldown_until(provider, clock, upstream):
    from app.api.usage import _load_provider_usage

    respond(upstream)
    monitor = provider_usage.ProviderUsageMonitor()
    await monitor.request_refresh(force=True, cooldown=30)
    fetched = int(clock.now * 1000)
    clock.now += 10
    assert monitor.request_refresh(force=True, cooldown=30) is None
    entry = next(p for p in await _load_provider_usage() if p.provider_id == PROVIDER)
    assert entry.fetched_at == fetched and entry.credits["usage"] == 1.0
    # The budget allows the next request 300 s after the last one.
    assert entry.cooldown_until == fetched + 300_000
    assert upstream.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown, expected_claims", [(0, 2), (30, 1)])
async def test_second_worker_uses_the_snapshot_timestamp(provider, clock, counts, upstream,
                                                         cooldown, expected_claims):
    """Two workers share the snapshot; the second one's refresh 10 s later
    neither claims a budget nor requests the provider."""
    respond(upstream)
    first, second = provider_usage.ProviderUsageMonitor(), provider_usage.ProviderUsageMonitor()
    await first.request_refresh(force=True, cooldown=cooldown)
    clock.now += 10
    await second.request_refresh(force=True, cooldown=cooldown)
    assert counts["claims"] == expected_claims
    assert upstream.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stagger_last", [False, True])
async def test_concurrent_workers_issue_one_request(provider, clock, counts, upstream,
                                                    stagger_last):
    respond(upstream)
    workers = [provider_usage.ProviderUsageMonitor() for _ in range(4)]
    first_batch = workers[:-1] if stagger_last else workers
    await asyncio.gather(*(w.request_refresh(force=True, cooldown=30) for w in first_batch))
    initial_claims = counts["claims"]
    # A worker can read the snapshot after another worker finishes. It then
    # skips the claim entirely; concurrency does not require four claims.
    assert 1 <= initial_claims <= len(first_batch)
    if stagger_last:
        await workers[-1].request_refresh(force=True, cooldown=30)
        assert counts["claims"] == initial_claims
    assert upstream.await_count == 1
    clock.now += 15
    # Four more workers that have not polled yet: within the cooldown each
    # serves the snapshot another worker wrote, without any claim.
    later = [provider_usage.ProviderUsageMonitor() for _ in range(4)]
    await asyncio.gather(*(w.request_refresh(force=True, cooldown=30) for w in later))
    assert counts["claims"] == initial_claims
    assert upstream.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected_upstream, error", [
    # Refused: remembered for this credential; never re-probed while it lasts.
    (403, 1, "billing_access_denied"),
    (405, 1, "unsupported"),
    # Not found / server error: bounded backoff 300, 600, 1200 s...
    (404, 4, "unavailable"),
])
async def test_failures_are_negative_cached(provider, clock, upstream, status, expected_upstream, error):
    from app.api.usage import _load_provider_usage

    respond(upstream, status)
    # A forced refresh every minute for an hour.
    await popover_opens(provider_usage.ProviderUsageMonitor(), clock, every=60, until=3600, cooldown=30)
    assert upstream.await_count == expected_upstream
    entry = next(p for p in await _load_provider_usage() if p.provider_id == PROVIDER)
    assert entry.last_error_kind == error
    if status in (403, 405):
        # Paused until the credential changes; the reason is the status.
        assert entry.cooldown_until is None


@pytest.mark.asyncio
async def test_failed_refresh_keeps_last_good_values(provider, clock, upstream):
    from app.api.usage import _load_provider_usage

    respond(upstream)
    monitor = provider_usage.ProviderUsageMonitor()
    await monitor.poll_once()
    fetched = int(clock.now * 1000)
    respond(upstream, 503)
    clock.now += 400
    await monitor.poll_once()
    assert upstream.await_count == 2
    entry = next(p for p in await _load_provider_usage() if p.provider_id == PROVIDER)
    assert entry.status == "stale" and entry.last_error_kind == "unavailable"
    assert entry.credits["usage"] == 1.0 and entry.fetched_at == fetched


@pytest.mark.asyncio
async def test_timeouts_back_off_and_keep_last_good_values(provider, clock, upstream):
    from app.api.usage import _load_provider_usage

    respond(upstream)
    monitor = provider_usage.ProviderUsageMonitor()
    await monitor.poll_once()
    fetched = int(clock.now * 1000)
    clock.now += 300
    upstream.side_effect = httpx.ReadTimeout("slow")
    # A forced refresh every minute for an hour while the provider times out:
    # backoff 300, 600, 1200, 2400 s, not one request per open.
    await popover_opens(monitor, clock, every=60, until=3600, cooldown=30)
    assert upstream.await_count == 1 + 4
    entry = next(p for p in await _load_provider_usage() if p.provider_id == PROVIDER)
    # Before: a timeout was only logged, so the row showed its last success as
    # if nothing had been attempted since.
    assert entry.last_error_kind == "timeout" and entry.status == "stale"
    assert entry.credits["usage"] == 1.0 and entry.fetched_at == fetched
    assert entry.last_attempt_at > entry.last_success_at


# ---------------------------------------------------------------------------
# Saved accounts: only the enabled sibling is polled and displayed
# ---------------------------------------------------------------------------

def _duplicate_rows(*ids):
    for provider_id in ids:
        db.create_model_provider(
            provider_id=provider_id, name=provider_id, provider_type="openrouter",
            base_url="https://router.example.test/api/v1", auth_token="shared-model-key",
        )


@pytest.mark.asyncio
async def test_saved_accounts_refresh_only_the_enabled_sibling(clock, counts, upstream):
    """Saved OpenRouter accounts cannot multiply polling or show inactive usage."""
    from app.api.usage import _load_provider_usage

    ids = ("dup-a", "dup-b", "dup-c", "dup-d", "dup-e", "dup-f")
    _duplicate_rows(*ids)
    respond(upstream)
    monitor = provider_usage.ProviderUsageMonitor()
    for passes in range(1, 5):
        await monitor.request_refresh(force=True, cooldown=30)
        assert upstream.await_count == passes
        entries = {p.provider_id: p for p in await _load_provider_usage()}
        assert set(entries) == {ids[-1]}
        assert entries[ids[-1]].fetched_at == int(clock.now * 1000)
        assert entries[ids[-1]].status == "fresh"
        assert [r["provider_id"] for r in db.get_all_provider_usage_snapshots()] == [ids[-1]]
        clock.now += 301
    # One budget claim per pass: inactive accounts are never polled.
    assert counts["claims"] == 4


@pytest.mark.asyncio
async def test_enabled_saved_account_decodes_a_compressed_response(clock, upstream):
    """A provider's gzip-encoded reading reaches only the enabled account."""
    import gzip
    import json

    from app.api.usage import _load_provider_usage

    ids = ("dup-a", "dup-b", "dup-c")
    _duplicate_rows(*ids)
    body = gzip.compress(json.dumps({"data": {"usage": 2.0, "limit": 10.0}}).encode())
    upstream.return_value = httpx.Response(
        200, headers={"Content-Encoding": "gzip", "Content-Type": "application/json"}, content=body,
        request=httpx.Request("GET", "https://router.example.test/api/v1/key"))
    await provider_usage.ProviderUsageMonitor().request_refresh(force=True, cooldown=30)
    assert upstream.await_count == 1
    entries = {p.provider_id: p for p in await _load_provider_usage()}
    assert set(entries) == {ids[-1]}
    assert entries[ids[-1]].status == "fresh" and entries[ids[-1]].credits["usage"] == 2.0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429, 503])
async def test_saved_accounts_do_not_multiply_failed_requests(clock, upstream, status):
    _duplicate_rows("dup-a", "dup-b", "dup-c")
    respond(upstream, status)
    await popover_opens(provider_usage.ProviderUsageMonitor(), clock, every=60, until=600, cooldown=30)
    # 403 pauses; 429/503 back off 300 then 600 s. Never once per row.
    assert upstream.await_count == {403: 1, 429: 2, 503: 2}[status]


@pytest.mark.asyncio
async def test_shared_pass_coalesces_only_identical_requests(monkeypatch, clock):
    calls, release = [], asyncio.Event()

    async def get(url, headers=None, **_):
        calls.append(headers["Authorization"])
        await release.wait()
        return httpx.Response(200, json={"seen": headers["Authorization"]},
                              request=httpx.Request("GET", url))

    client = Mock(get=get)
    context = Mock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
    monkeypatch.setattr(polling.httpx, "AsyncClient", Mock(return_value=context))

    async def fetch(token):
        return await polling.usage_get("https://router.example.test/api/v1/key",
                                       headers={"Authorization": f"Bearer {token}"})

    with polling.shared_pass():
        tasks = [asyncio.create_task(fetch(t)) for t in ("one", "one", "two", "one")]
        await asyncio.sleep(0.05)
        release.set()
        results = await asyncio.gather(*tasks)
    assert sorted(calls) == ["Bearer one", "Bearer two"]
    assert [r.json()["seen"] for r in results] == ["Bearer one", "Bearer one", "Bearer two", "Bearer one"]
    # Outside a pass nothing is reused: the budget defers the repeat.
    with pytest.raises(polling.UsageDeferred):
        await fetch("one")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_shared_pass_reuses_compressed_response_without_decoding_twice(clock, upstream):
    """Coalescing remains safe independently of saved-account exclusivity."""
    import gzip
    import json

    url = "https://router.example.test/api/v1/key"
    body = {"data": {"usage": 2.0, "limit": 10.0}}
    upstream.return_value = httpx.Response(
        200, headers={"Content-Encoding": "gzip"},
        content=gzip.compress(json.dumps(body).encode()), request=httpx.Request("GET", url))
    with polling.shared_pass():
        responses = await asyncio.gather(*[
            polling.usage_get(url, headers={"Authorization": "Bearer shared-model-key"})
            for _ in range(3)
        ])
    assert upstream.await_count == 1
    assert [response.json() for response in responses] == [body] * 3


@pytest.mark.asyncio
async def test_shared_pass_defers_waiters_when_the_request_is_cancelled(monkeypatch, clock):
    started, calls = asyncio.Event(), []

    async def get(url, **_):
        calls.append(url)
        started.set()
        await asyncio.Event().wait()

    client = Mock(get=get)
    context = Mock(__aenter__=AsyncMock(return_value=client), __aexit__=AsyncMock(return_value=False))
    monkeypatch.setattr(polling.httpx, "AsyncClient", Mock(return_value=context))
    headers = {"Authorization": "Bearer one"}
    url = "https://router.example.test/api/v1/key"

    with polling.shared_pass():
        owner = asyncio.create_task(polling.usage_get(url, headers=headers))
        await started.wait()
        waiter = asyncio.create_task(polling.usage_get(url, headers=headers))
        await asyncio.sleep(0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        with pytest.raises(polling.UsageDeferred):
            await waiter
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Claude: refresh=true re-persists and broadcasts at most once per cooldown
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown, expected", [(0, 20), (30, 2)])
async def test_claude_refresh_cooldown(monkeypatch, cooldown, expected):
    from app.core import usage_limits

    clock = Clock()
    monkeypatch.setattr(usage_limits, "time", types.SimpleNamespace(time=clock, monotonic=clock))
    monitor = UsageLimitsMonitor()
    monitor.fetch = AsyncMock()
    monitor._broadcast = AsyncMock()
    monkeypatch.setattr(monitor, "_cluster_snapshot", dict)
    for _ in range(20):  # a popover open every 3 s for a minute
        task = monitor.request_refresh(cooldown=cooldown)
        if task is not None:
            await task
        clock.now += 3
    assert monitor.fetch.await_count == expected
    assert monitor._broadcast.await_count == expected


# ---------------------------------------------------------------------------
# U-10: a consumed banked reset shows the exhausted window refilled, and a late
# reading that still carries that window cannot put it back
# ---------------------------------------------------------------------------

REFILLED = {"type": "seven_day", "utilization": 0, "resets_at": None}
OLD_RESET = int(time.time()) + 3 * 86400


@pytest.fixture(autouse=True)
def _no_reset_guards(monkeypatch):
    from app.db import provider_usage_snapshots

    monkeypatch.setattr(provider_usage_snapshots, "_reset_guards", {})


def _grok_snapshot(weekly=100.0, chat=40.0):
    """What normalize_grok_billing stores: the weekly window plus product meters."""
    db.upsert_provider_usage_snapshot(
        "reset-grok", "grok", "SuperGrok",
        [{"type": "seven_day", "utilization": weekly, "resets_at": str(OLD_RESET)},
         {"type": "grok_chat", "utilization": chat, "resets_at": str(OLD_RESET)}],
        None, {"source": "grok_subscription"}, 1234,
    )


def _windows(provider_id="reset-grok"):
    row = next(s for s in db.get_all_provider_usage_snapshots() if s["provider_id"] == provider_id)
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["nothing_to_reset", "no_credit", "already_redeemed"])
async def test_banked_reset_without_a_reset_leaves_usage(outcome):
    _grok_snapshot()
    await provider_usage.note_banked_reset("reset-grok", {"outcome": outcome, "windows_reset": 0})
    row = _windows()
    assert [w["utilization"] for w in row["windows"]] == [100.0, 40.0]
    assert row["fetched_at"] == 1234 and row["plan_type"] == "SuperGrok"
    # Nothing was reset, so a later reading is not filtered either.
    db.upsert_provider_usage_snapshot("reset-grok", "grok", "SuperGrok",
                                      [{"type": "seven_day", "utilization": 100.0, "resets_at": str(OLD_RESET)}],
                                      None, {}, 2000)
    assert _windows()["windows"][0]["utilization"] == 100.0


@pytest.mark.asyncio
async def test_banked_reset_refills_the_exhausted_window():
    _grok_snapshot()
    before = int(time.time() * 1000)
    await provider_usage.note_banked_reset("reset-grok", {"outcome": "reset", "windows_reset": 1})
    row = _windows()
    assert row["windows"] == [REFILLED, {"type": "grok_chat", "utilization": 40.0, "resets_at": str(OLD_RESET)}]
    assert row["fetched_at"] >= before and row["plan_type"] == "SuperGrok"


@pytest.mark.asyncio
async def test_late_readings_cannot_bring_back_the_reset_window(monkeypatch):
    from app.db import provider_usage_snapshots

    _grok_snapshot()
    await provider_usage.note_banked_reset("reset-grok", {"outcome": "reset", "windows_reset": 1})
    refilled_at = _windows()["fetched_at"]

    def reading(windows, fetched_at):
        db.upsert_provider_usage_snapshot("reset-grok", "grok", "SuperGrok", windows, None, {}, fetched_at)
        return _windows()

    stale = {"type": "seven_day", "utilization": 100.0, "resets_at": str(OLD_RESET)}
    # Taken before the reset (a reading in flight, a peer's): older than the refill.
    assert reading([stale], refilled_at - 1)["windows"][0] == REFILLED
    # Taken after it, but the provider still reports the old window.
    assert reading([stale], refilled_at + 1)["windows"] == [REFILLED]
    # No reset time at all, or one derived from a reset-after value minutes
    # later, does not prove a new window either.
    assert reading([{**stale, "resets_at": None}], refilled_at + 2)["windows"] == [REFILLED]
    assert reading([{**stale, "resets_at": str(OLD_RESET + 600)}], refilled_at + 3)["windows"] == [REFILLED]
    # The provider's reading of the new window is stored, and is what a later
    # exhausted reading of that type is answered with.
    fresh = {"type": "seven_day", "utilization": 3.0, "resets_at": str(OLD_RESET + 3 * 86400)}
    assert reading([fresh], refilled_at + 4)["windows"] == [fresh]
    assert reading([stale], refilled_at + 5)["windows"] == [fresh]
    # Other windows (a product meter) are not filtered.
    chat = {"type": "grok_chat", "utilization": 100.0, "resets_at": str(OLD_RESET)}
    assert reading([fresh, chat], refilled_at + 6)["windows"] == [fresh, chat]
    # The guard is bounded.
    monkeypatch.setattr(provider_usage_snapshots, "RESET_GUARD_SECONDS", 0)
    provider_usage_snapshots._reset_guards.clear()
    assert reading([stale], refilled_at + 7)["windows"] == [stale]
    await provider_usage.note_banked_reset("reset-grok", {"outcome": "reset", "windows_reset": 1})
    assert _windows()["windows"] == [REFILLED]
    assert reading([stale], int(time.time() * 1000) + 10)["windows"] == [stale]


@pytest.mark.asyncio
async def test_banked_reset_leaves_a_retired_five_hour_window():
    """A 5-hour window whose reset has passed (a plan without one) is not refilled."""
    retired = {"type": "five_hour", "utilization": 100.0, "resets_at": str(int(time.time()) - 3600)}
    weekly = {"type": "seven_day", "utilization": 100.0, "resets_at": str(OLD_RESET)}
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", [retired, weekly], None, {}, 1234)
    await provider_usage.note_banked_reset("reset-codex", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-codex")["windows"] == [retired, {**weekly, "utilization": 0, "resets_at": None}]
    # Only the refilled type is guarded.
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", [retired], None, {},
                                      int(time.time() * 1000) + 10)
    assert _windows("reset-codex")["windows"] == [retired]


@pytest.mark.asyncio
async def test_banked_reset_uses_the_count_when_no_window_reads_full():
    # 99.6 is drawn as "100% used".
    five_hour = {"type": "five_hour", "utilization": 99.6, "resets_at": str(OLD_RESET - 3600)}
    weekly = {"type": "seven_day", "utilization": 80.0, "resets_at": str(OLD_RESET)}
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", [five_hour, weekly], None, {}, 1234)
    await provider_usage.note_banked_reset("reset-codex", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-codex")["windows"] == [{**five_hour, "utilization": 0, "resets_at": None}, weekly]
    # The only live window is the one the provider reset.
    db.upsert_provider_usage_snapshot("reset-codex2", "chatgpt", "prolite", [weekly], None, {}, 1234)
    await provider_usage.note_banked_reset("reset-codex2", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-codex2")["windows"] == [{**weekly, "utilization": 0, "resets_at": None}]


@pytest.mark.asyncio
async def test_supergrok_reset_refills_only_the_weekly_window():
    """A SuperGrok banked reset refills weekly usage, never a product meter."""
    _grok_snapshot(weekly=95.0, chat=99.6)
    await provider_usage.note_banked_reset("reset-grok", {"outcome": "reset", "windows_reset": 1})
    chat = {"type": "grok_chat", "utilization": 99.6, "resets_at": str(OLD_RESET)}
    assert _windows()["windows"] == [REFILLED, chat]
    # The product meter's later full readings are stored as read.
    full_chat = {**chat, "utilization": 100.0}
    db.upsert_provider_usage_snapshot("reset-grok", "grok", "SuperGrok", [REFILLED, full_chat], None, {},
                                      int(time.time() * 1000) + 10)
    assert _windows()["windows"] == [REFILLED, full_chat]


_NOW = int(time.time())
_WINDOW_SHAPES = {
    "weekly_live": ("seven_day", _NOW + 3 * 86400),
    "weekly_expired": ("seven_day", _NOW - 3600),
    "five_hour_live": ("five_hour", _NOW + 3600),
    "five_hour_retired": ("five_hour", _NOW - 3600),
    "product_meter": ("grok_chat", _NOW + 3 * 86400),
}


@pytest.mark.parametrize("count", [1, 2, None])
@pytest.mark.parametrize("used", [100.0, 99.7, 80.0])
@pytest.mark.parametrize("shape", list(_WINDOW_SHAPES))
@pytest.mark.parametrize("provider_type", ["chatgpt", "grok"])
def test_reset_target_table_for_a_single_window(provider_type, shape, used, count):
    """Every (provider, window, reading, count) cell, the window alone in the row."""
    from app.db.provider_usage_snapshots import reset_targets

    kind, resets_at = _WINDOW_SHAPES[shape]
    window = {"type": kind, "utilization": used, "resets_at": str(resets_at)}
    # Candidates: SuperGrok resets weekly only; a passed 5-hour window is retired.
    eligible = kind == "seven_day" if provider_type == "grok" else shape != "five_hour_retired"
    # A count of 1 or more singles out a lone candidate; no count means drawn as 100%.
    expected = eligible and (count is not None or used >= 99.5)
    assert reset_targets(provider_type, [window], count) == ([window] if expected else [])


def _w(kind, used, resets_at=None):
    return {"type": kind, "utilization": used,
            "resets_at": str(resets_at or _WINDOW_SHAPES["weekly_live"][1])}


@pytest.mark.parametrize("provider_type, windows, count, expected", [
    # Truly exhausted before rounded-full: the count of 1 is the weekly window.
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 99.6)], 1, ["seven_day"]),
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 99.6)], 2, ["seven_day", "five_hour"]),
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 99.6)], None, ["seven_day", "five_hour"]),
    # A tie the count cannot single out refills nothing.
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 100.0)], 1, []),
    ("chatgpt", [_w("seven_day", 99.6), _w("five_hour", 99.8)], 1, []),
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 100.0)], 2, ["seven_day", "five_hour"]),
    # Below 99.5 only once the fuller ranks are used up.
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 40.0)], 1, ["seven_day"]),
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 40.0)], None, ["seven_day"]),
    ("chatgpt", [_w("seven_day", 100.0), _w("five_hour", 40.0)], 2, ["seven_day", "five_hour"]),
    ("chatgpt", [_w("seven_day", 90.0), _w("five_hour", 40.0)], 1, []),
    # An expired weekly reading is still a target; a retired 5-hour one never.
    ("chatgpt", [_w("five_hour", 100.0, _NOW - 3600), _w("seven_day", 100.0, _NOW - 60)], 1, ["seven_day"]),
    ("chatgpt", [_w("seven_day", 100.0, _NOW - 60)], 1, ["seven_day"]),
    # Within a rank, a live reading before an expired weekly one (it may have
    # rolled over on its own): no tie between them.
    ("chatgpt", [_w("seven_day", 100.0, _NOW - 60), _w("five_hour", 100.0, _NOW + 3600)], 1, ["five_hour"]),
    ("chatgpt", [_w("seven_day", 100.0, _NOW - 60), _w("five_hour", 100.0, _NOW + 3600)], 2,
     ["five_hour", "seven_day"]),
    ("chatgpt", [_w("seven_day", 100.0, _NOW - 60), _w("five_hour", 100.0, _NOW + 3600)], None,
     ["five_hour", "seven_day"]),
    ("chatgpt", [_w("seven_day", 99.8, _NOW - 60), _w("five_hour", 99.6, _NOW + 3600)], 1, ["five_hour"]),
    ("chatgpt", [_w("seven_day", 99.8, _NOW - 60), _w("five_hour", 99.6, _NOW + 3600)], 2,
     ["five_hour", "seven_day"]),
    ("chatgpt", [_w("seven_day", 99.8, _NOW - 60), _w("five_hour", 99.6, _NOW + 3600)], None,
     ["five_hour", "seven_day"]),
    # Fullness still comes first: an expired weekly 100% before a live 99.6%.
    ("chatgpt", [_w("seven_day", 100.0, _NOW - 60), _w("five_hour", 99.6, _NOW + 3600)], 1, ["seven_day"]),
    # SuperGrok: product meters are never candidates, so they never tie.
    ("grok", [_w("seven_day", 100.0, _NOW - 3600), _w("grok_chat", 100.0)], 1, ["seven_day"]),
    ("grok", [_w("seven_day", 95.0), _w("grok_chat", 99.6)], None, []),
])
def test_reset_target_rule_across_windows(provider_type, windows, count, expected):
    from app.db.provider_usage_snapshots import reset_targets

    assert [w["type"] for w in reset_targets(provider_type, windows, count)] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_type", ["grok", "chatgpt"])
async def test_banked_reset_refills_a_weekly_reading_whose_deadline_passed(provider_type):
    """The cached weekly reading is from an ended period; the new one was used up
    elsewhere and the poll is deferred: the confirmed reset still refills it."""
    weekly = {"type": "seven_day", "utilization": 100.0, "resets_at": str(int(time.time()) - 3600)}
    db.upsert_provider_usage_snapshot("reset-expired", provider_type, None, [weekly], None, {}, 1234)
    await provider_usage.note_banked_reset("reset-expired", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-expired")["windows"] == [REFILLED]


@pytest.mark.asyncio
async def test_banked_reset_prefers_a_live_window_to_an_expired_weekly_one():
    """Both cached at 100%; weekly has since rolled over and the provider reset
    the 5-hour window (count 1): the 5-hour window is refilled."""
    weekly = {"type": "seven_day", "utilization": 100.0, "resets_at": str(int(time.time()) - 60)}
    five_hour = {"type": "five_hour", "utilization": 100.0, "resets_at": str(int(time.time()) + 3600)}
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", [five_hour, weekly], None, {}, 1234)
    await provider_usage.note_banked_reset("reset-codex", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-codex")["windows"] == [{**five_hour, "utilization": 0, "resets_at": None}, weekly]


@pytest.mark.asyncio
async def test_banked_reset_count_does_not_refill_a_rounded_full_window_too():
    """Weekly at 100% and 5-hour at 99.6% with one window reset: only weekly is
    refilled, and a genuine full 5-hour reading afterwards is stored as read."""
    weekly = {"type": "seven_day", "utilization": 100.0, "resets_at": str(OLD_RESET)}
    five_hour = {"type": "five_hour", "utilization": 99.6, "resets_at": str(int(time.time()) + 3600)}
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", [five_hour, weekly], None, {}, 1234)
    await provider_usage.note_banked_reset("reset-codex", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-codex")["windows"] == [five_hour, REFILLED]
    full = {**five_hour, "utilization": 100.0}
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", [full, weekly], None, {},
                                      int(time.time() * 1000) + 10)
    assert _windows("reset-codex")["windows"] == [full, REFILLED]


@pytest.mark.asyncio
async def test_rows_holding_the_guards_windows_are_flagged_until_a_reading():
    """What keeps a refill off paired workers: the raw flag the publisher skips."""
    from app.db.provider_usage_snapshots import RESET_REFILL

    _grok_snapshot()
    await provider_usage.note_banked_reset("reset-grok", {"outcome": "reset", "windows_reset": 1})
    assert _windows()["raw"].get(RESET_REFILL) is True
    at = int(time.time() * 1000) + 10
    stale = {"type": "seven_day", "utilization": 100.0, "resets_at": str(OLD_RESET)}
    db.upsert_provider_usage_snapshot("reset-grok", "grok", "SuperGrok", [stale], None, {"source": "x"}, at)
    assert _windows()["windows"] == [REFILLED] and _windows()["raw"].get(RESET_REFILL) is True
    # A capture without windows carries the refill over: still the guard's.
    db.upsert_provider_usage_snapshot("reset-grok", "grok", "SuperGrok", [REFILLED], None, {}, at)
    assert _windows()["raw"].get(RESET_REFILL) is True
    fresh = {"type": "seven_day", "utilization": 2.0, "resets_at": str(OLD_RESET + 3 * 86400)}
    db.upsert_provider_usage_snapshot("reset-grok", "grok", "SuperGrok", [fresh], None, {}, at + 1)
    assert RESET_REFILL not in _windows()["raw"]


@pytest.mark.asyncio
async def test_banked_reset_leaves_an_ambiguous_target():
    windows = [{"type": "five_hour", "utilization": 70.0, "resets_at": str(OLD_RESET - 3600)},
               {"type": "seven_day", "utilization": 90.0, "resets_at": str(OLD_RESET)}]
    db.upsert_provider_usage_snapshot("reset-codex", "chatgpt", "prolite", windows, None, {}, 1234)
    await provider_usage.note_banked_reset("reset-codex", {"outcome": "reset", "windows_reset": 1})
    assert _windows("reset-codex")["windows"] == windows
    assert _windows("reset-codex")["fetched_at"] == 1234


@pytest.mark.asyncio
async def test_stale_codex_capture_after_reset_keeps_the_refill():
    """The capture path the owner hit: a response carrying the pre-reset window."""
    def headers(used, reset_at, **extra):
        return {"x-codex-plan-type": "prolite", "x-codex-primary-used-percent": str(used),
                "x-codex-primary-window-minutes": "10080", "x-codex-primary-reset-at": str(reset_at), **extra}

    await provider_usage._persist_codex_capture("reset-codex", headers(100, OLD_RESET))
    assert _windows("reset-codex")["windows"][0]["utilization"] == 100.0
    await provider_usage.note_banked_reset("reset-codex", {"outcome": "reset", "windows_reset": 1})
    refilled = {"type": "seven_day", "utilization": 0, "resets_at": None}
    assert _windows("reset-codex")["windows"] == [refilled]

    # In flight at the reset, answered with the old window (reset-at drifts a little).
    await provider_usage._persist_codex_capture("reset-codex", headers(100, OLD_RESET + 30))
    assert _windows("reset-codex")["windows"] == [refilled]
    # The old window with no reset metadata, or only a reset-after value.
    no_reset = headers(100, OLD_RESET)
    del no_reset["x-codex-primary-reset-at"]
    await provider_usage._persist_codex_capture("reset-codex", no_reset)
    assert _windows("reset-codex")["windows"] == [refilled]
    await provider_usage._persist_codex_capture(
        "reset-codex", {**no_reset, "x-codex-primary-reset-after-seconds": str(OLD_RESET - int(time.time()) + 600)})
    assert _windows("reset-codex")["windows"] == [refilled]
    # A credits-only capture keeps the windows it found.
    await provider_usage._persist_codex_capture("reset-codex", {"x-codex-credits-has-credits": "false"})
    assert _windows("reset-codex")["windows"] == [refilled]
    # The provider's first reading of the new window replaces the refill.
    new_reset = OLD_RESET + 2 * 86400
    await provider_usage._persist_codex_capture("reset-codex", headers(1, new_reset))
    assert _windows("reset-codex")["windows"] == [
        {"type": "seven_day", "utilization": 1.0, "resets_at": str(new_reset)}]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["grok", "codex"])
async def test_consume_endpoints_refill_the_window(monkeypatch, kind):
    from app.api import model_providers
    from app.api.model_providers import CodexConsumeResetCreditRequest

    _grok_snapshot()
    result = {"outcome": "reset", "windows_reset": 1}
    monkeypatch.setattr(model_providers, f"_{kind}_reset_request_with_refresh", AsyncMock(return_value=result))
    endpoint = getattr(model_providers, f"{kind}_consume_rate_limit_reset_credit")
    body = CodexConsumeResetCreditRequest.model_construct(credit_id="c", idempotency_key="k")
    assert await endpoint("reset-grok", body, token="admin") == result
    assert _windows()["windows"][0] == REFILLED
