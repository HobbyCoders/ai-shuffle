"""Runner capability detection for constraint-based placement (V2 Phase 4).

``detect_capabilities()`` returns a small, JSON-serializable dict describing
what THIS runner can do. It is merged into ``installs.capabilities`` at
register + heartbeat (``app/core/cluster.py``); the placement resolver
(``app/core/placement.py``) filters candidate runners on these keys.

Design contract (OD-8):
  * Every probe is BEST-EFFORT and NON-BLOCKING — pure PATH / env / filesystem
    lookups only, never a subprocess that could hang.
  * Any failure degrades to the safe default (``False`` / ``[]``) and NEVER
    raises: a detection miss must never block placement onto the local runner.
  * No credential or account identity is ever advertised.

Shape::

    {
        "os": "windows" | "linux" | "darwin",
        "has_display": bool,
        "computer_use": bool,
        "has_chrome": bool,
        "docker": bool,
        "desktop": bool,
        "always_on": bool,
        "claude_cli_signed_in": bool,
        "provider_kinds": ["openai", ...],
        "remote_task": int,
        "start_session_permissions": int,  # report-back independent of legacy Away
        "move_wakes": int,
        "move_questions": int,  # durable answerable cards, without live callbacks
        "handoff_poll": int,  # short HTTP requests for long Git/history transfers
        "handoff_target_resume": int,  # receiver arms the agent continuation at commit
        "handoff_receipt": int,  # source syncs the commit token with ownership
        "handoff_plain_folder": int,  # moves history only for a project folder without Git
        "terminal": int,
        "generation": int,  # unified generation protocol
        "fal_estimates": int,  # fal runs priced by fal's estimate of the request
    }

``computer_use`` is whether computer use is switched on for this worker and
nothing is known to block it (Docker, a Wayland or headless Linux session,
missing packages). It never opens the display; the settings page's status
runs the full check.

``claude_cli_signed_in`` is whether this runner's own Claude Code CLI reports
a login, from the last ``claude auth status`` probe (no subprocess here). Each
worker signs in to its CLI separately, so placement can require it with a
``{"claude_cli_signed_in": True}`` constraint.

``provider_kinds`` lists the provider TYPES of this worker's enabled model
providers that hold a credential (presence only, never an identity, account
name or token). ``remote_task`` is the version of remote subagent dispatch this
release can run (0 or absent: none), so a parent refuses an older worker by
name before any round trip. ``move_wakes`` is the version of moving a chat's
pending wake-ups with it (0 or absent: they are not kept); version 1 also drops
a repeated forwarded-turn ``command_id`` and accepts the hand-off ``note`` op;
version 2 also takes the resume turn of an agent hand-off (#2012); version 3
keeps moved wakes durably dormant until held-message delivery finishes (#1963).
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# v2 adds founder-side reconciliation of provider-reported generation overruns.
GENERATION_VERSION = 2
# Prices fal runs with fal's own estimate of the request, and waits for a long
# run. A worker without it knows only the base rate, up to 14 times too low.
# v2 says which account gave the price, and runs it for no other.
FAL_ESTIMATES_VERSION = 2


def _detect_os() -> str:
    """Coarse OS family: windows / darwin / linux (everything else -> linux)."""
    plat = sys.platform
    if plat.startswith("win"):
        return "windows"
    if plat == "darwin":
        return "darwin"
    return "linux"


def _detect_has_display() -> bool:
    """Whether this runner has a graphical display (needed for local Chrome/GUI).

    Desktop OSes (Windows/macOS) present a display for a normal interactive run;
    on Linux a display exists iff an X11/Wayland env var is set. Best-effort —
    a headless Windows service would over-report, which is acceptable for a
    non-blocking capability hint.
    """
    try:
        if sys.platform.startswith("win") or sys.platform == "darwin":
            return True
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    except Exception:  # noqa: BLE001 — detection must never raise
        return False


def _detect_computer_use() -> bool:
    """Whether computer use is turned on here and nothing is known to block it."""
    try:
        from app.mcp.computer_use.scaling import computer_use_quick_check

        if not computer_use_quick_check().available:
            return False
        from app.api.computer_use import get_computer_use_enabled

        return bool(get_computer_use_enabled())
    except Exception:  # noqa: BLE001 — detection must never raise
        return False


# Names probed on PATH (covers Linux/macOS/Windows variants).
_CHROME_NAMES = (
    "chrome",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome.exe",
)
# Well-known fixed install locations checked when PATH lookup misses.
_CHROME_WIN_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
_CHROME_MAC_PATHS = (
    "/Applications/Google Chrome.app",
    "/Applications/Chromium.app",
)


def _detect_has_chrome() -> bool:
    """Whether a Chrome/Chromium binary is present (built-in browser tooling)."""
    try:
        for name in _CHROME_NAMES:
            if shutil.which(name):
                return True
        if sys.platform.startswith("win"):
            return any(os.path.exists(p) for p in _CHROME_WIN_PATHS)
        if sys.platform == "darwin":
            return any(os.path.exists(p) for p in _CHROME_MAC_PATHS)
        return False
    except Exception:  # noqa: BLE001 — detection must never raise
        return False


def _detect_docker() -> bool:
    """Whether docker is available on this runner.

    True when running inside a container (``/.dockerenv`` present) OR a
    ``docker`` CLI is on PATH. Pure filesystem/PATH lookups — no subprocess.
    """
    try:
        if os.path.exists("/.dockerenv"):
            return True
        return shutil.which("docker") is not None
    except Exception:  # noqa: BLE001 — detection must never raise
        return False


def _detect_claude_cli_signed_in() -> bool:
    """Whether the last CLI probe reported a login (cached; never spawns)."""
    try:
        from app.core import claude_cli_status

        status = claude_cli_status.peek()
        return bool(status and status.signed_in)
    except Exception:  # noqa: BLE001 — detection must never raise
        return False


# The remote subagent wire this release understands. Version 2 adds the
# optional ``context_window`` start field, version 3 the optional ``fast``
# field, version 4 explicit-effort provenance. A parent sends each only to
# a target at that version or later (an older target refuses unknown fields).
# Version 5 names the worker's branch ``chore/task-<id>`` (pushable to an origin
# that accepts only fix/, feat/ and chore/ branches); an older target gets
# ``task/<id>``.
# Version 6 accepts checkout.base_policy="fresh-default-v1": the receiver
# fetches its own origin/default before choosing between that tip and caller HEAD.
# Version 7 adds target-only projects and explicit sender chat-ceiling opt-in;
# released v6 workers do not understand these fields and must refuse, not fall back.
# Version 8 accepts the optional ``speed`` start field (the caller's Ultrafast
# tier refining ``fast``); an older target gets ``fast`` alone (Fast at most).
REMOTE_TASK_VERSION = 8
# Remote StartSession separates report delivery from legacy assistant Away handling.
START_SESSION_PERMISSIONS_VERSION = 1

# A moved chat's pending wake-ups move with it (#1819): version 1 receivers
# re-create the ``wakes`` a move sends. Older ones ignore them, so the owner
# tells the chat which wakes will not run there. Version 1 also means the
# receiver drops a forwarded turn whose ``command_id`` it already took and
# accepts the hand-off ``note`` control op, so a held message may be resent.
# Version 2 (#2012): the receiver takes the turn that resumes a chat the agent
# handed off (HandOffSession) and drops it while the chat is stopped there.
# Version 3 (#1963): durable wake staging until held-message supersession is known.
MOVE_WAKES_VERSION = 3


def _detect_provider_kinds() -> List[str]:
    """Sorted provider types with an enabled, credentialed row (no decryption)."""
    try:
        from app.db.base import get_db

        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT provider_type FROM model_providers
                WHERE enabled = TRUE
                  AND ((auth_token IS NOT NULL AND auth_token <> '')
                    OR (codex_access_token IS NOT NULL AND codex_access_token <> ''))
                """
            )
            return sorted({str(row["provider_type"]) for row in cursor.fetchall()
                           if row.get("provider_type")})
    except Exception:  # noqa: BLE001 — detection must never raise
        return []


