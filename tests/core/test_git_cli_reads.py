"""GitService read paths against real repositories.

Every read runs as a git CLI subprocess (no in-process libgit2, #436). Each
test runs against a real temporary repository: keys, paths and edge-case
behaviour (empty repo, detached HEAD, conflicts, renames, binary and non-UTF-8
file names).
"""

import json
import os
import subprocess

import pytest

from app.core.git_cache import _git_cache
from app.core.git_service import GitService
from tests.git_repo_helpers import (
    clone,
    commit_file,
    git,
    hermetic_git_env,
    init_repo,
    make_origin,
    non_utf8_name_supported,
    write,
)

STATUS_KEYS = {
    "is_git_repo", "current_branch", "is_detached", "head_commit", "remote_url",
    "is_clean", "staged", "modified", "untracked", "ahead", "behind",
    "differs_from_base", "unpushed", "matches_base_tree", "conflicts",
}


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    hermetic_git_env(monkeypatch, tmp_path)
    _git_cache.invalidate_prefix("")


@pytest.fixture
def svc():
    return GitService()


@pytest.fixture
def repo(tmp_path):
    return init_repo(tmp_path / "repo", {
        "a.txt": "".join(f"line {i}\n" for i in range(20)),
        "del.txt": "delete me\n",
        "mod.txt": "one\n",
        "keep.txt": "keep\n",
        "img.bin": b"\x00\x01\x02" * 10,
    })


def _fresh(svc, path):
    svc.invalidate_status_cache(str(path))
    return svc.get_status(str(path))


def _staged(status):
    return {(s["file"], s["status"]) for s in status["staged"]}


# =============================================================================
# Status parsing
# =============================================================================


def test_status_reports_index_codes_worktree_changes_and_untracked(svc, repo):
    git(repo, "rm", "-q", "del.txt")                     # D  (staged delete)
    write(repo / "mod.txt", "one\ntwo\n")
    git(repo, "add", "mod.txt")
    write(repo / "mod.txt", "one\ntwo\nthree\n")          # MM (staged + unstaged)
    write(repo / "new.txt", "new\n")
    git(repo, "add", "new.txt")                          # A
    os.remove(repo / "keep.txt")                         # " D" unstaged delete
    write(repo / "loose.txt", "untracked\n")             # ??

    status = _fresh(svc, repo)

    assert set(status) == STATUS_KEYS
    assert status["is_git_repo"] is True
    assert status["current_branch"] == "main"
    assert status["is_detached"] is False
    assert len(status["head_commit"]) == 12
    assert _staged(status) == {("del.txt", "D"), ("mod.txt", "M"), ("new.txt", "A")}
    # An unstaged deletion is a worktree modification.
    assert sorted(status["modified"]) == ["keep.txt", "mod.txt"]
    assert status["untracked"] == ["loose.txt"]
    assert status["conflicts"] == []
    assert status["is_clean"] is False
    json.dumps(status)  # the API serializes this dict verbatim


def test_clean_repository_is_clean(svc, repo):
    status = _fresh(svc, repo)
    assert status["is_clean"] is True
    assert status["staged"] == status["modified"] == status["untracked"] == []


def test_staged_rename_reports_usable_paths(svc, repo):
    git(repo, "mv", "a.txt", "renamed.txt")

    staged = _staged(_fresh(svc, repo))

    # Porcelain -z gives the destination path with the R code; the old
    # "a.txt -> renamed.txt" display string is not a path at all.
    assert staged == {("renamed.txt", "R")}
    for path, _code in staged:
        assert " -> " not in path


def test_worktree_rename_of_intent_to_add_file(svc, repo):
    """``git add -N`` after a rename gives porcelain ``" R new\\0old\\0"``: the
    source is a separate -z entry for a worktree rename too, and must never be
    parsed as a status line (``MM.txt`` would read as a phantom ``MM`` entry)."""
    commit_file(repo, "MM.txt", "x\n", "add MM.txt")
    os.rename(repo / "MM.txt", repo / "new file.txt")
    git(repo, "add", "-N", "new file.txt")

    status = _fresh(svc, repo)

    # The new path and the vanished source are both worktree changes.
    assert sorted(status["modified"]) == ["MM.txt", "new file.txt"]
    assert status["untracked"] == status["conflicts"] == []
    assert _staged(status) == set()


