"""
Authentication service for AI Hub
"""

import asyncio
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import bcrypt
from fluid.tools.child_env import scrub_child_env

from app.db import database

logger = logging.getLogger(__name__)

def find_gh_executable() -> Optional[str]:
    """Use the shared resolver: desktop prepends bundled gh to the worker PATH."""
    from app.core.platform import get_gh_executable
    return get_gh_executable()


class AuthService:
    """Handles both web UI authentication, Claude CLI, and GitHub CLI authentication"""

    def __init__(self):
        """Initialize auth service"""
        # Use HOME environment variable for config directories
        # On Windows, fall back to USERPROFILE if HOME is not set
        home = os.environ.get('HOME') or os.environ.get('USERPROFILE')
        if home:
            home = Path(home)
        else:
            # Last resort fallback
            home = Path.home() if sys.platform == 'win32' else Path('/home/appuser')

        # Match gh's config resolution, including custom/container locations.
        if os.environ.get('GH_CONFIG_DIR'):
            self.gh_config_dir = Path(os.environ['GH_CONFIG_DIR'])
        elif os.environ.get('XDG_CONFIG_HOME'):
            self.gh_config_dir = Path(os.environ['XDG_CONFIG_HOME']) / 'gh'
        elif sys.platform == 'win32':
            self.gh_config_dir = Path(os.environ.get('APPDATA', home / 'AppData' / 'Roaming')) / 'GitHub CLI'
        else:
            self.gh_config_dir = home / '.config' / 'gh'

        # Background process for GitHub web login device flow
        self._gh_web_login_process: Optional[subprocess.Popen] = None
        self._gh_web_login_error: Optional[str] = None


    # =========================================================================
    # Web UI Authentication
    # =========================================================================

    def is_setup_required(self) -> bool:
        from app.core.owner_auth import setup_required
        return setup_required()

    def logout(self, token: str):
        if token:
            database.delete_auth_session(token)

    def get_admin_username(self) -> Optional[str]:
        from app.core.owner_auth import preference_identity
        return preference_identity()

    def verify_password(self, password: str, password_hash: str) -> bool:
        """Verify a password against a hash"""
        try:
            return bcrypt.checkpw(
                password.encode('utf-8'),
                password_hash.encode('utf-8')
            )
        except Exception:
            return False

    # =========================================================================
    # Claude CLI Authentication
    # =========================================================================

    def is_claude_authenticated(self) -> bool:
        """Whether the stock CLI reports a login (``claude auth status``).

        Never reads the CLI's credential files; the answer is the CLI's own,
        briefly cached by ``claude_cli_status``.
        """
        from app.core import claude_cli_status
        return claude_cli_status.is_signed_in_cached()

    def get_login_instructions(self) -> Dict[str, Any]:
        """Get instructions for Claude CLI login"""
        if self.is_claude_authenticated():
            return {
                "status": "authenticated",
                "message": "Already authenticated with Claude Code"
            }

        return {
            "status": "not_authenticated",
            "message": "Claude Code login required",
            "instructions": [
                "1. Sign in from Settings > Providers > Claude, or open a terminal where AI Shuffle runs",
                "2. Run: claude auth login (Docker: docker exec -it -u appuser <container> claude auth login)",
                "3. Open the link it prints and sign in on Anthropic's page",
                "4. Return here and check again",
                "AI Shuffle never stores or refreshes your Claude credentials."
            ],
            "command": "claude auth login"
        }

    def claude_logout(self) -> Dict[str, Any]:
        """Sign the CLI out with its own command, `claude auth logout`.

        AI Shuffle never deletes or edits the CLI's credential files; if the
        CLI cannot sign out, the error is reported and nothing else happens.
        """
        from app.core import claude_cli_status
        try:
            status = claude_cli_status.get_status()
            claude_cmd = status.binary_path
            if not claude_cmd:
                return {"success": False, "message": "Logout failed",
                        "error": status.error or "Claude CLI not found"}
            from app.core import claude_subscriptions
            env = {k: v for k, v in scrub_child_env().items()
                   if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")}
            # Signs out the active saved sign-in's folder (the default one
            # when none is active), the same folder every spawn uses.
            claude_subscriptions.apply_cli_home(env)
            result = subprocess.run(
                [claude_cmd, 'auth', 'logout'],
                capture_output=True,
                text=True,
                timeout=30,
                stdin=subprocess.DEVNULL,
                env=env,
            )
        except Exception as e:
            logger.error(f"Claude logout CLI error: {e}")
            return {"success": False, "message": "Logout failed", "error": str(e)}
        finally:
            claude_cli_status.invalidate()

        if result.returncode != 0:
            return {
                "success": False,
                "message": "Logout failed",
                "error": (result.stderr or result.stdout or "claude auth logout failed").strip(),
            }
        # Signing out is the first half of the one-time re-login the upgrade
        # notice asks for; the panel then offers Sign in.
        try:
            from app.core import claude_relogin_notice
            if claude_relogin_notice.pending():
                claude_relogin_notice.dismiss()
        except Exception:  # noqa: BLE001
            logger.debug("Could not clear the Claude re-login notice", exc_info=True)
        return {
            "success": True,
            "message": "Logged out from Claude Code"
        }

    # =========================================================================
    # GitHub CLI Authentication
    # =========================================================================

    def is_github_authenticated(self) -> bool:
        """Check if GitHub CLI is authenticated"""
        # Primary check: run gh auth status (works for file and keyring auth)
        try:
            gh_cmd = find_gh_executable()
            if not gh_cmd:
                logger.debug("GitHub CLI not found")
                return False

            result = subprocess.run(
                [gh_cmd, 'auth', 'status', '--hostname', 'github.com'],
                capture_output=True,
                text=True,
                timeout=10,
                env=self._github_env()
            )
            if result.returncode == 0:
                return True

            # Log the error for debugging
            logger.debug(f"gh auth status returned non-zero: {result.stderr}")
        except subprocess.TimeoutExpired:
            logger.warning("GitHub auth status check timed out")
        except Exception as e:
            logger.warning(f"GitHub auth status check failed: {e}")

        return False

    def get_github_auth_info(self) -> Dict[str, Any]:
        """Get GitHub CLI authentication info and reconcile the device flow."""
        proc = self._gh_web_login_process
        if proc is not None and proc.poll() is not None:
            self._gh_web_login_process = None
            if proc.returncode == 0:
                try:
                    self._setup_github_git(find_gh_executable())
                except Exception:
                    self._gh_web_login_error = 'GitHub signed in, but Git credentials could not be configured. Retry connecting.'
            else:
                self._gh_web_login_error = 'GitHub web sign-in expired or was cancelled. Please try again.'
        authenticated = self.is_github_authenticated()
        user = self.github_login() if authenticated else None

        return {
            "authenticated": authenticated,
            "user": user,
            "config_dir": str(self.gh_config_dir),
            "web_login_pending": self._gh_web_login_process is not None,
            "web_login_error": self._gh_web_login_error,
        }

    def github_login(self) -> Optional[str]:
        """The signed-in GitHub login (``gh api user``), or None. Blocking."""
        try:
            gh_cmd = find_gh_executable()
            if gh_cmd:
                result = subprocess.run(
                    [gh_cmd, 'api', '--hostname', 'github.com', 'user', '-q', '.login'],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    env=self._github_env()
                )
                if result.returncode == 0:
                    return result.stdout.strip() or None
        except Exception as e:
            logger.warning(f"Could not get GitHub user: {e}")
        return None

    def _github_env(self) -> Dict[str, str]:
        return {**scrub_child_env(), 'GH_CONFIG_DIR': str(self.gh_config_dir),
                'HOME': os.environ.get('HOME', str(Path.home()))}

    def _setup_github_git(self, gh_cmd: str) -> None:
        # Host-scoped helper; do not replace credential helpers for other hosts.
        result = subprocess.run(
            [gh_cmd, 'auth', 'setup-git', '--hostname', 'github.com'],
            capture_output=True, text=True, timeout=10, env=self._github_env(),
        )
        if result.returncode:
            raise RuntimeError('GitHub signed in, but Git credentials could not be configured. Retry connecting.')

    def _save_limited_github_token(self, token: str, user: str) -> None:
        """Save an API-validated, limited-scope PAT in gh's native file store.

        `gh auth login --with-token` insists on classic repo/read:org scopes,
        even for valid public-only PATs. Use its hosts format for that case,
        preserving other accounts/hosts and atomically writing owner-only data.
        """
        import tempfile

        import yaml

        hosts_file = self.gh_config_dir / 'hosts.yml'
        hosts = yaml.safe_load(hosts_file.read_text()) if hosts_file.exists() else {}
        if hosts is None:
            hosts = {}
        if not isinstance(hosts, dict):
            raise ValueError('GitHub CLI hosts configuration is invalid')
        host = hosts.setdefault('github.com', {})
        host.update(user=user, oauth_token=token, git_protocol='https')
        host.setdefault('users', {}).setdefault(user, {})['oauth_token'] = token
        fd, name = tempfile.mkstemp(prefix='.hosts-', dir=self.gh_config_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                yaml.safe_dump(hosts, stream, sort_keys=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, hosts_file)
        finally:
            Path(name).unlink(missing_ok=True)

    def github_login_with_token(self, token: str) -> Dict[str, Any]:
        """Validate the PAT itself before saving it; permissions are per operation."""
        if not isinstance(token, str) or not token.strip():
            return {'success': False, 'error': 'A personal access token is required.'}
        token = token.strip()
        if any(c.isspace() for c in token):
            return {'success': False, 'error': 'The token must not contain whitespace.'}
        try:
            gh_cmd = find_gh_executable()
            if not gh_cmd:
                return {'success': False, 'error': 'GitHub CLI (gh) is not installed. Install it from https://cli.github.com/'}
            if os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN'):
                return {'success': False, 'error': 'GitHub is managed by GH_TOKEN/GITHUB_TOKEN in the server environment. Remove that setting before signing in here.'}
            self.cancel_github_web_login()
            env = self._github_env()
            # No token on the command line or in logs. This endpoint supports
            # classic and fine-grained PATs without requiring unrelated scopes.
            check = subprocess.run(
                [gh_cmd, 'api', '--hostname', 'github.com', 'user', '--jq', '.login'],
                capture_output=True, text=True, timeout=30,
                env={**env, 'GH_TOKEN': token},
            )
            if check.returncode or not check.stdout.strip():
                return {'success': False, 'error': 'GitHub could not validate this token. Check that it is correct, unexpired, and that github.com is reachable.'}
            user = check.stdout.strip()
            self.gh_config_dir.mkdir(parents=True, exist_ok=True)
            result = subprocess.run(
                [gh_cmd, 'auth', 'login', '--hostname', 'github.com',
                 '--git-protocol', 'https', '--with-token'],
                input=token, capture_output=True, text=True, timeout=30, env=env,
            )
            if result.returncode:
                error = (result.stderr or 'GitHub login failed').strip().replace(token, '[redacted]')
                if 'missing required scope' not in error:
                    return {'success': False, 'error': error}
                self._save_limited_github_token(token, user)
            # Read the persisted credential, not the validation override: a write
            # alone is not proof that future CLI and Git commands can use it.
            saved = subprocess.run(
                [gh_cmd, 'api', '--hostname', 'github.com', 'user', '--jq', '.login'],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if saved.returncode or saved.stdout.strip() != user:
                return {'success': False, 'error': 'GitHub credentials were not saved correctly. Please retry.'}
            self._setup_github_git(gh_cmd)
            return {'success': True, 'message': 'Successfully logged in to GitHub', 'user': user}
        except subprocess.TimeoutExpired:
            return {'success': False, 'error': 'GitHub login timed out. Check your connection and retry.'}
        except Exception as exc:
            logger.warning('GitHub login failed (%s)', type(exc).__name__)
            return {'success': False, 'error': 'GitHub sign-in could not be saved or Git credentials could not be configured. Check GitHub CLI configuration and retry.'}

    def github_logout(self) -> Dict[str, Any]:
        """Logout from GitHub CLI"""
        self.cancel_github_web_login()
        try:
            gh_cmd = find_gh_executable()
            if not gh_cmd:
                # Just remove the config file if gh not found
                hosts_file = self.gh_config_dir / 'hosts.yml'
                if hosts_file.exists():
                    hosts_file.unlink()
                return {
                    "success": True,
                    "message": "Logged out from GitHub (config removed)"
                }

            result = subprocess.run(
                [gh_cmd, 'auth', 'logout', '--hostname', 'github.com'],
                input='Y\n',  # Confirm logout
                capture_output=True,
                text=True,
                timeout=30,
                env=self._github_env()
            )

            if result.returncode == 0:
                logger.info("GitHub CLI logout successful")
                return {
                    "success": True,
                    "message": "Logged out from GitHub"
                }
            else:
                # Even if gh returns error, try to remove config
                hosts_file = self.gh_config_dir / 'hosts.yml'
                if hosts_file.exists():
                    hosts_file.unlink()
                return {
                    "success": True,
                    "message": "Logged out from GitHub"
                }

        except Exception as e:
            logger.error(f"GitHub logout error: {e}")
            return {
                "success": False,
                "message": "Logout failed",
                "error": str(e)
            }

    # =========================================================================
    # GitHub Device Flow (gh auth login --web)
    # =========================================================================

    def cancel_github_web_login(self) -> Dict[str, Any]:
        proc = self._gh_web_login_process
        self._gh_web_login_process = None
        self._gh_web_login_error = None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        return {'success': True}

    async def github_login_web(self) -> Dict[str, Any]:
        """
        Start GitHub CLI device flow authentication (gh auth login --web).
        Runs gh in a background subprocess, parses the one-time code from output,
        and returns it to the caller. The frontend polls GET /auth/github/status
        for completion.
        """
        import re
        import threading

        await asyncio.to_thread(self.cancel_github_web_login)

        try:
            gh_cmd = find_gh_executable()
            if not gh_cmd:
                return {
                    "success": False,
                    "error": "GitHub CLI (gh) is not installed. Install it from https://cli.github.com/",
                    "install_url": "https://cli.github.com/"
                }

            self.gh_config_dir.mkdir(parents=True, exist_ok=True)

            if os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN'):
                return {'success': False, 'error': 'GitHub is managed by GH_TOKEN/GITHUB_TOKEN in the server environment. Remove that setting before signing in here.'}
            env = self._github_env()
            # Prevent gh from trying to open a browser automatically
            env['BROWSER'] = ''
            env['GH_BROWSER'] = ' '

            cmd = [gh_cmd, 'auth', 'login', '--hostname', 'github.com',
                   '--git-protocol', 'https', '--web']

            # On Windows, .cmd files need shell=True
            use_shell = sys.platform == 'win32' and gh_cmd.endswith('.cmd')
            if use_shell:
                cmd_str = ' '.join(f'"{c}"' if ' ' in c else c for c in cmd)
            else:
                cmd_str = cmd

            proc = subprocess.Popen(
                cmd_str,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
                shell=use_shell,
            )
            self._gh_web_login_process = proc

            # Drain one merged stream for the entire process lifetime. Wake as
            # soon as the code arrives, without blocking the asyncio event loop.
            codes: list[str] = []
            ready = threading.Event()

            def read_output():
                try:
                    if proc.stdout is not None:
                        for line in proc.stdout:
                            match = re.search(r'\b([A-Z0-9]{4}-[A-Z0-9]{4})\b', line)
                            if match and not codes:
                                codes.append(match.group(1))
                                ready.set()
                finally:
                    ready.set()

            threading.Thread(target=read_output, daemon=True).start()
            await asyncio.to_thread(ready.wait, 15)
            if not codes:
                await asyncio.to_thread(self.cancel_github_web_login)
                return {'success': False, 'error': 'Could not start GitHub web sign-in. Check your connection or use a personal access token.'}
            user_code = codes[0]

            # Send Enter to stdin to proceed (gh waits for Enter before opening browser)
            try:
                if proc.stdin:
                    proc.stdin.write('\n')
                    proc.stdin.flush()
            except Exception:
                pass

            return {
                "success": True,
                "user_code": user_code,
                "verification_url": "https://github.com/login/device"
            }

        except Exception as e:
            logger.error(f"GitHub web login error: {e}")
            if self._gh_web_login_process is not None:
                try:
                    self._gh_web_login_process.kill()
                except Exception:
                    pass
                self._gh_web_login_process = None
            return {
                "success": False,
                "error": str(e)
            }

    # =========================================================================
    # Onboarding
    # =========================================================================

    def is_onboarding_complete(self) -> bool:
        """Check if the full onboarding flow has been completed for this instance.

        When multiple instances share a database, each local-mode instance needs
        its own workspace path configured (because each machine has a different
        home dir). Docker/non-local instances use a fixed default path, so no
        per-instance workspace is required.

        v2-projects semantics: the ONLY per-install requirement here is choosing
        this machine's workspace root — the directory under which project
        *checkouts* materialize (``checkouts.path``). Projects themselves are
        origin-keyed and install-independent (``projects_v2``), so they need NO
        per-install registration: a session/automation referencing an origin
        materializes its checkout lazily under this root. There is deliberately
        no project-level gate here (v2 projects are the unconditional model since
        PR-B) — the workspace-root pick is the whole gate.
        """
        val = database.get_system_setting("onboarding_complete")
        if val == "true":
            from app.core.config import settings
            from app.core.platform import is_local_mode as _is_local_mode

            # Docker/non-local instances use the fixed default workspace path
            # (e.g. /workspace), so they do not need a per-instance override.
            # Returning True here avoids an infinite setup redirect loop when
            # a second non-local instance connects to a shared database.
            if not _is_local_mode():
                return True

            # Local mode: each instance needs its own workspace path because
            # home directories differ per machine.
            instance_key = f"workspace_path:{settings.effective_instance_id}"
            instance_row = database.get_system_setting_snapshot(instance_key)
            if not (instance_row and instance_row.value):
                # No instance-scoped workspace path. Check if there's a legacy
                # global one that matches this machine (backward compat).
                global_path = database.get_system_setting("workspace_path")
                if global_path:
                    if os.path.exists(global_path):
                        # Legacy path exists on this machine — migrate it to
                        # instance-scoped, only over the row as read: a folder
                        # the owner saves meanwhile wins, and either way this
                        # instance now has a workspace path.
                        database.set_system_setting_if_unchanged(instance_key, global_path, instance_row)
                        return True
                # No workspace for this instance — force setup
                return False
            return True
        # If admin exists but the onboarding flow was never started via the
        # setup page, this is a user who created their admin before the setup
        # flow was introduced. Auto-mark onboarding as complete so they aren't
        # stuck on a setup screen that won't let them re-create an admin.
        if not self.is_setup_required():
            onboarding_started = database.get_system_setting("onboarding_started")
            if onboarding_started is None:
                logger.info("Admin exists but onboarding was never started — auto-completing onboarding for upgraded user")
                self.set_onboarding_complete()
                return True
        return False

    def set_onboarding_complete(self) -> None:
        """Mark the onboarding flow as complete"""
        database.set_system_setting("onboarding_complete", "true")
        logger.info("Onboarding marked as complete")


# Global auth service instance
auth_service = AuthService()


# ─── Cached gh-connectivity signal ───────────────────────────────────────────
#
# ``is_github_authenticated()`` shells out to ``gh auth status`` with a 10s
# timeout. That is fine for the settings screen, which asks once, but the prompt
# builder asks on EVERY turn — an uncached subprocess there would put a process
# spawn (and, when gh is wedged, ten seconds) in front of each one. gh being
# signed in is a machine-level fact that changes rarely, so a short TTL is all
# the freshness the prompt needs: a fresh login shows up in the next section
# within five minutes, and a logout stops advertising just as quickly.
_GITHUB_AUTH_TTL_SECONDS = 300.0
# A *negative* answer is held far more briefly: it can also be the residue of a
# transient failure (gh timing out under load), and a sign-in performed outside
# the app should not stay invisible for five minutes.
_GITHUB_AUTH_NEGATIVE_TTL_SECONDS = 30.0
_github_auth_cache: Optional[tuple] = None  # (value, monotonic timestamp)
# Kill switch: ``0`` (or false/off/no) makes the prompt builder wait for
# ``gh auth status`` on a stale cache again and drops the turn-start prefetch.
GITHUB_AUTH_BACKGROUND_ENV = "AI_SHUFFLE_PERF_GH_AUTH_BACKGROUND"
# Guards the cache, the in-flight refresh and the generation. A first-hand
# answer (login, logout, status) bumps the generation, so a refresh that
# started before it can never overwrite it.
_github_auth_lock = threading.Lock()
_github_auth_generation = 0
_github_auth_refresh: Optional[threading.Event] = None


def _github_auth_background() -> bool:
    return os.environ.get(GITHUB_AUTH_BACKGROUND_ENV, "").strip().lower() not in ("0", "false", "off", "no")


def _github_auth_fresh(cached: Optional[tuple], now: float) -> bool:
    if cached is None:
        return False
    ttl = _GITHUB_AUTH_TTL_SECONDS if cached[0] else _GITHUB_AUTH_NEGATIVE_TTL_SECONDS
    return (now - cached[1]) < ttl


def _publish_github_auth(value: bool, generation: int) -> bool:
    """Store a probe's answer unless a newer one landed since the probe began
    (``generation`` is the one read before it ran). Publishing advances the
    generation, so a probe that started earlier and finishes later is dropped."""
    global _github_auth_cache, _github_auth_generation
    with _github_auth_lock:
        if _github_auth_generation != generation:
            return False
        _github_auth_generation += 1
        _github_auth_cache = (bool(value), time.monotonic())
        return True


def _start_github_auth_refresh(probe: Optional[Callable[[], bool]]) -> threading.Event:
    """Run one ``gh auth status`` in a daemon thread; joins a refresh in flight."""
    global _github_auth_refresh

    with _github_auth_lock:
        if _github_auth_refresh is not None:
            return _github_auth_refresh
        done = _github_auth_refresh = threading.Event()
        generation = _github_auth_generation

    def land() -> None:
        # Always end the flight: a waiter then reads the cache, or probes itself.
        global _github_auth_refresh
        with _github_auth_lock:
            if _github_auth_refresh is done:
                _github_auth_refresh = None
        done.set()

    def run() -> None:
        try:
            try:
                value = bool((probe or auth_service.is_github_authenticated)())
            except Exception:  # noqa: BLE001 — the probe already maps failure to False
                logger.debug("gh auth refresh failed", exc_info=True)
                value = False
            _publish_github_auth(value, generation)
        finally:
            land()

    try:
        threading.Thread(target=run, name="gh-auth-refresh", daemon=True).start()
    except Exception:  # noqa: BLE001 — e.g. no threads left; callers probe themselves
        logger.warning("could not start the gh auth refresh", exc_info=True)
        land()
    return done


def prefetch_github_auth(probe: Optional[Callable[[], bool]] = None) -> None:
    """Start refreshing a stale or empty gh answer now (turn entry), so the
    options build reads it without a subprocess. Never blocks."""
    if _github_auth_background() and not _github_auth_fresh(_github_auth_cache, time.monotonic()):
        _start_github_auth_refresh(probe)


def wait_for_github_auth_refresh(timeout: float) -> bool:
    """Wait for a refresh in flight (tests). True when none is left running."""
    pending = _github_auth_refresh
    return pending is None or pending.wait(timeout)


def is_github_authenticated_cached(
    probe: Optional[Callable[[], bool]] = None, *, stale_ok: bool = False,
) -> bool:
    """``AuthService.is_github_authenticated()`` behind a TTL cache.

    Callers on a hot path (the per-turn prompt builder, ``GET /auth/status``)
    want the signal, not a subprocess. Errors are already swallowed by the
    underlying check, which returns False, so a cached False is a real answer
    rather than a masked failure — but it is held for only
    ``_GITHUB_AUTH_NEGATIVE_TTL_SECONDS`` so a transient gh failure cannot hide
    a working GitHub setup for the full TTL.

    *probe* overrides the callable used on a miss. It exists so an API layer
    that resolves ``auth_service`` through its own module namespace (and whose
    tests patch it there) shares this one cache instead of keeping a second.

    This is a **blocking** call on a miss (``gh auth status``, 10s timeout) —
    async callers must run it in a thread.

    ``stale_ok`` (the per-turn prompt builder) answers an expired *True* with
    that value and refreshes it in the background: signed in is the slow
    probe (``gh auth status`` validates the token, about 0.3 s), and the turn
    after the refresh sees the new answer. An expired False, like an empty
    cache, waits for one refresh as before, joining any prefetch already
    running: that probe is cheap (tens of ms signed out, no process at all
    without gh), and a new chat must not freeze a stale "not connected" into
    its prompt after a sign-in outside the app. A waiter whose refresh ends
    without an accepted answer (refused by a reset, or never started) probes
    once itself; one that times out reads signed out. A first-hand answer from the
    login, logout or status endpoints still lands at once. Not for decisions
    that need the current state: only the prompt's "# GitHub" section reads it.
    """
    cached = _github_auth_cache
    if _github_auth_fresh(cached, time.monotonic()):
        return cached[0]
    if stale_ok and _github_auth_background():
        pending = _start_github_auth_refresh(probe)
        if cached is not None and cached[0]:
            return True
        if not pending.wait(12.0):
            # gh's own timeout is 10 s: a hung probe reads as signed out, as it
            # always did. Probing again here would double that worst case.
            return False
        cached = _github_auth_cache
        if _github_auth_fresh(cached, time.monotonic()):
            return cached[0]
        # The refresh ended without an accepted answer (a reset refused its
        # publication, or it never started): probe once here, as every caller
        # did before the background refresh, and trust what it observed.
    with _github_auth_lock:
        generation = _github_auth_generation
    value = bool((probe or auth_service.is_github_authenticated)())
    _publish_github_auth(value, generation)
    return value


def reset_github_auth_cache() -> None:
    """Drop the cached gh signal (tests; a login/logout that wants it now)."""
    global _github_auth_cache, _github_auth_generation
    with _github_auth_lock:
        _github_auth_generation += 1
        _github_auth_cache = None


def set_github_auth_cached(value: bool) -> None:
    """Seed the cache with a freshly observed answer.

    Used by the login/logout/status endpoints, which have just learned the
    truth first-hand: seeding both propagates the change immediately AND avoids
    the redundant ``gh auth status`` spawn the next reader would otherwise pay.
    """
    global _github_auth_cache, _github_auth_generation
    with _github_auth_lock:
        _github_auth_generation += 1
        _github_auth_cache = (bool(value), time.monotonic())
