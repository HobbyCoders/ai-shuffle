"""Worker Git settings, independent of forge sign-ins and repository overrides."""

import json
import re
import subprocess
from urllib.parse import urlsplit

from fluid.tools.child_env import scrub_child_env

from app.core.git_config_include import GitConfigInclude
from app.core.gitlab_service import gitlab_service


class GitSettingsError(Exception):
    """A safe message for Settings. Never return git output or the submitted body."""


def _field(data: dict, key: str, limit: int = 255) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise GitSettingsError(f"Enter a valid {key} (up to {limit} characters on one line).")
    # Leading and trailing spaces may be part of a password.
    return value if key == "token" else value.strip()


def _server(value: str) -> str:
    # A credential applies to an exact HTTPS origin. No wildcard, userinfo,
    # path, protocol downgrade or URL rewrite from a pasted clone URL.
    match = re.fullmatch(r"(?:https://)?([a-z0-9_-]+(?:\.[a-z0-9_-]+)*)(?::([0-9]{1,5}))?/?", value.lower())
    if not match or not 1 <= int(match[2] or 443) <= 65535:
        raise GitSettingsError("Enter an HTTPS server, such as https://git.example.com, without a repository path.")
    host = match[1]
    if host == 'github.com':
        raise GitSettingsError("Use the GitHub integration for github.com.")
    if host == 'gitlab.com' or host == urlsplit(gitlab_service.host() or '').hostname:
        raise GitSettingsError("Use the GitLab integration for this server.")
    port = int(match[2] or 443)
    return f"https://{host}" + (f":{port}" if port != 443 else "")


class GitIntegration(GitConfigInclude):
    def __init__(self):
        super().__init__("git-server")
        self.identity = GitConfigInclude("git-identity")

    def saved_server(self) -> dict:
        try:
            return json.loads(self.account_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def restore_includes(self) -> None:
        """A replaced container keeps the data folder but not ~/.gitconfig."""
        with self._lock:
            for config in (self.identity, self):
                if config.git_config_file.is_file():
                    config._register_include()

    def _defaults(self) -> tuple[str, str]:
        def get(key):
            result = self._git_config("--includes", "--get", key)
            if result.returncode not in (0, 1):
                raise GitSettingsError("Could not read the worker's global Git configuration.")
            return result.stdout.rstrip("\n")

        return get("user.name"), get("user.email")

    def _set_identity(self, data: dict):
        name, email = _field(data, "name"), _field(data, "email")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+", email) or re.search(r"[<>]", name + email):
            raise GitSettingsError("Enter a commit name and email without angle brackets.")
        # A separate include preserves both the original defaults and the
        # server credential when the user removes their identity override.
        config = self.identity
        path = config.git_config_file
        previous = config._read_or_none(path)
        registered = config._include_registered()
        try:
            def quote(s):
                return json.dumps(s, ensure_ascii=False)

            config._write_private(path, f"[user]\n\tname = {quote(name)}\n\temail = {quote(email)}\n")
            config._register_include()
            if self._defaults() != (name, email):
                raise GitSettingsError("A later global Git setting overrides this identity. Check your Git configuration.")
        except Exception:
            config._restore({path: previous})
            if not registered:
                config._unregister_include_quietly()
            raise

    def settings(self, action: str = "status", data: dict | None = None) -> dict:
        with self._lock:
            try:
                version = subprocess.run(["git", "--version"], capture_output=True, text=True,
                                         check=True, timeout=5, env=scrub_child_env()).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                version = None
            # Allow forgetting credentials even when Git has been uninstalled.
            if action == "disconnect":
                if not self._clear_credentials():
                    raise GitSettingsError("Could not remove the saved Git credentials.")
            elif action == "reset":
                self.identity.git_config_file.unlink(missing_ok=True)
                self.identity._unregister_include_quietly()
            elif action != "status" and not version:
                raise GitSettingsError("Install Git on this worker first.")
            elif action == "identity":
                self._set_identity(data or {})
            elif action == "connect":
                host = _server(_field(data or {}, "server"))
                user = _field(data or {}, "username")
                token = _field(data or {}, "token", 4096)
                if not self._save_credentials(host, user, token, {"host": host, "user": user}):
                    raise GitSettingsError("Could not save the Git credentials. Check the worker's Git configuration.")

            if version and action == "status":
                for config in (self.identity, self):
                    if config.git_config_file.is_file() and not config._include_registered():
                        raise GitSettingsError("Git settings are inactive. Check global Git config permissions and restart the worker.")
            name, email = self._defaults() if version else ("", "")
            account = self.saved_server()
            return {"version": version, "name": name, "email": email,
                    "managed": self.identity.git_config_file.exists(),
                    "server": account.get("host"), "username": account.get("user")}


git_integration = GitIntegration()