def test_non_ascii_path_is_reported_verbatim(svc, repo):
    write(repo / "café menu.txt", "x\n")
    write(repo / "日本.md", "y\n")

    status = _fresh(svc, repo)

    assert sorted(status["untracked"]) == sorted(["café menu.txt", "日本.md"])


def test_non_utf8_path_is_serializable(svc, repo):
    if not non_utf8_name_supported(repo):
        pytest.skip("filesystem rejects non-UTF-8 names")
    with open(os.path.join(os.fsencode(repo), b"bad\xff.txt"), "wb") as fh:
        fh.write(b"x\n")

    status = _fresh(svc, repo)

    assert status["untracked"] == ["bad�.txt"]
    # A lone surrogate would make every JSON response carrying it fail.
    json.dumps(status, ensure_ascii=False).encode("utf-8")


def _conflicting_merge(repo, base_rel="c.txt"):
    git(repo, "checkout", "-q", "-b", "other")
    commit_file(repo, base_rel, "other side\n", "other")
    git(repo, "checkout", "-q", "main")
    commit_file(repo, base_rel, "main side\n", "main")
    git(repo, "merge", "other", check=False)


def test_content_conflict_is_listed_only_as_conflict(svc, repo):
    commit_file(repo, "c.txt", "base\n", "base")
    _conflicting_merge(repo)

    status = _fresh(svc, repo)

    assert status["conflicts"] == ["c.txt"]
    assert status["staged"] == [] and status["modified"] == []
    assert status["is_clean"] is False
    assert svc._get_conflict_files(str(repo)) == ["c.txt"]


def test_add_add_and_delete_modify_conflicts(svc, repo):
    # add/add: both branches create the same path.
    _conflicting_merge(repo, "both.txt")
    add_add = _fresh(svc, repo)
    assert add_add["conflicts"] == ["both.txt"]
    assert add_add["modified"] == [] and _staged(add_add) == set()
    git(repo, "merge", "--abort")
    # delete/modify: main deletes, other modifies.
    git(repo, "checkout", "-q", "-b", "mod-side")
    commit_file(repo, "keep.txt", "changed\n", "modify keep")
    git(repo, "checkout", "-q", "main")
    git(repo, "rm", "-q", "keep.txt")
    git(repo, "commit", "-q", "-m", "delete keep")
    git(repo, "merge", "mod-side", check=False)

    status = _fresh(svc, repo)

    assert status["conflicts"] == ["keep.txt"]
    assert status["modified"] == []
    assert _staged(status) == set()


def test_detached_head(svc, repo):
    first = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "later.txt", "x\n", "later")
    git(repo, "checkout", "-q", first)

    status = _fresh(svc, repo)

    assert status["is_detached"] is True
    assert status["current_branch"] is None
    assert status["head_commit"] == first[:12]
    assert status["ahead"] == 0 and status["unpushed"] is None
    assert svc.get_current_branch(str(repo)) is None


def test_empty_repository_status_and_stats(svc, tmp_path):
    repo = init_repo(tmp_path / "empty", commit=False)
    write(repo / "first.txt", "a\nb\n")
    write(repo / "loose.txt", "c\n")
    git(repo, "add", "first.txt")

    status = _fresh(svc, repo)

    assert status["is_git_repo"] is True
    assert status["current_branch"] is None
    assert status["head_commit"] is None
    assert status["is_detached"] is False
    assert _staged(status) == {("first.txt", "A")}
    assert status["untracked"] == ["loose.txt"]
    # An unborn HEAD still diffs the index against the empty tree.
    assert svc.get_diff_stats(str(repo)) == {"additions": 2, "deletions": 0, "files_changed": 1}
    assert svc.get_per_file_diff_stats(str(repo)) == [
        {"file": "first.txt", "additions": 2, "deletions": 0, "is_binary": False, "staged": True},
    ]
    staged_diff = svc.get_file_diff(str(repo), "first.txt", staged=True)
    assert "+a" in staged_diff["diff"] and "+b" in staged_diff["diff"]
    assert svc.get_commit_graph(str(repo)) == []
    assert svc.list_branches(str(repo)) == []
    assert svc.get_branch_log(str(repo)) == ("", "")


