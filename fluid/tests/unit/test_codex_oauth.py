"""Codex OAuth: token-file round-trip, rotating refresh, proactive window, 401.

All offline — the token endpoint is an ``httpx.MockTransport``; no network."""

import base64
import io
import json
import os
import sys
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from fluid.providers.openai_responses import codex_oauth as ox
from fluid.providers.openai_responses.codex_oauth import (
    CodexAuth,
    StoredBundle,
    _needs_refresh,
    generate_pkce,
    load_bundle,
    save_bundle,
)


def _b64url(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def _jwt(claims: dict) -> str:
    return f"{_b64url({'alg': 'none'})}.{_b64url(claims)}.sig"


def _far_future_access() -> str:
    exp = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    return _jwt({"exp": exp})


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ─── PKCE ─────────────────────────────────────────────────────────────────────


def test_pkce_challenge_is_s256_of_verifier() -> None:
    import hashlib

    verifier, challenge = generate_pkce()
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert challenge == expected
    assert 43 <= len(verifier) <= 128


# ─── token-file round-trip ───────────────────────────────────────────────────


def test_token_file_round_trip_and_perms(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    bundle = StoredBundle(
        access_token="at",
        refresh_token="rt",
        id_token="it",
        account_id="acct_1",
        last_refresh=_now_iso(),
    )
    save_bundle(bundle, path)
    if sys.platform != "win32":  # POSIX file modes don't exist on Windows
        assert (os.stat(path).st_mode & 0o777) == 0o600
    loaded = load_bundle(path)
    assert loaded == bundle


def test_load_bundle_missing_returns_none(tmp_path) -> None:
    assert load_bundle(tmp_path / "nope.json") is None


def test_load_bundle_ignores_unknown_keys(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    path.write_text(json.dumps({"access_token": "a", "refresh_token": "r", "extra": 1}))
    loaded = load_bundle(path)
    assert loaded is not None
    assert loaded.access_token == "a"


# ─── proactive-refresh window ────────────────────────────────────────────────


def test_needs_refresh_proactive_8_day_interval() -> None:
    old = (datetime.now(UTC) - timedelta(days=9)).isoformat()
    bundle = StoredBundle(
        access_token=_far_future_access(), refresh_token="rt", last_refresh=old
    )
    assert _needs_refresh(bundle) is True


def test_needs_refresh_false_when_fresh() -> None:
    bundle = StoredBundle(
        access_token=_far_future_access(), refresh_token="rt", last_refresh=_now_iso()
    )
    assert _needs_refresh(bundle) is False


def test_needs_refresh_true_when_exp_within_skew() -> None:
    exp = int((datetime.now(UTC) + timedelta(minutes=2)).timestamp())
    bundle = StoredBundle(
        access_token=_jwt({"exp": exp}), refresh_token="rt", last_refresh=_now_iso()
    )
    assert _needs_refresh(bundle) is True


def test_needs_refresh_true_when_never_refreshed() -> None:
    bundle = StoredBundle(access_token="x", refresh_token="rt", last_refresh=None)
    assert _needs_refresh(bundle) is True


# ─── rotating refresh via CodexAuth ──────────────────────────────────────────


def _token_endpoint(calls: list, *, rotate_to: str):
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == ox.TOKEN_URL
        body = json.loads(request.content)
        assert body["grant_type"] == "refresh_token"
        calls.append(body["refresh_token"])
        return httpx.Response(
            200,
            json={
                "access_token": _far_future_access(),
                "refresh_token": rotate_to,
                "id_token": _jwt({"chatgpt_account_id": "acct_new"}),
            },
        )

    return handler


async def test_get_access_token_refreshes_and_persists_rotation(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    save_bundle(
        StoredBundle(
            access_token="at_old",
            refresh_token="rt_old",
            account_id="acct_old",
            last_refresh=old,
        ),
        path,
    )
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new")))
    auth = CodexAuth(token_path=path, client=http)

    token = await auth.get_access_token()
    assert token == (await auth.get_access_token())  # second call is a no-op
    await http.aclose()

    # Exactly one refresh POST, sent with the OLD refresh token.
    assert calls == ["rt_old"]
    # Rotation persisted; account id updated from the fresh id_token.
    on_disk = load_bundle(path)
    assert on_disk.refresh_token == "rt_new"
    assert on_disk.account_id == "acct_new"
    assert auth.account_id == "acct_new"


def test_account_id_is_read_from_the_stored_bundle_before_any_token_fetch(tmp_path) -> None:
    """The cache probe reads the routing headers, account id included, before
    the first request fetches a token. An account id that appeared only after
    that fetch made the first two calls look like a routing change."""
    path = tmp_path / "codex_auth.json"
    save_bundle(
        StoredBundle(access_token="at", refresh_token="rt", account_id="acct_1",
                     last_refresh=_now_iso()),
        path,
    )
    assert CodexAuth(token_path=path).account_id == "acct_1"
    assert CodexAuth(token_path=tmp_path / "absent.json").account_id is None


async def test_get_access_token_raises_without_stored_bundle(tmp_path) -> None:
    auth = CodexAuth(token_path=tmp_path / "absent.json")
    with pytest.raises(ox.CodexAuthError):
        await auth.get_access_token()


# ─── on_401: refresh once, skip when a peer already rotated ──────────────────


async def test_on_401_refreshes_once(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    save_bundle(
        StoredBundle(
            access_token=_far_future_access(),  # not proactively due
            refresh_token="rt_old",
            last_refresh=_now_iso(),
        ),
        path,
    )
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new")))
    auth = CodexAuth(token_path=path, client=http)

    await auth.get_access_token()  # loads bundle; no refresh (fresh)
    assert calls == []
    await auth.on_401()  # forces exactly one refresh
    await http.aclose()

    assert calls == ["rt_old"]
    assert load_bundle(path).refresh_token == "rt_new"


async def test_on_401_skips_post_when_peer_already_rotated(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    save_bundle(
        StoredBundle(
            access_token="at_stale", refresh_token="rt_old", last_refresh=_now_iso()
        ),
        path,
    )
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new")))
    auth = CodexAuth(token_path=path, client=http)
    await auth.get_access_token()  # in-memory access = "at_stale"

    # A peer refreshed and wrote a new bundle to disk while we held the stale one.
    save_bundle(
        StoredBundle(
            access_token="at_peer", refresh_token="rt_peer", last_refresh=_now_iso()
        ),
        path,
    )
    await auth.on_401()
    await http.aclose()

    # No POST — the disk token differs from ours, so we adopt it instead.
    assert calls == []
    assert auth._bundle.access_token == "at_peer"


async def test_late_401_for_an_already_renewed_token_does_not_refresh_again(tmp_path) -> None:
    """Two requests go out with token A. The first 401 renews A to B; the
    second 401, for A, lands afterwards. It must leave B in place rather than
    rotate B to C (each extra rotation is a token-endpoint call and a chance
    to trip refresh-token reuse detection)."""
    path = tmp_path / "codex_auth.json"
    save_bundle(
        StoredBundle(access_token="at_a", refresh_token="rt_a", last_refresh=_now_iso()),
        path,
    )
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_b")))
    auth = CodexAuth(token_path=path, client=http)
    first = await auth.get_access_token()
    second = await auth.get_access_token()
    assert first == second == "at_a"

    await auth.on_401(first)  # renews A → B
    renewed = auth._bundle.access_token
    await auth.on_401(second)  # late 401 for A: B is already current
    await http.aclose()

    assert calls == ["rt_a"]
    assert auth._bundle.access_token == renewed != "at_a"
    assert load_bundle(path).refresh_token == "rt_b"


# ─── refresh error mapping ───────────────────────────────────────────────────


async def test_refresh_permanent_failure_is_flagged(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "refresh_token_reused"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ox.CodexAuthError) as ei:
            await ox.refresh_tokens("rt", client=http)
        assert ei.value.is_permanent is True
    finally:
        await http.aclose()


def test_build_authorize_url_has_pkce_challenge() -> None:
    start = ox.build_authorize_url("http://localhost:1455/auth/callback")
    assert start.url.startswith(ox.AUTHORIZE_URL + "?")
    assert "code_challenge=" in start.url
    assert "code_challenge_method=S256" in start.url
    assert start.redirect_uri == "http://localhost:1455/auth/callback"


# ─── the token store: atomic writes, one rotation across processes ───────────


def test_save_bundle_replaces_atomically_and_leaves_no_temp_file(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    save_bundle(StoredBundle(access_token="a1", refresh_token="r1"), path)
    save_bundle(StoredBundle(access_token="a2", refresh_token="r2"), path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["codex_auth.json"]
    assert load_bundle(path).refresh_token == "r2"


async def test_refresh_adopts_a_peer_rotation_instead_of_reposting(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    save_bundle(
        StoredBundle(access_token="at_old", refresh_token="rt_old", last_refresh=old), path
    )
    calls: list = []
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new"))
    )
    auth = CodexAuth(token_path=path, client=http)
    auth._ensure_loaded()  # this process's view: rt_old, due for refresh

    # Another process rotates the credential on disk first.
    save_bundle(
        StoredBundle(
            access_token=_far_future_access(), refresh_token="rt_peer",
            last_refresh=_now_iso(),
        ),
        path,
    )
    await auth.get_access_token()
    await http.aclose()

    # Re-posting rt_old would have killed the credential as reused.
    assert calls == []
    assert auth._bundle is not None and auth._bundle.refresh_token == "rt_peer"


async def test_refresh_gives_up_when_another_process_holds_the_lock(
    tmp_path, monkeypatch
) -> None:
    from fluid._filelock import file_lock

    path = tmp_path / "codex_auth.json"
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    save_bundle(
        StoredBundle(access_token="at_old", refresh_token="rt_old", last_refresh=old), path
    )
    monkeypatch.setattr(ox, "REFRESH_LOCK_WAIT", 0.05)
    calls: list = []
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new"))
    )
    auth = CodexAuth(token_path=path, client=http)

    with file_lock(path.with_name(path.name + ".lock")) as held:
        assert held
        with pytest.raises(ox.CodexAuthError) as info:
            await auth.get_access_token()
    await http.aclose()

    assert info.value.code == "refresh_lock_timeout"
    assert calls == []
    # The lock released, the refresh goes through.
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new"))
    )
    auth = CodexAuth(token_path=path, client=http)
    await auth.get_access_token()
    await http.aclose()
    assert calls == ["rt_old"]


# ─── access-only copies (benchmark containers) never refresh ─────────────────


def _access(minutes: float) -> str:
    return _jwt({"exp": int((datetime.now(UTC) + timedelta(minutes=minutes)).timestamp())})


def _refusing_endpoint(calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    return handler


def test_access_only_copy_drops_the_refresh_and_id_tokens() -> None:
    bundle = StoredBundle(access_token="at", refresh_token="rt", id_token="it",
                          account_id="acct_1", last_refresh=_now_iso())
    copy = ox.access_only_copy(bundle)
    assert (copy.access_token, copy.refresh_token, copy.id_token, copy.account_id) == (
        "at", "", None, "acct_1")


async def test_access_only_copy_is_used_without_refreshing_even_when_due(tmp_path) -> None:
    """A copy that never refreshed (no last_refresh: due by the 8-day rule) is
    used as is: the refresh POST is what would kill the shared login."""
    path = tmp_path / "codex_auth.json"
    token = _access(30)
    save_bundle(StoredBundle(access_token=token, refresh_token="", account_id="acct_1"), path)
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_refusing_endpoint(calls)))
    auth = CodexAuth(token_path=path, client=http)
    assert await auth.get_access_token() == token
    # Within the usual 5-minute skew: still used, still no refresh.
    save_bundle(StoredBundle(access_token=_access(1), refresh_token=""), path)
    assert await CodexAuth(token_path=path, client=http).get_access_token()
    await http.aclose()
    assert calls == []


async def test_access_only_copy_fails_clearly_once_expired_or_refused(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    save_bundle(StoredBundle(access_token=_access(-1), refresh_token=""), path)
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_refusing_endpoint(calls)))
    with pytest.raises(ox.CodexAuthError) as expired:
        await CodexAuth(token_path=path, client=http).get_access_token()
    assert expired.value.code == "access_token_expired"

    token = _access(30)
    save_bundle(StoredBundle(access_token=token, refresh_token=""), path)
    auth = CodexAuth(token_path=path, client=http)
    await auth.get_access_token()
    with pytest.raises(ox.CodexAuthError) as refused:
        await auth.on_401(token)
    await http.aclose()
    assert refused.value.code == "refresh_unavailable"
    assert calls == []


async def test_fresh_bundle_keeps_a_token_with_enough_time_left(tmp_path) -> None:
    path = tmp_path / "codex_auth.json"
    token = _access(55)
    save_bundle(StoredBundle(access_token=token, refresh_token="rt", last_refresh=_now_iso()), path)
    calls: list = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(_refusing_endpoint(calls)))
    bundle = await CodexAuth(token_path=path, client=http).fresh_bundle(45 * 60)
    await http.aclose()
    assert bundle.access_token == token
    assert calls == []


async def test_fresh_bundle_refreshes_a_short_token_once_across_holders(tmp_path) -> None:
    """Two holders of the same file (parallel trials) that both find the
    token short refresh it once: the second adopts the first's rotation."""
    path = tmp_path / "codex_auth.json"
    save_bundle(StoredBundle(access_token=_access(10), refresh_token="rt_old",
                             last_refresh=_now_iso()), path)
    calls: list = []
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(_token_endpoint(calls, rotate_to="rt_new"))
    )
    first = CodexAuth(token_path=path, client=http)
    second = CodexAuth(token_path=path, client=http)
    a = await first.fresh_bundle(45 * 60)
    b = await second.fresh_bundle(45 * 60)
    await http.aclose()
    assert calls == ["rt_old"]
    assert a.access_token == b.access_token
    assert load_bundle(path).refresh_token == "rt_new"


async def test_fresh_bundle_refuses_an_access_only_file_and_a_token_still_short(
    tmp_path,
) -> None:
    path = tmp_path / "codex_auth.json"
    save_bundle(StoredBundle(access_token=_access(50), refresh_token=""), path)
    with pytest.raises(ox.CodexAuthError) as copy:
        await CodexAuth(token_path=path).fresh_bundle(45 * 60)
    assert copy.value.code == "refresh_unavailable"

    # The refreshed token lives 30 min; the caller needs 45: refuse it rather
    # than start a trial that would outlive its token.
    save_bundle(StoredBundle(access_token=_access(1), refresh_token="rt_old",
                             last_refresh=_now_iso()), path)
    short = _access(30)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": short, "refresh_token": "rt_new"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ox.CodexAuthError) as expiring:
        await CodexAuth(token_path=path, client=http).fresh_bundle(45 * 60)
    await http.aclose()
    assert expiring.value.code == "access_token_expiring"
    assert short not in str(expiring.value)


# ─── `fluid run --provider chatgpt` builds the client on the login ───────────


def test_chatgpt_provider_builds_a_codex_client_on_the_login(tmp_path, monkeypatch) -> None:
    from fluid.config.loader import _build_provider_client, load_config
    from fluid.providers.openai_responses.client import (
        CODEX_RESPONSES_URL,
        OpenAIResponsesClient,
    )

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    login = tmp_path / "logins" / "bench.json"
    save_bundle(StoredBundle(access_token=_far_future_access(), refresh_token="rt",
                             account_id="acct_1", last_refresh=_now_iso()), login)
    config = load_config(
        cwd=tmp_path, include_system=False, include_user=False, env={},
        overrides={"default_provider": "chatgpt",
                   "providers": {"chatgpt": {"token_file": "~/logins/bench.json"}}},
    )
    client = _build_provider_client(config, config.default_provider)
    assert isinstance(client, OpenAIResponsesClient)
    assert isinstance(client._auth, CodexAuth)
    assert client._auth.token_path == login  # "~" expanded
    assert client._auth.account_id == "acct_1"
    assert client._base_url == CODEX_RESPONSES_URL
    assert client._api_key == ""  # no key needed or read

    # Without token_file: the file `fluid login chatgpt` writes by default.
    default = load_config(cwd=tmp_path, include_system=False, include_user=False, env={})
    assert _build_provider_client(default, "chatgpt")._auth.token_path == ox.DEFAULT_TOKEN_PATH


def test_chatgpt_auth_mode_needs_the_responses_kind() -> None:
    from fluid.config.model import ProviderConfig

    with pytest.raises(ValueError, match="openai_responses"):
        ProviderConfig.from_dict({"kind": "anthropic", "auth_mode": "chatgpt"})
    assert ProviderConfig.from_dict(
        {"kind": "openai_responses", "auth_mode": "chatgpt", "token_file": "x.json"}
    ).token_file == "x.json"


async def test_device_login_saves_the_bundle_and_prints_no_token(tmp_path, monkeypatch) -> None:
    import io

    from fluid.cli import __main__ as cli

    access = _far_future_access()
    polls = []

    async def start():
        return ox.DeviceCodeStart(device_code="dc", user_code="ABCD-1234", code_verifier="v",
                                  verification_uri="https://example.test/device",
                                  interval=0, expires_in=60)

    async def poll(device_code, code_verifier, user_code):
        polls.append(device_code)
        if len(polls) == 1:
            raise ox.CodexAuthPending()
        return ox.TokenBundle(access_token=access, refresh_token="rt_new", account_id="acct_1")

    async def no_sleep(_):
        return None

    monkeypatch.setattr(ox, "start_device_code", start)
    monkeypatch.setattr(ox, "poll_device_code", poll)
    monkeypatch.setattr(cli.asyncio, "sleep", no_sleep)
    out = io.StringIO()
    target = tmp_path / "bench.json"
    assert await cli._device_login(target, out=out) == 0
    assert load_bundle(target).refresh_token == "rt_new"
    if sys.platform != "win32":
        assert os.stat(target).st_mode & 0o777 == 0o600
    printed = out.getvalue()
    assert "ABCD-1234" in printed and str(target) in printed
    assert access not in printed and "rt_new" not in printed


def _device_poll_replies(monkeypatch, replies: list[httpx.Response]) -> list[str]:
    """Route the real poll through a mock endpoint answering ``replies`` in turn."""
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return replies.pop(0)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    real_post = ox._post

    async def post(_client, url, **kwargs):
        return await real_post(http, url, **kwargs)

    async def start():
        return ox.DeviceCodeStart(device_code="dc", user_code="ABCD-1234", code_verifier="v",
                                  verification_uri="https://example.test/device",
                                  interval=0, expires_in=60)

    async def no_sleep(_):
        return None

    from fluid.cli import __main__ as cli

    monkeypatch.setattr(ox, "_post", post)
    monkeypatch.setattr(ox, "start_device_code", start)
    monkeypatch.setattr(cli.asyncio, "sleep", no_sleep)
    return urls


async def test_device_login_waits_through_pending_http_statuses(tmp_path, monkeypatch) -> None:
    """The poll answers 403/404 until the code is approved (as codex-rs
    expects); a body without a pending code must not end the sign-in."""
    from fluid.cli import __main__ as cli

    access = _far_future_access()
    urls = _device_poll_replies(monkeypatch, [
        httpx.Response(403, text="Forbidden"),
        httpx.Response(404, json={"error": {"code": "deviceauth_authorization_unknown"}}),
        httpx.Response(200, json={"access_token": access, "refresh_token": "rt_new"}),
    ])
    target = tmp_path / "bench.json"
    assert await cli._device_login(target, out=io.StringIO()) == 0
    assert len(urls) == 3 and all(u == ox.DEVICE_TOKEN_URL for u in urls)
    assert load_bundle(target).refresh_token == "rt_new"


@pytest.mark.parametrize("reply", [
    httpx.Response(403, json={"error": {"code": "deviceauth_access_denied"}}),
    httpx.Response(404, json={"error": "expired_token"}),
    httpx.Response(400, text="Bad Request"),
])
async def test_device_login_stops_on_a_final_poll_error(tmp_path, monkeypatch, reply) -> None:
    from fluid.cli import __main__ as cli

    urls = _device_poll_replies(monkeypatch, [reply])
    target = tmp_path / "bench.json"
    assert await cli._device_login(target, out=io.StringIO()) == 1
    assert len(urls) == 1 and not target.exists()


async def test_device_login_gives_up_at_the_code_deadline(tmp_path, monkeypatch) -> None:
    from fluid.cli import __main__ as cli

    import itertools

    clock = itertools.count(0, 30)  # 30 s per reading; the code lasts 60 s
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    urls = _device_poll_replies(monkeypatch, [httpx.Response(403) for _ in range(10)])
    target = tmp_path / "bench.json"
    assert await cli._device_login(target, out=io.StringIO()) == 1
    assert 0 < len(urls) < 10 and not target.exists()