def _detect_terminal() -> int:
    """In-app terminal support (#1945): 1 = this worker runs PTY shells,
    0 = none (Windows has no PTY without ConPTY)."""
    try:
        from app.core.terminals import capability_version

        return capability_version()
    except Exception:  # noqa: BLE001 — detection must never raise
        return 0


def _detect_watch_availability() -> dict[str, bool]:
    """A failed probe must not silently opt a sleeping worker into placement."""
    desktop = False
    try:
        from app.core.worker_availability import is_desktop, snapshot

        desktop = is_desktop()
        state = snapshot()
        return {"desktop": desktop, "always_on": state["always_on"]}
    except Exception:  # noqa: BLE001 — capability detection must never raise
        return {"desktop": desktop, "always_on": False}


def detect_capabilities() -> Dict[str, Any]:
    """Best-effort snapshot of this runner's placement capabilities.

    Never raises: each probe is independently guarded and falls back to a safe
    default so registration/heartbeat can always proceed.
    """
    return {
        **_detect_watch_availability(),
        "os": _detect_os(),
        "has_display": _detect_has_display(),
        "computer_use": _detect_computer_use(),
        "has_chrome": _detect_has_chrome(),
        "docker": _detect_docker(),
        "claude_cli_signed_in": _detect_claude_cli_signed_in(),
        "provider_kinds": _detect_provider_kinds(),
        "remote_task": REMOTE_TASK_VERSION,
        "scoped_task_stop": 1,  # generation + owner-input boundary enforced at receiver
        "start_session_permissions": START_SESSION_PERMISSIONS_VERSION,
        "move_wakes": MOVE_WAKES_VERSION,
        "handoff_target_resume": 1,
        "handoff_receipt": 1,
        "move_questions": 1,
        "handoff_poll": 1,
        "handoff_plain_folder": 1,
        "session_plan": 1,  # transactional plan/receipts included in ownership handoff
        "terminal": _detect_terminal(),
        "generation": GENERATION_VERSION,
        "fal_estimates": FAL_ESTIMATES_VERSION,
        "generation_jobs": 1,  # answers "collect" for a job it submitted
    }