def test_non_repository_and_nested_directory(svc, tmp_path, repo):
    plain = tmp_path / "plain"
    plain.mkdir()
    nested = repo / "sub"
    nested.mkdir()
    write(nested / "x.txt", "x\n")

    assert _fresh(svc, plain)["is_git_repo"] is False
    assert svc.is_git_repo(str(plain)) is False
    # A folder inside another repository is not a repository root: it must not
    # report (or let the UI act on) the enclosing repository's changes.
    nested_status = _fresh(svc, nested)
    assert nested_status["is_git_repo"] is False
    assert nested_status["untracked"] == []
    assert svc.is_git_repo(str(nested)) is False
    assert svc.is_git_repo(str(repo)) is True
    assert svc.get_diff_stats(str(plain)) == {"additions": 0, "deletions": 0, "files_changed": 0}


# =============================================================================
# Ahead / behind against origin
# =============================================================================


def test_ahead_behind_unpushed_and_base_tree(svc, tmp_path, repo):
    bare = make_origin(tmp_path, repo)
    git(repo, "checkout", "-q", "-b", "feature")
    commit_file(repo, "f.txt", "1\n", "f1")
    commit_file(repo, "f.txt", "2\n", "f2")

    status = _fresh(svc, repo)
    assert (status["ahead"], status["behind"]) == (2, 0)
    assert status["differs_from_base"] is True
    assert status["matches_base_tree"] is False
    assert status["unpushed"] is None           # never pushed
    assert status["remote_url"] == str(bare)

    git(repo, "push", "-q", "-u", "origin", "feature")
    assert _fresh(svc, repo)["unpushed"] == 0
    commit_file(repo, "f.txt", "3\n", "f3")
    assert _fresh(svc, repo)["unpushed"] == 1

    # Advance origin/main from another clone: the feature branch falls behind.
    other = clone(tmp_path, bare, "other")
    commit_file(other, "o.txt", "o\n", "other work")
    git(other, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    status = _fresh(svc, repo)
    assert (status["ahead"], status["behind"]) == (3, 1)


def test_commits_that_cancel_out_do_not_differ_from_base(svc, repo):
    git(repo, "checkout", "-q", "-b", "noop")
    commit_file(repo, "mod.txt", "changed\n", "change")
    commit_file(repo, "mod.txt", "one\n", "revert")

    status = _fresh(svc, repo)

    assert status["ahead"] == 2
    assert status["differs_from_base"] is False
    assert status["matches_base_tree"] is True


# =============================================================================
# Diff statistics
# =============================================================================


def test_diff_stats_staged_unstaged_and_binary(svc, repo):
    write(repo / "mod.txt", "one\ntwo\n")
    git(repo, "add", "mod.txt")                                  # staged +1
    write(repo / "mod.txt", "one\ntwo\nthree\n")                 # unstaged +1
    write(repo / "a.txt", "replaced\n")                          # unstaged +1 -20
    write(repo / "img.bin", b"\x00\x09" * 10)                    # binary

    both = svc.get_diff_stats(str(repo))
    staged_only = svc.get_diff_stats(str(repo), include_unstaged=False)

    assert both == {"additions": 3, "deletions": 20, "files_changed": 3}
    assert staged_only == {"additions": 1, "deletions": 0, "files_changed": 1}


def test_diff_stats_follow_outside_edits_without_app_invalidation(svc, repo):
    write(repo / "mod.txt", "one\ntwo\n")
    assert svc.get_diff_stats(str(repo))["additions"] == 1
    write(repo / "mod.txt", "one\ntwo\nthree\n")
    assert svc.get_per_file_diff_stats(str(repo))[0]["additions"] == 2


def test_per_file_stats_split_staged_and_flag_binary(svc, repo):
    write(repo / "mod.txt", "one\ntwo\n")
    git(repo, "add", "mod.txt")
    write(repo / "mod.txt", "one\ntwo\nthree\n")
    write(repo / "img.bin", b"\x00\x09" * 10)

    rows = sorted(
        svc.get_per_file_diff_stats(str(repo)), key=lambda r: (r["file"], r["staged"])
    )

    assert rows == [
        {"file": "img.bin", "additions": 0, "deletions": 0, "is_binary": True, "staged": False},
        {"file": "mod.txt", "additions": 1, "deletions": 0, "is_binary": False, "staged": False},
        {"file": "mod.txt", "additions": 1, "deletions": 0, "is_binary": False, "staged": True},
    ]


def test_per_file_stats_use_status_paths_for_renames_and_unicode(svc, repo):
    (repo / "dir with space").mkdir()
    git(repo, "mv", "a.txt", "dir with space/rénamed.txt")
    write(repo / "café.txt", "x\n")
    git(repo, "add", "café.txt")

    stats = svc.get_per_file_diff_stats(str(repo))
    status_paths = {s["file"] for s in _fresh(svc, repo)["staged"]}

    stat_paths = {r["file"] for r in stats}
    assert "dir with space/rénamed.txt" in stat_paths
    assert "café.txt" in stat_paths
    # Every stats row keys onto a path the status reports (changed-files joins on it).
    assert stat_paths <= status_paths
    assert not any("=>" in p or p.startswith('"') for p in stat_paths)


# =============================================================================
# Per-file diffs
# =============================================================================


def test_file_diff_tracked_staged_and_unstaged(svc, repo):
    write(repo / "mod.txt", "one\nstaged\n")
    git(repo, "add", "mod.txt")
    write(repo / "mod.txt", "one\nstaged\nunstaged\n")

    unstaged = svc.get_file_diff(str(repo), "mod.txt")
    staged = svc.get_file_diff(str(repo), "mod.txt", staged=True)

    assert set(unstaged) == {"file", "diff", "is_binary", "truncated"}
    assert unstaged["file"] == "mod.txt"
    assert "+unstaged" in unstaged["diff"] and "+staged" not in unstaged["diff"]
    assert "+staged" in staged["diff"] and "+unstaged" not in staged["diff"]
    assert unstaged["is_binary"] is staged["is_binary"] is False


def test_file_diff_binary_tracked_and_untracked(svc, repo):
    write(repo / "img.bin", b"\x00\x09" * 10)
    write(repo / "new.bin", b"\x00\xff" * 10)

    for rel in ("img.bin", "new.bin"):
        result = svc.get_file_diff(str(repo), rel)
        assert result["is_binary"] is True, rel
        assert result["diff"] == "Binary file (not displayable)"


def test_file_diff_untracked_text_is_synthesized(svc, repo):
    write(repo / "fresh.txt", "alpha\nbeta\n")

    diff = svc.get_file_diff(str(repo), "fresh.txt")["diff"]

    assert "--- /dev/null" in diff and "+++ b/fresh.txt" in diff
    assert "@@ -0,0 +1,2 @@" in diff
    assert "+alpha\n+beta\n" in diff


def test_cli_untracked_diff_treats_an_option_like_name_as_a_path(svc, repo):
    """R8-9: the CLI fallback's numstat for an untracked file had no ``--``, so
    a file named ``--output=<x>`` made ``git diff`` create or truncate <x>."""
    name = "--output=victim.txt"
    write(repo / name, "alpha\n")

    result = svc.get_file_diff(str(repo), name)

    assert not (repo / "victim.txt").exists()
    assert "+alpha" in result["diff"]


def test_file_diff_large_file_is_truncated(svc, repo):
    write(repo / "a.txt", "changed line\n" * 5000)

    result = svc.get_file_diff(str(repo), "a.txt", max_chars=1000)

    assert result["truncated"] is True
    assert result["diff"].endswith("[... diff truncated ...]")
    assert len(result["diff"]) < 1100


def test_file_diff_of_staged_rename(svc, repo):
    git(repo, "mv", "a.txt", "renamed.txt")

    result = svc.get_file_diff(str(repo), "renamed.txt", staged=True)

    assert result["is_binary"] is False
    assert "renamed.txt" in result["diff"]


@pytest.mark.parametrize("kind", ["relative", "absolute", "symlink"])
def test_file_diff_never_reads_outside_the_repository(svc, tmp_path, repo, kind, request):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET\n")
    if kind == "symlink":
        request.getfixturevalue("requires_symlinks")
        os.symlink(secret, repo / "leak.txt")
    rel = {"relative": "../secret.txt", "absolute": str(secret), "symlink": "leak.txt"}[kind]
    result = svc.get_file_diff(str(repo), rel)
    assert "TOP SECRET" not in result["diff"], rel
    assert svc.get_file_diff(str(repo), "../secret.txt")["diff"] in (
        "", "Error: path traversal blocked",
    )


def test_diff_text_combines_and_truncates(svc, repo):
    write(repo / "mod.txt", "one\nstaged\n")
    git(repo, "add", "mod.txt")
    write(repo / "keep.txt", "keep\nunstaged\n")

    both = svc.get_diff_text(str(repo))
    staged_only = svc.get_diff_text(str(repo), include_unstaged=False)
    short = svc.get_diff_text(str(repo), max_chars=40)

    assert "+staged" in both and "+unstaged" in both
    assert "+staged" in staged_only and "+unstaged" not in staged_only
    assert short.endswith("[... diff truncated ...]") and len(short) < 80


# =============================================================================
# Branches, commit graph, branch log, default branch
# =============================================================================


def test_list_branches_upstreams_and_ordering(svc, tmp_path, repo):
    make_origin(tmp_path, repo)
    git(repo, "checkout", "-q", "-b", "pushed")
    commit_file(repo, "p.txt", "p\n", "pushed work | with pipe")
    git(repo, "push", "-q", "-u", "origin", "pushed")
    commit_file(repo, "p.txt", "p2\n", "unpushed follow-up")
    # Tracks origin/main but has no remote counterpart of its own.
    git(repo, "checkout", "-q", "-b", "Tracking", "--track", "origin/main")
    commit_file(repo, "t.txt", "t\n", "tracking work")
    git(repo, "checkout", "-q", "main")

    branches = svc.list_branches(str(repo))
    by_name = {b["name"]: b for b in branches}

    assert branches[0]["name"] == "main" and branches[0]["is_current"] is True
    local = [b["name"] for b in branches if not b["is_remote"]]
    assert local == ["main", "pushed", "Tracking"]
    assert "origin/HEAD" not in by_name and "origin" not in by_name
    assert {"origin/main", "origin/pushed"} <= set(by_name)
    assert by_name["origin/main"]["is_remote"] is True
    assert by_name["main"]["upstream"] == "origin/main"
    assert (by_name["pushed"]["upstream"], by_name["pushed"]["ahead"]) == ("origin/pushed", 1)
    assert by_name["Tracking"]["upstream"] is None
    assert (by_name["Tracking"]["ahead"], by_name["Tracking"]["behind"]) == (0, 0)
    assert by_name["main"]["commit"] == git(repo, "rev-parse", "--short=7", "main")
    remote_msg = by_name["origin/pushed"]["commit_message"]
    assert remote_msg == "pushed work | with pipe"
    assert [b["name"] for b in svc.list_branches(str(repo), include_remote=False)] == local
    assert by_name["origin/main"]["remote"] == "origin"
    assert by_name["main"]["remote"] is None


def _counted_git(svc, monkeypatch):
    """Record the git subcommand of every call ``svc`` makes."""
    calls = []
    real = svc._run_git

    def run_git(working_dir, args, *a, **k):
        calls.append(args[0])
        return real(working_dir, args, *a, **k)

    monkeypatch.setattr(svc, "_run_git", run_git)
    return calls


def test_list_branches_counterpart_check_is_one_inventory(svc, tmp_path, repo, monkeypatch):
    """The branch picker learns which base-tracking branches were pushed from
    one ref inventory, not a ``rev-parse`` per branch; only a branch with a
    real counterpart costs a ``rev-list``. Labels and counts are unchanged."""
    make_origin(tmp_path, repo)
    pushed, unpushed = [], []
    for i in range(12):
        name = f"feat-{i:02d}"
        git(repo, "checkout", "-q", "-b", name, "--track", "origin/main")
        commit_file(repo, f"{name}.txt", "x\n", f"work {i}")
        if i % 2 == 0:
            git(repo, "push", "-q", "origin", name)  # counterpart exists; upstream stays origin/main
            commit_file(repo, f"{name}.txt", "y\n", f"unpushed {i}")
            pushed.append(name)
        else:
            unpushed.append(name)
    # #2134: a remote with a fixed-prefix refspec, and a branch tracking it.
    up = tmp_path / "up.git"
    git(tmp_path, "init", "-q", "--bare", str(up))
    git(repo, "push", "-q", str(up), "main:refs/heads/releases/1.0")
    git(repo, "remote", "add", "up", str(up))
    git(repo, "config", "--replace-all", "remote.up.fetch", "+refs/heads/releases/*:refs/remotes/up/releases/*")
    git(repo, "fetch", "-q", "up")
    git(repo, "branch", "-q", "rel", "--track", "up/releases/1.0")
    git(repo, "checkout", "-q", "main")
    calls = _counted_git(svc, monkeypatch)

    def listed(include_remote):
        calls.clear()
        rows = {b["name"]: b for b in svc.list_branches(str(repo), include_remote=include_remote)
                if not b["is_remote"]}
        return rows, sorted(calls)

    for include_remote, inventory in ((True, ["config", "for-each-ref"]),
                                      (False, ["for-each-ref", "for-each-ref"])):
        rows, made = listed(include_remote)
        assert made == sorted(inventory + ["rev-list"] * len(pushed)), include_remote
        for name in pushed:
            assert (rows[name]["upstream"], rows[name]["ahead"], rows[name]["behind"]) == (f"origin/{name}", 1, 0)
        for name in unpushed:
            assert (rows[name]["upstream"], rows[name]["ahead"], rows[name]["behind"]) == (None, 0, 0)
        # No "up/rel" counterpart: unpushed, as before.
        assert (rows["rel"]["upstream"], rows["rel"]["ahead"]) == (None, 0)
        assert rows["main"]["upstream"] == "origin/main"

    # Detached HEAD lists the same branches at the same cost, none current.
    git(repo, "checkout", "-q", "--detach", "HEAD")
    rows, made = listed(False)
    assert made == sorted(["for-each-ref", "for-each-ref"] + ["rev-list"] * len(pushed))
    assert not any(b["is_current"] for b in rows.values())

    # An unborn repository has nothing to inventory.
    empty = tmp_path / "unborn"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "main")
    calls.clear()
    assert svc.list_branches(str(empty)) == []
    assert sorted(calls) == ["config", "for-each-ref"]


