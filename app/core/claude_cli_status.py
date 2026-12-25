"""What the stock Claude Code CLI says about its own sign-in.

To learn whether the CLI is signed in, and as whom, AI Shuffle asks the CLI:
``claude auth status``. That command prints JSON by default (``--json`` is
accepted and is the default) and exits 0 when signed in, 1 when not. The fields
read here are ``loggedIn``, ``authMethod``, ``apiProvider``, ``email``,
``orgName``, ``orgId``, ``configDirectory`` and ``subscriptionType``; every
one is optional, unknown fields are ignored, and a
reply that is not JSON falls back to the plain-text form and then to the exit
code alone. ``orgId`` and ``configDirectory`` stay server-side (``to_dict``
leaves them out); the Claude usage-reset client needs them. A missing binary, a CLI without the ``auth`` command, a timeout or
garbage output all produce a status with ``error`` set instead of an exception.

``subscriptionType`` is ``max`` for both Max and Ultra, so for a claude.ai
sign-in the probe also runs ``claude auth status --text`` and takes the plan
from its ``Login method: Claude <Tier> account`` line ("ultra"), keeping the
JSON value when that run fails or prints another shape.

Who is signed in is always asked with ``auth status --json``. The version and
the plan name say nothing about that, so their two extra runs are skipped for
up to five minutes: the version while the program file is the same one, the
plan name while the folder, account and JSON plan are the same. A forced
refresh and ``invalidate()`` ask for them again.

The result is cached briefly: a positive answer for a minute, a negative one
for a few seconds so a login done in another terminal shows up quickly.
``invalidate()`` drops the cache after a login or logout the app ran itself,
together with every sign-in check :mod:`app.core.claude_subscriptions` holds.

When a probe finds that the sign-in or the plan changed since the previous
readable probe, ``get_status`` publishes a ``settings`` resource change. Every
open client re-reads ``/api/models`` on that event, and the model picker lists
Claude models only while the registry reports a Claude sign-in, so a sign-in
done on one device (or in a terminal) shows up in every composer without a
reload. The first probe of the process publishes nothing.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from app.core.claude_subscriptions import TurnCheck

logger = logging.getLogger(__name__)

POSITIVE_TTL_SECONDS = 60.0
NEGATIVE_TTL_SECONDS = 5.0
_COMMAND_TIMEOUT_SECONDS = 15.0
_DETAILS_MAX_AGE_SECONDS = 300.0

# Environment variables that would make the CLI report a key instead of its own
# login. The API key is shown separately in Settings and is injected only into
# agent runs, so the probe asks about the CLI's sign-in alone.
_STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")

_METHOD_LABELS = {
    "claude.ai": "Claude account",
    "oauth_token": "Claude account token",
    "api_key_helper": "API key helper",
    "third_party": "Third-party provider",
    "api_key": "API key",
    "none": "Not signed in",
}

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+.][0-9A-Za-z.]+)?")
# ``Login method: Claude Ultra account`` in ``claude auth status --text``. The
# JSON form's ``subscriptionType`` is ``max`` for both Max and Ultra (CLI
# 2.1.316), so the tier is read from this line.
_TIER_RE = re.compile(
    r"^\s*login method\s*:\s*claude\s+([a-z][a-z0-9]*)\s+account\s*$", re.IGNORECASE | re.MULTILINE
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@dataclass
class ClaudeCliStatus:
    """One probe result. Every field is what the CLI printed, or None."""

    installed: bool = False
    signed_in: Optional[bool] = None
    auth_method: Optional[str] = None
    auth_method_label: Optional[str] = None
    email: Optional[str] = None
    org_name: Optional[str] = None
    plan: Optional[str] = None
    api_provider: Optional[str] = None
    cli_version: Optional[str] = None
    binary_path: Optional[str] = None
    error: Optional[str] = None
    checked_at: float = field(default_factory=time.time)
    # Server-side only: the organization the reset endpoints are scoped to and
    # the CLI's config directory (where its sign-in lives).
    org_id: Optional[str] = None
    config_dir: Optional[str] = None
    # That directory only when the CLI itself named it, never inferred.
    reported_dir: Optional[str] = None
    # The shared selection and local folder actually used by this probe.
    # None as the folder id denotes the stock home, not inheritance.
    selected_home: Optional[tuple[str, Optional[str]]] = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data.pop("org_id", None)
        data.pop("config_dir", None)
        data.pop("reported_dir", None)
        data.pop("selected_home", None)
        return data


def _probe_env(home_env: Optional[dict] = None) -> dict:
    """The probe's env. ``home_env`` picks one sign-in folder (``{}`` is the
    default folder); None uses the active saved sign-in
    (:mod:`app.core.claude_subscriptions`)."""
    from fluid.tools.child_env import claude_program_env, scrub_child_env

    from app.core import claude_cli_home, claude_subscriptions

    if home_env is None:
        target = claude_subscriptions.shared_target()
        if target is not None:
            home_env = claude_subscriptions.verified_home_env(target)
    # Only unpinned legacy behavior may restore the worker's OAuth token.
    # A folder probe must identify the sign-in on disk, not the host token.
    inherited = claude_program_env() if home_env is None else scrub_child_env()
    env = {k: v for k, v in inherited.items() if k.upper() not in _STRIPPED_ENV}
    env.setdefault("NO_COLOR", "1")
    if home_env is None:
        env.update(claude_subscriptions.legacy_home_env())
    else:
        claude_cli_home.bind_sign_in(env, home_env)
    return env


def _run(argv: list[str], env: Optional[dict] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=_COMMAND_TIMEOUT_SECONDS,
        stdin=subprocess.DEVNULL,
        env=_probe_env() if env is None else env,
    )


def _default_resolver() -> str:
    """The same PATH-only resolution the delegated loop uses."""
    from app.core.provider.harness_adapter import _resolve_claude_cmd

    return _resolve_claude_cmd()[0]


def _string(value) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_json(text: str) -> Optional[dict]:
    """The first JSON object in *text*, tolerating banners around it."""
    start = text.find("{")
    while start != -1:
        end = text.rfind("}")
        while end > start:
            try:
                value = json.loads(text[start:end + 1])
            except ValueError:
                end = text.rfind("}", start, end)
                continue
            return value if isinstance(value, dict) else None
        start = text.find("{", start + 1)
    return None


def parse_json_status(data: dict, status: ClaudeCliStatus) -> None:
    """Fill *status* from the ``claude auth status`` JSON object."""
    logged_in = data.get("loggedIn", data.get("logged_in"))
    method = _string(data.get("authMethod", data.get("auth_method")))
    status.auth_method = method
    status.api_provider = _string(data.get("apiProvider", data.get("api_provider")))
    status.email = _string(data.get("email", data.get("emailAddress")))
    status.org_name = _string(data.get("orgName", data.get("organizationName")))
    status.org_id = _string(data.get("orgId", data.get("organizationUuid")))
    status.config_dir = status.reported_dir = _string(data.get("configDirectory"))
    status.plan = _string(data.get("subscriptionType", data.get("plan")))
    if isinstance(logged_in, bool):
        status.signed_in = logged_in
    elif method is not None:
        status.signed_in = method != "none"
    # A key in the environment is not a CLI sign-in; the probe strips the
    # usual variable, but a key from elsewhere must not read as one either.
    if method == "api_key":
        status.signed_in = False


def parse_text_status(text: str, status: ClaudeCliStatus) -> None:
    """Best effort for the human-readable form (``claude auth status --text``)."""
    lowered = text.lower()
    if "not logged in" in lowered or "not signed in" in lowered:
        status.signed_in = False
    email = _EMAIL_RE.search(text)
    if email:
        status.email = email.group(0)
    for line in text.splitlines():
        label, sep, value = line.partition(":")
        if not sep:
            continue
        key, value = label.strip().lower(), value.strip()
        if key in ("login method", "auth method") and value:
            status.auth_method_label = value
        elif key in ("organization", "org") and value:
            status.org_name = value
        elif key in ("plan", "subscription") and value:
            status.plan = value
    if status.plan is None:
        status.plan = parse_text_tier(text)


def parse_text_tier(text: str) -> Optional[str]:
    """The plan tier in ``claude auth status --text`` ("ultra"), or None."""
    match = _TIER_RE.search(text or "")
    return match.group(1).lower() if match else None


def _text_tier(binary: str, run: Callable) -> Optional[str]:
    """The tier from the CLI's text status; None when it fails or reads otherwise."""
    try:
        result = run([binary, "auth", "status", "--text"])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_text_tier(result.stdout or "")


