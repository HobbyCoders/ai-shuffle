"""App-owned Git config includes for this worker's Git and GitLab accounts."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path

from fluid.tools.child_env import scrub_child_env

logger = logging.getLogger(__name__)


class GitConfigInclude:
    """One independent, removable include. Never rewrite a user's own Git settings."""

    def __init__(self, folder: str, config_dir: Path | None = None):
        self._folder = folder
        self._config_dir_override = config_dir
        self._lock = threading.RLock()

    @property
    def config_dir(self) -> Path:
        if self._config_dir_override is not None:
            return self._config_dir_override
        from app.core.config import settings
        data_dir = settings.data_dir
        if data_dir is None:  # set in model_post_init; never None at runtime
            raise RuntimeError("App data folder is not configured")
        return Path(data_dir) / self._folder

    @property
    def account_file(self) -> Path:
        return self.config_dir / "account.json"

    @property
    def git_config_file(self) -> Path:
        """App-owned git config holding the credential helper; the owner's
        global config only gains an ``include.path`` line pointing here."""
        return self.config_dir / "gitconfig"

    def credential_file_for(self, host: str) -> Path:
        """The token in git's credential format, one file per server, so a
        helper written for one server can never answer with another's token."""
        digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]
        return self.config_dir / f"git-credential-{digest}"

    def _write_private(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.chmod(name, 0o600)
            except OSError:
                pass
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    # ------------------------------------------------------------- git helper

    def _helper_command(self, host: str) -> str:
        path = self.credential_file_for(host).as_posix()
        if "'" in path:
            raise RuntimeError("The app data folder path contains a quote; git credentials cannot be configured.")
        # Answers only "get": a rejected push makes git call "erase", which
        # must not delete the saved token.
        return f"!f() {{ test \"$1\" = get && cat '{path}'; }}; f"

    def _git_config_text(self, host: str) -> str:
        """The app-owned config: a helper scoped to *host*, nothing else.

        The section is the full server URL, path included: git matches a
        path prefix on whole segments, so a server at ``/gitlab`` never hands
        its token to another one on the same domain (``/other``).
        """
        def quoted(value: str) -> str:
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

        return (
            "# Written by AI Shuffle for its Git connection; removed on disconnect.\n"
            f"[credential {quoted(host)}]\n"
            # The empty helper first clears helpers configured before this
            # file is included (a system credential manager would otherwise
            # answer first); the owner's own entries are never rewritten.
            "\thelper =\n"
            f"\thelper = {quoted(self._helper_command(host))}\n"
        )

    def _git_config(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "config", "--global", *args],
            capture_output=True, text=True, encoding="utf-8", check=False, timeout=10, env=scrub_child_env(),
        )

    def _include_registered(self) -> bool:
        current = self._git_config("--get-all", "include.path")
        return self.git_config_file.as_posix() in (current.stdout or "").splitlines()

    def _register_include(self) -> None:
        if self._include_registered():
            return
        result = self._git_config("--add", "include.path", self.git_config_file.as_posix())
        if result.returncode:
            raise RuntimeError("git config failed")

    def _unregister_include(self) -> None:
        """Remove only our ``include.path`` line. Best effort: once the
        included file is gone git ignores a dangling include."""
        if self._include_registered():
            self._git_config("--fixed-value", "--unset-all", "include.path", self.git_config_file.as_posix())

    def _unregister_include_quietly(self) -> None:
        try:
            self._unregister_include()
        except Exception as exc:  # noqa: BLE001 (git missing or hung: the include dangles harmlessly)
            logger.warning("Could not remove the Git include from git config (%s)", type(exc).__name__)

    def _credential_files(self) -> list[Path]:
        try:
            return sorted(self.config_dir.glob("git-credential-*"))
        except OSError:
            return []

    @staticmethod
    def _read_or_none(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def _restore(self, backups: dict[Path, bytes | None]) -> None:
        for path, data in backups.items():
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    self._write_private(path, data.decode("utf-8"))
            except Exception:  # noqa: BLE001
                logger.warning("Could not restore %s after a failed Git sign-in", path.name)

    def _save_credentials(self, host: str, username: str, token: str, account: dict) -> bool:
        credential_file = self.credential_file_for(host)
        with self._lock:
            # What a failure must put back. The account file is written last,
            # so the app never reports Connected for an unfinished sign-in.
            files = (credential_file, self.git_config_file, self.account_file)
            backups = {path: self._read_or_none(path) for path in files}
            # Until git answers, assume the line is ours to keep: a failed
            # probe must not remove an include an earlier sign-in added.
            was_registered = True
            try:
                was_registered = self._include_registered()
                self._write_private(credential_file, f"username={username}\npassword={token}\n")
                self._write_private(self.git_config_file, self._git_config_text(host))
                self._register_include()
                self._write_private(
                    self.account_file,
                    json.dumps(account),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Git sign-in could not be saved (%s)", type(exc).__name__)
                self._restore(backups)
                if not was_registered:
                    self._unregister_include_quietly()
                return False
            # The included config now names only this server; drop the
            # previous server's token.
            for stale in self._credential_files():
                if stale != credential_file:
                    stale.unlink(missing_ok=True)
        return True

    def _clear_credentials(self) -> bool:
        with self._lock:
            try:
                # The account goes first: from here on the app is signed out
                # even if a later step fails, and git's helper goes with its
                # config file (a dangling include.path is ignored by git).
                self.account_file.unlink(missing_ok=True)
                self.git_config_file.unlink(missing_ok=True)
                for path in self._credential_files():
                    path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Git sign-out failed (%s)", type(exc).__name__)
                return False
            self._unregister_include_quietly()
        return True