def test_list_branches_lookalike_remote_ref_is_not_a_counterpart(svc, tmp_path, repo):
    """A remote ref whose name only starts with the branch's (a "|" or a
    Unicode line break after it) is not that branch's pushed counterpart."""
    make_origin(tmp_path, repo)
    git(repo, "checkout", "-q", "-b", "feature", "--track", "origin/main")
    commit_file(repo, "f.txt", "f\n", "feature work")
    git(repo, "checkout", "-q", "main")
    head = git(repo, "rev-parse", "main")
    lookalikes = ("origin/feature|legacy", "origin/feature legacy")
    for ref in lookalikes:
        git(repo, "update-ref", f"refs/remotes/{ref}", head)

    for include_remote in (True, False):
        rows = {b["name"]: b for b in svc.list_branches(str(repo), include_remote=include_remote)}
        feature = rows["feature"]
        assert (feature["upstream"], feature["ahead"], feature["behind"]) == (None, 0, 0), include_remote
        if include_remote:
            assert set(lookalikes) <= set(rows)
            assert rows["origin/feature|legacy"]["remote_branch"] == "feature|legacy"


def test_list_branches_failed_counterpart_count_shows_nothing_to_sync(svc, tmp_path, repo, monkeypatch):
    """When the count against a real counterpart fails, the row shows no
    upstream and no counts, not the base branch's."""
    make_origin(tmp_path, repo)
    git(repo, "checkout", "-q", "-b", "feature", "--track", "origin/main")
    commit_file(repo, "f.txt", "f\n", "feature work")
    git(repo, "push", "-q", "origin", "feature")
    commit_file(repo, "f.txt", "g\n", "unpushed")
    git(repo, "checkout", "-q", "main")
    real = svc._run_git

    def run_git(working_dir, args, *a, **k):
        if args[0] == "rev-list":
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: bad revision")
        return real(working_dir, args, *a, **k)

    monkeypatch.setattr(svc, "_run_git", run_git)
    feature = next(b for b in svc.list_branches(str(repo)) if b["name"] == "feature")
    assert (feature["upstream"], feature["ahead"], feature["behind"]) == (None, 0, 0)


