"""
Git Branch Operations Mixin

Provides branch-related git operations: list, create, delete, checkout,
get current/default branch, ahead/behind counts, and remote HEAD checks.
"""

import logging
import os
import re
import stat
import subprocess
from typing import Any, Dict, List, Optional, Set, Tuple

from app.core.git_cache import (
    _git_cache,
    DEFAULT_BRANCH_CACHE_TTL,
)

logger = logging.getLogger(__name__)

_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_UNKNOWN = object()


def _read_first_line(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.readline().strip()


def _read_path_file(path: str) -> Optional[str]:
    """A path stored in a git file (``.git`` pointer, ``commondir``) as git
    reads it: trailing CR/LF dropped, spaces kept. None when it is not UTF-8
    or holds more than one line, which git would not read the same way."""
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        text = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        return None
    return None if "\n" in text or "\r" in text else text


def git_dirs(working_dir: str) -> Optional[Tuple[str, str]]:
    """``(gitdir, commondir)`` of *working_dir*'s own ``.git``, resolved as git
    does: a ``.git`` directory, or a ``gitdir: <path>`` file (linked worktree,
    ``--separate-git-dir``), relative paths taken from the file's directory;
    then either one's ``commondir`` file, relative to the gitdir.

    None when ``.git`` is missing or a symlink, or a pointer or ``commondir``
    cannot be read unambiguously: callers leave that layout to git.
    """
    dotgit = os.path.join(working_dir, ".git")
    try:
        mode = os.lstat(dotgit).st_mode
        if stat.S_ISDIR(mode):
            gitdir = dotgit
        elif stat.S_ISREG(mode):
            line = _read_path_file(dotgit)
            if not line or not line.startswith("gitdir: ") or line == "gitdir: ":
                return None
            gitdir = os.path.join(working_dir, line[len("gitdir: "):])
        else:
            return None
        commondir = gitdir
        commondir_file = os.path.join(gitdir, "commondir")
        if os.path.lexists(commondir_file):
            common = _read_path_file(commondir_file)
            if not common:
                return None
            commondir = os.path.join(gitdir, common)
    except OSError:
        return None
    return gitdir, commondir


def _head_branch_from_files(working_dir: str):
    """HEAD's branch read straight from a repository root's files.

    The busy-checkout guard asks for the branch of every active session's
    checkout on each status poll; a file read keeps that free of a subprocess
    per session. Returns the branch, None when HEAD is detached, or _UNKNOWN
    for anything unusual (not a repository root, an unborn branch, reftable
    storage, a layout :func:`git_dirs` leaves to git...), which the caller
    hands to git itself.
    """
    dirs = git_dirs(working_dir)
    if dirs is None:
        return _UNKNOWN
    gitdir, commondir = dirs
    try:
        head = _read_first_line(os.path.join(gitdir, "HEAD"))
        if _OBJECT_ID_RE.fullmatch(head):
            return None  # detached
        if not head.startswith("ref: refs/heads/") or head == "ref: refs/heads/.invalid":
            return _UNKNOWN
        ref = head[len("ref: "):]
        if os.path.isfile(os.path.join(commondir, ref)):
            return ref[len("refs/heads/"):]
        packed = os.path.join(commondir, "packed-refs")
        if os.path.isfile(packed):
            with open(packed, encoding="utf-8") as fh:
                if any(line.rstrip("\n").endswith(" " + ref) for line in fh):
                    return ref[len("refs/heads/"):]
    except (OSError, UnicodeDecodeError):
        pass
    return _UNKNOWN  # unborn, or a layout git should judge


class GitBranchMixin:
    """Mixin providing branch operations for GitService."""

    def get_current_branch(self, working_dir: str) -> Optional[str]:
        """Get the current branch name (None when detached or unknown)."""
        branch = _head_branch_from_files(working_dir)
        if branch is not _UNKNOWN:
            return branch
        return self._get_current_branch_cli(working_dir)

    def _get_current_branch_cli(self, working_dir: str) -> Optional[str]:
        try:
            # The full ref, not --abbrev-ref: a tag sharing the branch's name
            # makes the abbreviation "heads/<name>". Detached HEAD prints "HEAD"
            # and an unborn branch fails --verify; both are None.
            result = self._run_git(
                working_dir, ["rev-parse", "--verify", "--symbolic-full-name", "HEAD"], timeout=5)
            if result.returncode == 0:
                ref = result.stdout.strip()
                if ref.startswith("refs/heads/") and len(ref) > len("refs/heads/"):
                    return ref[len("refs/heads/"):]
            return None
        except (subprocess.SubprocessError, OSError) as e:
            logger.warning(f"get_current_branch failed for '{working_dir}': {e}")
            return None

    def get_held_branches(self, working_dir: str) -> Set[str]:
        """Branches a checkout is using: HEAD's, and those of a paused rebase or bisect.

        Both detach HEAD but return to (or rewrite) their branch when they end.
        Unlike :meth:`get_current_branch`, raises when Git cannot say, so an
        empty set means that no branch is in use.
        """
        head = self._run_git(working_dir, ["symbolic-ref", "-q", "HEAD"], timeout=5)
        dirs = git_dirs(working_dir)
        if head.returncode not in (0, 1) or dirs is None:
            raise ValueError(f"Cannot read which branches {working_dir!r} is using")
        refs = [head.stdout.strip()] if head.returncode == 0 else []
        for name in ("rebase-merge/head-name", "rebase-merge/update-refs",
                     "rebase-apply/head-name", "BISECT_START"):
            try:
                with open(os.path.join(dirs[0], name), encoding="utf-8") as fh:
                    # Commit ids and "detached HEAD" lines match no branch.
                    refs.extend(fh.read().splitlines())
            except FileNotFoundError:
                continue
        return {ref.removeprefix("refs/heads/") for ref in refs}

    def get_default_branch(self, working_dir: str) -> str:
        """
        Get the default branch name (usually main or master).
        Checks remote HEAD first, falls back to common names.
        Results are cached for 5 minutes per repo.
        """
        cache_key = f"default_branch:{working_dir}"
        cached = _git_cache.get(cache_key, DEFAULT_BRANCH_CACHE_TTL)
        if cached is not None:
            return cached

        return self._get_default_branch_cli(working_dir)

    def known_default_branch(self, working_dir: str, *, confirmed: bool = False) -> Optional[str]:
        """The default branch when the repository says so, else ``None``.

        Evidence: origin's recorded HEAD, then a local main/master. Never the
        branch a checkout has out (a feature branch is not the default) and
        never a bare guess. ``confirmed`` drops the main/master guess when the
        repository has an origin, whose own HEAD is then the only proof.
        """
        try:
            result = self._run_git(
                working_dir, ["symbolic-ref", "refs/remotes/origin/HEAD", "--short"], timeout=5,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip().replace("origin/", "", 1)
            if confirmed and self.has_origin(working_dir):
                return None
            for branch in ("main", "master"):
                result = self._run_git(
                    working_dir, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], timeout=5,
                )
                if result.returncode == 0:
                    return branch
        except (subprocess.SubprocessError, OSError) as e:
            logger.warning(f"known_default_branch failed for '{working_dir}': {e}")
        return None

    def has_origin(self, working_dir: str) -> bool:
        """Whether the repository has an ``origin`` remote configured."""
        try:
            result = self._run_git(working_dir, ["config", "--get", "remote.origin.url"], timeout=5)
        except (subprocess.SubprocessError, OSError):
            return False
        return result.returncode == 0 and bool(result.stdout.strip())

    def _get_default_branch_cli(self, working_dir: str) -> str:
        # Callers that must not act on a guess (cleanup, ship) check that the
        # returned branch exists; a repository with no known default still
        # answers "main" here, which they then find missing and stop.
        branch = self.known_default_branch(working_dir) or "main"
        _git_cache.put(f"default_branch:{working_dir}", branch)
        return branch

    def _remote_fetch_maps(self, working_dir: str) -> Dict[str, Dict[str, List[tuple]]]:
        """Each remote's fetch refspecs: ``{"maps": [(src, dst)], "excludes":
        [src]}`` per remote, from ``remote.<name>.fetch`` (``git remote add -t``
        writes exact ones, a ``^`` one excludes sources)."""
        result = self._run_git(working_dir, ["config", "--get-regexp", r"^remote\..*\.fetch$"], timeout=5)
        if result.returncode != 0:
            return {}
        remotes: Dict[str, Dict[str, List[tuple]]] = {}
        for line in result.stdout.splitlines():
            key, _, spec = line.strip().partition(" ")
            if not key.startswith("remote.") or not key.endswith(".fetch"):
                continue
            remote = key[len("remote."):-len(".fetch")]
            spec = spec.strip()
            if not remote or not spec:
                continue
            entry = remotes.setdefault(remote, {"maps": [], "excludes": []})
            if spec.startswith("^"):
                entry["excludes"].append(spec[1:])
                continue
            src, sep, dst = spec.lstrip("+").partition(":")
            if sep and src.count("*") == dst.count("*") <= 1:
                entry["maps"].append((src, dst))
        return remotes

    @staticmethod
    def _refspec_match(pattern: str, ref: str) -> Optional[str]:
        """The part of ``ref`` a one-wildcard refspec side's ``*`` stands for
        ("" for an exact side that equals it), or None when it does not match."""
        if "*" not in pattern:
            return "" if pattern == ref else None
        prefix, suffix = pattern.split("*", 1)
        # Git lets ``*`` match nothing: refs/heads/release* fetches "release".
        if len(ref) >= len(prefix) + len(suffix) and ref.startswith(prefix) and ref.endswith(suffix):
            return ref[len(prefix):len(ref) - len(suffix)]
        return None

    @staticmethod
    def _plausible_ref(name: str) -> bool:
        """Every rule of ``git check-ref-format --allow-onelevel``: a wildcard
        substitution can spell a name Git would never fetch (an empty capture
        in refs/pull/*/head or release.*.candidate)."""
        if not name or name == "@" or name.endswith(".") or ".." in name or "@{" in name:
            return False
        if any(ord(c) < 0x20 or ord(c) == 0x7F or c in " ~^:?*[\\" for c in name):
            return False
        return all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))

    @classmethod
    def _remote_ref_owner(cls, refname: str, remotes: Dict[str, Dict[str, List[tuple]]]) -> tuple:
        """(remote, branch on that remote) for a remote-tracking ref, or
        (None, None) when no remote's refspecs write it or more than one can.
        The branch comes from the refspec's source side, so a mapping such as
        ``refs/heads/releases/*:refs/remotes/up/releases/*`` keeps "releases/";
        a source that is not a branch yields (remote, None)."""
        owners = set()
        for remote, entry in remotes.items():
            for src, dst in entry["maps"]:
                capture = cls._refspec_match(dst, refname)
                if capture is None:
                    continue
                source = src.replace("*", capture)
                # An empty capture can spell a name Git would never fetch
                # (refs/pull//head): that source did not write the ref.
                if not cls._plausible_ref(source):
                    continue
                if any(cls._refspec_match(ex, source) is not None for ex in entry["excludes"]):
                    continue
                if source.startswith("refs/heads/"):
                    branch = source[len("refs/heads/"):]
                elif source.startswith("refs/"):
                    branch = None
                else:
                    branch = source  # "main" in a refspec means refs/heads/main
                owners.add((remote, branch or None))
        if len({remote for remote, _ in owners}) != 1:
            return None, None
        # One remote, but two of its refspecs could have sourced the ref (its
        # heads mapping and a pull-request ref, say): the remote is known, the
        # branch is not.
        if len(owners) != 1:
            return next(iter(owners))[0], None
        return next(iter(owners))

    def _remote_tracking_refs(self, working_dir: str) -> set:
        """Every ref under ``refs/remotes/``, from one ``for-each-ref``, for a
        branch list that hides remote rows. A failed listing reads as no refs,
        as a failed per-ref ``rev-parse --verify`` did. Rows split on ``\\n``
        only: a refname cannot hold one, but may hold other line breaks."""
        result = self._run_git(
            working_dir, ["for-each-ref", "--format=%(refname)", "refs/remotes/"], timeout=10
        )
        if result.returncode != 0:
            return set()
        return {line for line in result.stdout.split("\n") if line}

    def list_branches(
        self,
        working_dir: str,
        include_remote: bool = True
    ) -> List[Dict[str, Any]]:
        """
        List all branches in the repository.

        Args:
            working_dir: Repository directory
            include_remote: Include remote tracking branches

        Returns:
            List of branch dictionaries with:
            - name: Branch name
            - is_current: True if this is the current branch
            - is_remote: True if this is a remote tracking branch
            - commit: Short commit SHA
            - commit_message: First line of commit message
            - ahead: Commits ahead of tracking branch (local only)
            - behind: Commits behind tracking branch (local only)
        """
        try:
            # Use for-each-ref for structured output.
            # Include %(refname) to reliably determine local vs remote.
            # Fields are NUL-separated: a refname or commit subject may hold
            # "|" or other punctuation, but never a NUL. Rows are split on
            # "\n" only (a subject may hold other Unicode line breaks).
            format_str = (
                "%(refname)%00%(refname:short)%00%(objectname:short)%00%(HEAD)"
                "%00%(upstream:short)%00%(upstream:track)%00%(symref)%00%(subject)"
            )
            args = [
                "for-each-ref",
                f"--format={format_str}",
                "refs/heads/"
            ]
            if include_remote:
                args.append("refs/remotes/")

            result = self._run_git(working_dir, args, timeout=10)
            if result.returncode != 0:
                logger.warning(f"Failed to list branches: {result.stderr}")
                return []

            # Which remote wrote each remote-tracking ref, from the remotes'
            # fetch refspecs (a remote's name may hold "/", and a refspec may
            # map anywhere), so the picker never guesses from the ref's path.
            remote_maps = self._remote_fetch_maps(working_dir) if include_remote else {}
            # A row with fewer fields is a fragment, not a ref: skip it.
            rows = [parts for parts in (line.split("\x00") for line in result.stdout.strip().split("\n"))
                    if len(parts) == 8]
            # Which remote-tracking refs exist, for the counterpart check
            # below: one inventory instead of a ``rev-parse`` per branch. With
            # remote rows shown the listing above already holds every one;
            # otherwise they are listed once, on first need.
            remote_tracking_refs: set | None = (
                {parts[0] for parts in rows if parts[0].startswith("refs/remotes/")}
                if include_remote else None
            )

            branches = []
            for parts in rows:
                refname = parts[0]
                name = parts[1]
                commit = parts[2]
                is_current = parts[3] == "*"
                upstream = parts[4]
                track_info = parts[5]
                symref = parts[6]
                message = parts[7]

                # Determine local vs remote from the full ref path
                is_remote = refname.startswith("refs/remotes/")

                # Skip each remote's HEAD pointer: a symbolic ref, whatever its
                # name ("origin/HEAD", or the bare "origin" on newer git). A real
                # branch named HEAD is not symbolic and stays.
                if is_remote and symref:
                    continue

                remote, remote_branch = (
                    self._remote_ref_owner(refname, remote_maps) if is_remote else (None, None)
                )

                # Parse ahead/behind from track info like "[ahead 1, behind 2]"
                ahead = 0
                behind = 0
                if track_info:
                    if "ahead" in track_info:
                        try:
                            ahead = int(track_info.split("ahead ")[1].split(",")[0].split("]")[0])
                        except (IndexError, ValueError):
                            pass
                    if "behind" in track_info:
                        try:
                            behind = int(track_info.split("behind ")[1].split("]")[0])
                        except (IndexError, ValueError):
                            pass

                # Determine the effective upstream for pull/push operations.
                # If a branch's configured upstream points to a DIFFERENT branch
                # (e.g., feature tracking origin/main), use the branch's own
                # remote counterpart (origin/feature) for ahead/behind instead.
                # This prevents "Pull 1" showing on feature when main gets a
                # new commit — the pull button should only reflect changes to
                # the branch's own remote counterpart.
                effective_upstream = upstream if upstream else None
                if not is_remote and upstream and not upstream.endswith(f"/{name}"):
                    # Upstream points to a different branch (e.g., origin/main
                    # for a branch named "feature"). Extract the remote name
                    # and check if the branch's own remote counterpart exists.
                    remote_name = upstream.split("/")[0] if "/" in upstream else "origin"
                    own_remote_ref = f"{remote_name}/{name}"
                    if remote_tracking_refs is None:
                        remote_tracking_refs = self._remote_tracking_refs(working_dir)
                    if f"refs/remotes/{own_remote_ref}" in remote_tracking_refs:
                        # Own remote counterpart exists — compute ahead/behind
                        # against it instead of the configured upstream.
                        effective_upstream = own_remote_ref
                        ab_result = self._run_git(
                            working_dir,
                            ["rev-list", "--left-right", "--count",
                             f"{name}...{own_remote_ref}"],
                            timeout=5
                        )
                        ab_parts = ab_result.stdout.strip().split() if ab_result.returncode == 0 else []
                        if len(ab_parts) >= 2:
                            ahead = int(ab_parts[0])
                            behind = int(ab_parts[1])
                        else:
                            # No count against the counterpart: show nothing
                            # to push or pull rather than the base's counts.
                            ahead = 0
                            behind = 0
                            effective_upstream = None
                    else:
                        # No remote counterpart — branch hasn't been pushed yet.
                        # Reset ahead/behind to 0 since there's nothing to
                        # pull from; the upstream (e.g., origin/main) comparison
                        # is misleading for pull/push UI.
                        ahead = 0
                        behind = 0
                        effective_upstream = None

                branches.append({
                    "name": name,
                    "is_current": is_current,
                    "is_remote": is_remote,
                    "remote": remote,
                    "remote_branch": remote_branch,
                    "commit": commit,
                    "commit_message": message[:100],
                    "upstream": effective_upstream,
                    "ahead": ahead,
                    "behind": behind
                })

            # Sort: current first, then local branches, then remote
            branches.sort(key=lambda b: (
                not b["is_current"],
                b["is_remote"],
                b["name"].lower()
            ))

            return branches

        except Exception as e:
            logger.error(f"Error listing branches: {e}")
            return []

    def create_branch(
        self,
        working_dir: str,
        name: str,
        start_point: Optional[str] = None
    ) -> bool:
        """
        Create a new branch.

        Args:
            working_dir: Repository directory
            name: New branch name
            start_point: Starting commit/branch (default: HEAD)

        Returns:
            True if successful, False otherwise
        """
        try:
            args = ["branch", "--", name]
            if start_point:
                args.append(start_point)

            result = self._run_git(working_dir, args, timeout=10)
            if result.returncode == 0:
                logger.debug(f"Created branch: {name}")
                return True

            logger.warning(f"Failed to create branch {name}: {result.stderr}")
            return False
        except Exception as e:
            logger.error(f"Error creating branch {name}: {e}")
            return False

    def switch_to_new_branch(self, working_dir: str, name: str) -> Tuple[bool, str]:
        """Create ``name`` at HEAD and switch to it, carrying working-tree changes.

        Returns ``(success, error)``. Uncommitted changes come along because the
        new branch starts at the current HEAD.
        """
        if not name or name.startswith("-") or not self.is_valid_branch_name(working_dir, name):
            return False, f"Invalid branch name: {name!r}"
        try:
            result = self._run_git(working_dir, ["switch", "-c", name], timeout=30)
            if result.returncode == 0:
                self.invalidate_status_cache(working_dir)
                return True, ""
            return False, (result.stderr or "").strip() or f"Failed to create branch '{name}'"
        except Exception as e:
            logger.error(f"Error switching to new branch {name}: {e}")
            return False, f"Failed to create branch '{name}'"

    def is_valid_branch_name(self, working_dir: str, name: str) -> bool:
        """Ask git itself whether ``name`` is a legal branch name."""
        try:
            result = self._run_git(working_dir, ["check-ref-format", "--branch", name], timeout=10)
            return result.returncode == 0
        except Exception:
            return False

    def delete_branch(
        self,
        working_dir: str,
        name: str,
        force: bool = False
    ) -> bool:
        """
        Delete a branch.

        Args:
            working_dir: Repository directory
            name: Branch name to delete
            force: Force delete even if not fully merged

        Returns:
            True if successful, False otherwise
        """
        try:
            flag = "-D" if force else "-d"
            result = self._run_git(working_dir, ["branch", flag, "--", name], timeout=10)
            if result.returncode == 0:
                logger.debug(f"Deleted branch: {name}")
                return True

            logger.warning(f"Failed to delete branch {name}: {result.stderr}")
            return False
        except Exception as e:
            logger.error(f"Error deleting branch {name}: {e}")
            return False

    def checkout(self, working_dir: str, ref: str) -> bool:
        """
        Checkout a branch or commit.

        Args:
            working_dir: Repository directory
            ref: Branch name or commit SHA to checkout

        Returns:
            True if successful, False otherwise
        """
        try:
            # Use refs/heads/ prefix to prevent flag injection from ref names starting with -
            safe_ref = f"refs/heads/{ref}" if ref.startswith("-") else ref
            result = self._run_git(working_dir, ["checkout", safe_ref], timeout=30)
            if result.returncode == 0:
                logger.debug(f"Checked out: {ref}")
                self.invalidate_status_cache(working_dir)
                return True

            logger.warning(f"Failed to checkout {ref}: {result.stderr}")
            return False
        except Exception as e:
            logger.error(f"Error checking out {ref}: {e}")
            return False