def _supports_auth_status(binary: str, run: Optional[Callable] = None) -> bool:
    try:
        result = (run or _run)([binary, "auth", "--help"])
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and "status" in (result.stdout + result.stderr).lower()


_auth_support: dict[tuple[str, Optional[str]], bool] = {}

# Version and plan name only, never whether or as whom the CLI is signed in.
_details: dict[tuple, tuple[float, str]] = {}


def _recall(key: Optional[tuple]) -> Optional[str]:
    held = _details.get(key) if key is not None else None
    return held[1] if held is not None and time.monotonic() - held[0] < _DETAILS_MAX_AGE_SECONDS else None


def _remember(key: Optional[tuple], value: Optional[str]) -> None:
    if key is None or not value:
        return
    if len(_details) >= 64:
        _details.clear()
    _details[key] = (time.monotonic(), value)


def _program_key(binary: str) -> Optional[tuple]:
    """The program file itself, links followed; an update in place changes it."""
    try:
        info = os.stat(binary)
        return ("version", os.path.realpath(binary), info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    except (OSError, ValueError):
        return None


def program_identity() -> Optional[tuple]:
    """The ``claude`` a launch would start now: its path, then its file's identity. None when unknown."""
    try:
        binary = _default_resolver()
    except Exception:  # noqa: BLE001 — a missing CLI is reported by the probe
        return None
    key = _program_key(binary)
    return None if key is None else (binary, *key)


def _env_config_dir(env: dict) -> Optional[str]:
    """The sign-in folder a ``claude`` run with this env uses: its config dir, else the home's ``.claude``."""
    named = {name.upper(): value for name, value in env.items()}
    base = named.get("CLAUDE_CONFIG_DIR")
    if base:
        return base
    home_dir = named.get("HOME") or named.get("USERPROFILE")
    return os.path.join(home_dir, ".claude") if home_dir else None


def _with_config_dir(status: ClaudeCliStatus, env: dict) -> ClaudeCliStatus:
    """Keep ``config_dir`` only for a sign-in the CLI read from that folder.

    *env* is the environment the probe ran with. A sign-in that came from a
    token in it (or any method but the CLI's own stored Claude account) was
    not read from a folder, so the status names none: the file there could be
    another account's. Otherwise the folder is the one the CLI named, or the
    one *env* points it at when its answer left that out (older CLIs).
    """
    from fluid.tools.child_env import CLAUDE_OAUTH_TOKEN_ENV

    from_env = any(name.upper() == CLAUDE_OAUTH_TOKEN_ENV and value for name, value in env.items())
    if not status.signed_in or status.auth_method != "claude.ai" or from_env:
        status.config_dir = None
    elif not status.config_dir:
        status.config_dir = _env_config_dir(env)
    return status


def probe(resolver: Optional[Callable[[], str]] = None) -> ClaudeCliStatus:
    """Run the CLI's own status command once, uncached, for the active sign-in. Never raises."""
    from app.core import claude_subscriptions as subscriptions

    target = subscriptions.shared_target()
    if target is not None:
        try:
            home_id, status = subscriptions.shared_home(target, force=True)
            return replace(status, selected_home=(target, home_id))
        except subscriptions.SubscriptionError as exc:
            try:
                binary = (resolver or _default_resolver)()
            except Exception:  # The CLI may not be installed on this peer yet.
                binary = None
            return ClaudeCliStatus(installed=bool(binary), binary_path=binary, signed_in=False, error=str(exc))
    try:
        env = _probe_env()
    except Exception:  # noqa: BLE001 — the probe below reports what went wrong
        return replace(_probe(resolver, None), config_dir=None)
    return _with_config_dir(_probe(resolver, lambda argv: _run(argv, env), _env_config_dir(env)), env)


def probe_home(home_env: dict, resolver: Optional[Callable[[], str]] = None) -> ClaudeCliStatus:
    """``claude auth status`` for one sign-in folder (``{}``: the default one).

    Uncached and never raises; the shared cache keeps describing the active
    sign-in. This is the only way a saved sign-in's email and plan are read.
    """
    env = _probe_env(home_env)
    return _with_config_dir(_probe(resolver, lambda argv: _run(argv, env), _env_config_dir(env)), env)


def run_home(args: list[str], home_env: dict) -> subprocess.CompletedProcess:
    """Run one ``claude`` subcommand (``auth logout``) against a sign-in folder."""
    return _run([_default_resolver(), *args], _probe_env(home_env))


def _probe(resolver: Optional[Callable[[], str]], run: Optional[Callable],
           folder: Optional[str] = None) -> ClaudeCliStatus:
    """``folder`` is the sign-in folder the plan name is remembered for; None asks for it every time."""
    run = run or _run
    status = ClaudeCliStatus()
    try:
        binary = (resolver or _default_resolver)()
    except Exception as exc:  # ClaudeCliMissingError and anything unexpected
        status.error = str(exc) or "The Claude Code CLI is not installed."
        return status
    status.installed = True
    status.binary_path = binary

    program = _program_key(binary)
    status.cli_version = _recall(program)
    if status.cli_version is None:
        try:
            version = run([binary, "--version"])
            match = _VERSION_RE.search(version.stdout or "")
            status.cli_version = match.group(0) if match else None
        except (OSError, subprocess.SubprocessError) as exc:
            status.installed = False
            status.error = f"The Claude Code CLI at {binary} could not be started: {type(exc).__name__}"
            return status
        _remember(program, status.cli_version)

    key = (binary, status.cli_version)
    if key not in _auth_support:
        _auth_support[key] = _supports_auth_status(binary, run)
    if not _auth_support[key]:
        status.error = ("This Claude Code CLI has no `claude auth status` command. "
                        "Update the CLI (`claude update`) and check again.")
        return status

    try:
        result = run([binary, "auth", "status", "--json"])
        if result.returncode not in (0, 1) or "unknown option" in (result.stderr or "").lower():
            result = run([binary, "auth", "status"])
    except subprocess.TimeoutExpired:
        status.error = "`claude auth status` did not answer in time."
        return status
    except (OSError, subprocess.SubprocessError) as exc:
        status.error = f"`claude auth status` could not run: {type(exc).__name__}"
        return status

    output = result.stdout or ""
    data = _extract_json(output)
    if data is not None:
        parse_json_status(data, status)
        if status.signed_in and status.auth_method == "claude.ai":
            # Max and Ultra both read "max" in JSON; the text form names the tier.
            plan = None if folder is None else (
                "plan", folder, status.email, status.org_id, status.plan, _string(data.get("planTier")))
            tier = _recall(plan)
            if tier is None:
                tier = _text_tier(binary, run)
                _remember(plan, tier)
            status.plan = tier or status.plan
    else:
        parse_text_status(output + "\n" + (result.stderr or ""), status)
    if status.signed_in is None and result.returncode in (0, 1):
        status.signed_in = result.returncode == 0
    if status.signed_in is None:
        status.error = "`claude auth status` gave an answer AI Shuffle could not read."
    if status.auth_method and not status.auth_method_label:
        status.auth_method_label = _METHOD_LABELS.get(status.auth_method, status.auth_method)
    if not status.signed_in:
        # Nothing about an account is shown for a CLI that is not signed in.
        status.email = status.org_name = status.plan = status.org_id = None
    return status


# ─── Cache ──────────────────────────────────────────────────────────────────

_lock = threading.Lock()
_cached: Optional[ClaudeCliStatus] = None
_cached_at = 0.0
# ``(signed_in, plan)`` from the last probe that could read the sign-in. Kept
# apart from the cache because ``invalidate()`` drops the cache on the very
# login this is meant to notice.
_last_account: Optional[tuple] = None


def announce_account_change() -> None:
    """Tell open clients the active Claude sign-in changed (a saved-login switch)."""
    _announce_account_change()


def _announce_account_change() -> None:
    """Tell open clients to re-read settings-derived state (the model registry)."""
    from app.core.resource_sync import mutation

    @mutation("settings", database=False)
    def claude_account_changed() -> bool:
        return True

    try:
        claude_account_changed()
    except Exception:  # noqa: BLE001 — a lost refresh hint must not fail the probe
        logger.warning("Could not announce the Claude Code sign-in change", exc_info=True)


def get_status(force: bool = False, resolver: Optional[Callable[[], str]] = None,
               turn: Optional[TurnCheck] = None) -> ClaudeCliStatus:
    """The cached probe result, re-running the probe when it is stale.

    Blocking (spawns the CLI on a miss); async callers use ``get_status_async``.
    Concurrent callers share one probe.

    ``turn`` is the check the calling turn made moments ago. It only ever takes
    the place of the probe this call would run now, and only while it holds
    (``claude_subscriptions.holds``): a cached answer still in its time is
    returned as always, and a check older than the last answer is not used.
    """
    from app.core import claude_subscriptions

    with _lock:
        now = time.monotonic()
        if not force and _cached is not None:
            ttl = POSITIVE_TTL_SECONDS if _cached.signed_in else NEGATIVE_TTL_SECONDS
            if now - _cached_at < ttl:
                return _cached
        if force:
            _details.clear()
        if (turn is not None and not force and (_cached is None or _cached_at < turn.asked_at)
                and claude_subscriptions.holds(turn, claude_subscriptions.shared_target())):
            result, answered_at = turn.status, turn.asked_at
        else:
            result = probe(resolver)
            answered_at = time.monotonic()
        changed = _store(result, answered_at)
    if changed:
        _account_changed(result)
    return result


def _store(result: ClaudeCliStatus, answered_at: float) -> bool:
    """Keep *result* (``_lock`` held); whether the account differs from the last readable one."""
    global _cached, _cached_at, _last_account
    _cached, _cached_at = result, answered_at
    if result.error:
        logger.info("Claude Code CLI status: %s", result.error)
    # A probe that could not read the sign-in says nothing about the
    # account, so it neither counts as a change nor resets the baseline.
    if result.signed_in is None:
        return False
    account = (bool(result.signed_in), result.plan)
    changed = _last_account is not None and account != _last_account
    _last_account = account
    return changed


def _account_changed(result: ClaudeCliStatus) -> None:
    logger.info(
        "Claude Code CLI sign-in changed (signed in: %s, plan: %s)",
        result.signed_in, result.plan,
    )
    _announce_account_change()


async def get_status_async(force: bool = False) -> ClaudeCliStatus:
    import asyncio

    return await asyncio.to_thread(get_status, force)


_UNPINNED = object()
_peek_pin: contextvars.ContextVar[object] = contextvars.ContextVar("claude_cli_status_pin", default=_UNPINNED)


@contextlib.contextmanager
def pinned_peek():
    """Answer :func:`peek` with one read for the whole block, so a projection
    that checks the sign-in several times (the model registry payload: which
    account's model list, which plan) describes one account even if a saved
    sign-in switch lands midway."""
    if _peek_pin.get() is not _UNPINNED:
        yield
        return
    token = _peek_pin.set(peek())
    try:
        yield
    finally:
        _peek_pin.reset(token)


def peek() -> Optional[ClaudeCliStatus]:
    """The last result without probing (None before the first probe); the
    pinned one inside :func:`pinned_peek`."""
    held = _peek_pin.get()
    return _cached if held is _UNPINNED else held  # type: ignore[return-value]


def is_signed_in_cached() -> bool:
    """Whether the CLI reports a login, from the cache or a fresh probe."""
    return bool(get_status().signed_in)


def invalidate() -> None:
    """A login, logout, switch or CLI update ended: nothing learned before it is used again."""
    global _cached, _cached_at
    from app.core import claude_subscriptions

    # First, so a check already running is rejected by whoever waits for it.
    claude_subscriptions.invalidate_identity()
    with _lock:
        _details.clear()
        _cached, _cached_at = None, 0.0