def add_nested_remote(repo, name, url):
    """Configure remote ``name`` as ``git remote add`` would, writing the config
    directly. Newer Git's ``git remote add`` refuses a name nested under an
    existing remote ("team/fork" beside "team": "is a subset of existing
    remote"), but repositories set up by older Git still carry such remotes."""
    git(repo, "config", f"remote.{name}.url", str(url))
    git(repo, "config", f"remote.{name}.fetch", f"+refs/heads/*:refs/remotes/{name}/*")


def test_list_branches_names_each_refs_remote(svc, tmp_path, repo):
    """#1920: a ref from a second remote names that remote, not "origin",
    including a remote whose name holds a slash; no remote's HEAD is listed."""
    make_origin(tmp_path, repo)
    for name in ("upstream", "team/fork"):
        bare = tmp_path / f"{name.replace('/', '-')}.git"
        git(tmp_path, "init", "-q", "--bare", str(bare))
        git(repo, "remote", "add", name, str(bare))
        git(repo, "push", "-q", name, "main:feature")
        git(repo, "fetch", "-q", name)
        git(repo, "remote", "set-head", name, "feature")

    by_name = {b["name"]: b for b in svc.list_branches(str(repo))}

    assert (by_name["upstream/feature"]["remote"], by_name["upstream/feature"]["remote_branch"]) == ("upstream", "feature")
    assert (by_name["team/fork/feature"]["remote"], by_name["team/fork/feature"]["remote_branch"]) == ("team/fork", "feature")
    assert (by_name["origin/main"]["remote"], by_name["origin/main"]["remote_branch"]) == ("origin", "main")
    assert not [n for n in by_name if n.endswith("/HEAD") or n in {"upstream", "team/fork", "origin"}]


def test_list_branches_remote_ref_edge_shapes(svc, tmp_path, repo):
    """#1920 review: the owner comes from the fetch refspecs, not the ref's
    path; a real branch named HEAD stays; a ref two remotes can write is not
    claimed for either; git's "remotes/" disambiguation does not leak through."""
    make_origin(tmp_path, repo)
    git(repo, "push", "-q", "origin", "main:release/HEAD")
    git(repo, "branch", "origin/main")  # a local branch shadowing origin/main's short name
    # "team" fetches everything under refs/remotes/team/*, which overlaps "team/fork".
    for name in ("team", "team/fork"):
        bare = tmp_path / f"{name.replace('/', '-')}.git"
        git(tmp_path, "init", "-q", "--bare", str(bare))
        add_nested_remote(repo, name, bare)
    git(repo, "push", "-q", "team", "main:fork/feature")
    git(repo, "fetch", "-q", "origin")
    git(repo, "fetch", "-q", "team")

    remote_refs = {b["name"]: b for b in svc.list_branches(str(repo)) if b["is_remote"]}

    # git shortens this one to "origin/release"; the worker still names it.
    assert ("origin", "release/HEAD") in {(b["remote"], b["remote_branch"]) for b in remote_refs.values()}
    shadowed = remote_refs["remotes/origin/main"]
    assert (shadowed["remote"], shadowed["remote_branch"]) == ("origin", "main")
    overlap = remote_refs["team/fork/feature"]
    assert (overlap["remote"], overlap["remote_branch"]) == (None, None)


def test_list_branches_remote_refspec_shapes(svc, tmp_path, repo):
    """#1920 review: an exact refspec (``git remote add -t``), a negative one,
    and a wildcard under a fixed prefix each name the right remote and the
    branch as it is called on that remote."""
    src = tmp_path / "src.git"
    git(tmp_path, "init", "-q", "--bare", str(src))
    git(repo, "remote", "add", "seed", str(src))
    for branch in ("release", "releases/1.0", "fork/feature", "feature"):
        git(repo, "push", "-q", "seed", f"main:{branch}")
    git(repo, "remote", "remove", "seed")

    # Exact: only "release", into refs/remotes/solo/fork/release; no "solo" remote.
    git(repo, "remote", "add", "-t", "release", "solo/fork", str(src))
    # Fixed prefix: refs/heads/releases/* lands under refs/remotes/up/releases/*.
    git(repo, "remote", "add", "up", str(src))
    git(repo, "config", "--replace-all", "remote.up.fetch", "+refs/heads/releases/*:refs/remotes/up/releases/*")
    # "wide" would also write refs/remotes/wide/fork/*, but excludes those sources.
    git(repo, "remote", "add", "wide", str(src))
    git(repo, "config", "--add", "remote.wide.fetch", "^refs/heads/fork/*")
    add_nested_remote(repo, "wide/fork", src)
    for remote in ("solo/fork", "up", "wide", "wide/fork"):
        git(repo, "fetch", "-q", remote)

    owner = {b["name"]: (b["remote"], b["remote_branch"]) for b in svc.list_branches(str(repo)) if b["is_remote"]}

    assert owner["solo/fork/release"] == ("solo/fork", "release")
    assert owner["up/releases/1.0"] == ("up", "releases/1.0")
    assert owner["wide/fork/feature"] == ("wide/fork", "feature")
    assert owner["wide/feature"] == ("wide", "feature")


def test_list_branches_remote_refspec_empty_capture_and_ambiguous_source(svc, tmp_path, repo):
    """#1920 review: ``*`` may match nothing (git fetches "release" through
    refs/heads/release*), and a ref one remote could source two ways keeps
    that remote while its branch stays unnamed."""
    src = tmp_path / "src.git"
    git(tmp_path, "init", "-q", "--bare", str(src))
    git(repo, "remote", "add", "seed", str(src))
    # No branch "pr/7": git refuses a fetch that writes one ref from two sources.
    for ref in ("refs/heads/release", "refs/pull/7/head"):
        git(repo, "push", "-q", "seed", f"main:{ref}")
    git(repo, "remote", "remove", "seed")

    git(repo, "remote", "add", "up", str(src))
    git(repo, "config", "--replace-all", "remote.up.fetch", "+refs/heads/release*:refs/remotes/up/release*")
    git(repo, "remote", "add", "origin", str(src))
    git(repo, "config", "--add", "remote.origin.fetch", "+refs/pull/7/head:refs/remotes/origin/pr/7")
    for remote in ("up", "origin"):
        git(repo, "fetch", "-q", remote)

    owner = {b["name"]: (b["remote"], b["remote_branch"]) for b in svc.list_branches(str(repo)) if b["is_remote"]}

    assert owner["up/release"] == ("up", "release")
    assert owner["origin/pr/7"] == ("origin", None)


@pytest.mark.parametrize("name", [
    "refs/heads/main", "main", "refs/heads/feature/x-1", "refs/pull/7/head",
])
def test_plausible_ref_accepts_valid_names(name):
    assert GitService._plausible_ref(name)


def test_commit_graph_refs_filter_and_limit(svc, repo):
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "v1")
    git(repo, "checkout", "-q", "-b", "side")
    side = commit_file(repo, "s.txt", "s\n", "side commit")
    git(repo, "checkout", "-q", "main")
    head = commit_file(repo, "m.txt", "m\n", "main commit\n\nbody text")

    graph = svc.get_commit_graph(str(repo))
    by_sha = {c["sha"]: c for c in graph}

    assert set(by_sha) == {first, side, head}
    assert "HEAD -> main" in by_sha[head]["refs"]
    assert "tag: v1" in by_sha[first]["refs"]
    assert by_sha[side]["refs"] == ["side"]
    assert by_sha[head]["message"] == "main commit"
    assert by_sha[head]["parents"] == [first]
    assert by_sha[head]["short_sha"] == head[:7]
    assert by_sha[head]["author_email"] == "author@example.invalid"
    assert by_sha[head]["timestamp"][:4].isdigit()

    only_side = svc.get_commit_graph(str(repo), branch="side")
    assert [c["sha"] for c in only_side] == [side, first]
    assert len(svc.get_commit_graph(str(repo), limit=1)) == 1
    assert svc.get_commit_graph(str(repo), branch="no-such-branch") == []


def test_branch_log_lists_commits_since_base(svc, repo):
    git(repo, "checkout", "-q", "-b", "feat")
    c1 = commit_file(repo, "f.txt", "1\n", "feat one")
    c2 = commit_file(repo, "f.txt", "2\n", "feat two")

    log, diff = svc.get_branch_log(str(repo), "main")

    assert log.splitlines() == [f"{c2[:7]} feat two", f"{c1[:7]} feat one"]
    assert "f.txt" in diff
    assert svc.get_branch_log(str(repo), "does-not-exist")[0] == ""


def test_default_branch_resolution(svc, tmp_path):
    with_origin = init_repo(tmp_path / "o")
    make_origin(tmp_path, with_origin)
    master_only = init_repo(tmp_path / "m", branch="master")
    neither = init_repo(tmp_path / "n", branch="trunk")

    assert svc.get_default_branch(str(with_origin)) == "main"
    assert svc.get_default_branch(str(master_only)) == "master"
    assert svc.get_default_branch(str(neither)) == "main"
    assert svc.get_remote_url(str(master_only)) is None
    assert svc.get_remote_url(str(with_origin)).endswith("origin.git")


# =============================================================================
# Native -> CLI fallback
# =============================================================================
