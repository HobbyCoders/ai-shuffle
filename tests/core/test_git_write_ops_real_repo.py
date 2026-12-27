"""GitService write operations against real temporary repositories.

Branch create/delete/checkout, stash, commit, pull, push, discard and the
worktree mixin run the real git CLI in repositories under ``tmp_path``. Remotes
are local bare repositories or a localhost HTTP endpoint that demands
credentials, so nothing touches the network.
"""

import os
import subprocess

import pytest

from app.core import git_commit_ops
from app.core.git_cache import _git_cache
from app.core.git_commit_ops import StashRefused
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


@pytest.fixture
def svc(monkeypatch, tmp_path):
    hermetic_git_env(monkeypatch, tmp_path)
    _git_cache.invalidate_prefix("")
    return GitService()


@pytest.fixture
def repo(tmp_path, svc):
    return init_repo(tmp_path / "repo", {"a.txt": "a\n", "src/app.py": "print(1)\n"})


def _branches(repo):
    return set(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").split())


# =============================================================================
# Branches and checkout
# =============================================================================


def test_create_branch_at_start_point(svc, repo):
    first = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "b.txt", "b\n", "second")

    assert svc.create_branch(str(repo), "from-first", start_point=first) is True
    assert svc.create_branch(str(repo), "from-head") is True

    assert git(repo, "rev-parse", "from-first") == first
    assert git(repo, "rev-parse", "from-head") == git(repo, "rev-parse", "HEAD")


def test_create_branch_rejects_duplicates_bad_start_and_option_names(svc, repo):
    assert svc.create_branch(str(repo), "dup") is True
    assert svc.create_branch(str(repo), "dup") is False
    assert svc.create_branch(str(repo), "x", start_point="no-such-ref") is False
    # "--" ends option parsing: a name that looks like a flag is never one.
    assert svc.create_branch(str(repo), "--force") is False
    assert _branches(repo) == {"main", "dup"}


def test_delete_branch_merged_unmerged_and_current(svc, repo):
    git(repo, "branch", "merged")
    git(repo, "checkout", "-q", "-b", "unmerged")
    commit_file(repo, "u.txt", "u\n", "unmerged work")
    git(repo, "checkout", "-q", "main")

    assert svc.delete_branch(str(repo), "merged") is True
    assert svc.delete_branch(str(repo), "unmerged") is False      # -d refuses
    assert "unmerged" in _branches(repo)
    assert svc.delete_branch(str(repo), "unmerged", force=True) is True
    assert svc.delete_branch(str(repo), "main", force=True) is False  # checked out
    assert svc.delete_branch(str(repo), "ghost") is False
    assert _branches(repo) == {"main"}


def test_checkout_branch_commit_missing_and_dash_prefixed_ref(svc, repo):
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "other")

    assert svc.checkout(str(repo), "other") is True
    assert svc.get_current_branch(str(repo)) == "other"
    assert svc.checkout(str(repo), first) is True
    assert svc.get_status(str(repo))["is_detached"] is True
    assert svc.checkout(str(repo), "missing") is False
    # A ref starting with "-" is looked up as refs/heads/<ref>, never parsed
    # as an option (``--orphan=x`` would otherwise create an orphan branch).
    assert svc.checkout(str(repo), "--orphan=evil") is False
    assert "evil" not in _branches(repo)


def test_checkout_invalidates_cached_status(svc, repo):
    git(repo, "branch", "other")
    assert svc.get_status(str(repo))["current_branch"] == "main"
    assert svc.checkout(str(repo), "other") is True
    assert svc.get_status(str(repo))["current_branch"] == "other"


# =============================================================================
# Stash, stage, commit
# =============================================================================


def test_stash_push_and_pop(svc, repo):
    assert svc.stash_push(str(repo)) is False               # nothing to stash
    write(repo / "a.txt", "dirty\n")
    assert svc.stash_push(str(repo), "mine") is True
    assert (repo / "a.txt").read_text() == "a\n"
    assert "mine" in git(repo, "stash", "list")
    assert svc.stash_pop(str(repo)) == (True, None)
    assert (repo / "a.txt").read_text() == "dirty\n"
    ok, err = svc.stash_pop(str(repo))
    assert ok is False and err


def test_stage_unstage_and_commit(svc, repo):
    write(repo / "a.txt", "changed\n")
    write(repo / "new.txt", "n\n")

    assert svc.stage_files(str(repo), ["a.txt", "new.txt"]) is True
    assert {s["file"] for s in svc.get_status(str(repo))["staged"]} == {"a.txt", "new.txt"}
    assert svc.unstage_files(str(repo), ["new.txt"]) is True
    status = svc.get_status(str(repo))
    assert [s["file"] for s in status["staged"]] == ["a.txt"]
    assert status["untracked"] == ["new.txt"]
    assert svc.stage_files(str(repo), ["does-not-exist.txt"]) is False

    ok, sha = svc.commit(str(repo), "Change a")
    assert ok is True and sha == git(repo, "rev-parse", "HEAD")[:12]
    assert git(repo, "log", "-1", "--format=%s") == "Change a"
    ok, err = svc.commit(str(repo), "nothing staged")
    assert ok is False and err


# =============================================================================
# Discard (untracked deletion must stay inside the checkout)
# =============================================================================


def test_discard_modified_staged_and_untracked(svc, repo):
    write(repo / "a.txt", "modified\n")
    write(repo / "src/app.py", "staged\n")
    git(repo, "add", "src/app.py")
    write(repo / "junk.txt", "j\n")
    write(repo / "junkdir/x.txt", "x\n")

    # The UI passes back the paths status reported (the CLI lists an untracked
    # directory as "junkdir/", libgit2 lists the files inside it).
    untracked = svc.get_status(str(repo))["untracked"]
    assert set(untracked) in ({"junk.txt", "junkdir/"}, {"junk.txt", "junkdir/x.txt"})

    ok, failed, _ = svc.discard_changes(str(repo), ["a.txt", "src/app.py", *untracked])

    assert (ok, failed) == (True, [])
    assert (repo / "a.txt").read_text() == "a\n"
    assert (repo / "src/app.py").read_text() == "print(1)\n"
    assert not (repo / "junk.txt").exists() and not (repo / "junkdir/x.txt").exists()
    assert svc.get_status(str(repo))["is_clean"] is True


def _assert_discard_cannot_escape(svc, repo, tmp_path):
    """Client-supplied 'untracked' entries never delete the checkout, its .git,
    anything outside it, or the target of an untracked symlink."""
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n")
    from app.core.checkout_manager import _link_directory
    _link_directory(repo / "src", repo / "src-link")  # untracked directory link
    victims = [".", ".git", ".git/config", "../outside.txt", str(outside), "src-link"]

    ok, failed, _ = svc.discard_changes(
        str(repo), victims, {v: "untracked" for v in victims}
    )

    assert repo.is_dir() and (repo / ".git" / "config").is_file()
    assert git(repo, "rev-parse", "--is-inside-work-tree") == "true"
    assert outside.read_text() == "keep\n"
    assert (repo / "src" / "app.py").read_text() == "print(1)\n"
    assert not os.path.lexists(repo / "src-link")         # the link itself is gone
    assert ok is False
    assert set(failed) == {".", ".git", ".git/config", "../outside.txt", str(outside)}


def test_discard_refuses_checkout_root_git_dir_and_outside_paths(svc, repo, tmp_path):
    _assert_discard_cannot_escape(svc, repo, tmp_path)


@pytest.mark.parametrize(
    "alias",
    ["GIT~1", "git~1/config", ".git::$INDEX_ALLOCATION", ".git:x/config", ".git.", ".GIT . ."],
)
def test_discard_target_refuses_ntfs_spellings_of_git_dir(tmp_path, alias):
    """NTFS reads each of these as .git (8.3 short name, alternate data stream,
    trailing dots and spaces); git's is_ntfs_dotgit refuses the same set."""
    root = str(tmp_path)
    assert git_commit_ops._untracked_discard_target(root, root, alias) is None


@pytest.mark.parametrize(
    "alias",
    [".g\u200cit/objects", ".G\u200dIT", "\u200e.git/config", ".git\ufeff", ".gi\u206at/HEAD",
     "\u202a.Git\u202e"],
)
def test_discard_target_refuses_hfs_spellings_of_git_dir(tmp_path, alias):
    """R8-15: HFS+ drops these code points and folds case when it compares
    names, so each one opens .git there; realpath does not fold them, and
    samefile only checked the whole target (``.g\u200cit/objects``)."""
    root = str(tmp_path)
    assert git_commit_ops._untracked_discard_target(root, root, alias) is None


def test_hfs_dotgit_check_folds_case_and_drops_only_hfs_ignorables():
    assert git_commit_ops._is_hfs_dotgit(".GIT")
    assert git_commit_ops._is_hfs_dotgit(".g\u200bit") is False  # ZWSP is not ignorable on HFS+
    assert git_commit_ops._is_hfs_dotgit("\ufeff.git")


def test_discard_refuses_an_alias_that_resolves_to_the_git_dir(svc, repo, monkeypatch):
    """The .git guard compares resolved identity, not spelling: an untracked
    entry whose real path is the repository's .git (as GetFinalPathNameByHandle
    expands an NTFS short name) is never deleted."""
    alias = repo / "ALIAS"
    write(alias / "HEAD", "keep\n")
    real = os.path.realpath

    def ntfs_realpath(path, *args, **kwargs):
        if os.path.normpath(os.fspath(path)) == str(alias):
            return str(repo / ".git")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", ntfs_realpath)
    ok, failed, _ = svc.discard_changes(str(repo), ["ALIAS"], {"ALIAS": "untracked"})

    assert (ok, failed) == (False, ["ALIAS"])
    assert (alias / "HEAD").read_text() == "keep\n"


def test_discard_removes_an_untracked_junction_as_a_link(svc, repo, monkeypatch):
    """A Windows junction is not islink(); it is removed like a link rather than
    handed to rmtree (which refuses junctions on Python 3.12+)."""
    import shutil

    junction = repo / "junc"
    junction.mkdir()
    rmtree_calls = []

    def refusing_rmtree(path, *args, **kwargs):
        rmtree_calls.append(path)
        raise OSError("Cannot call rmtree on a symbolic link")

    monkeypatch.setattr(
        os.path, "isjunction", lambda p: os.fspath(p) == str(junction), raising=False
    )
    monkeypatch.setattr(shutil, "rmtree", refusing_rmtree)
    ok, failed, _ = svc.discard_changes(str(repo), ["junc"], {"junc": "untracked"})

    assert (ok, failed) == (True, [])
    assert rmtree_calls == []
    assert not os.path.lexists(junction)


def _linked_worktree(repo, rel, name="child"):
    git(repo, "worktree", "add", "-q", "-b", name, rel)
    write(repo / rel / "unsaved.txt", "unsaved\n")
    return repo / rel


def test_discard_keeps_chat_checkouts_under_a_new_fluid_entry(svc, repo):
    """#2437: Git lists `.fluid/` as one new entry; the ignored checkouts in it
    were deleted with the new skill, unsaved work included."""
    write(repo / ".git/info/exclude", ".fluid/worktrees/\n")
    child = _linked_worktree(repo, ".fluid/worktrees/child")
    write(repo / ".fluid/skills/demo/SKILL.md", "demo\n")
    assert svc.get_status(str(repo))["untracked"] == [".fluid/"]

    assert svc.discard_changes(str(repo), [".fluid/"]) == (True, [], {})

    assert (child / "unsaved.txt").read_text() == "unsaved\n"
    assert git(child, "status", "--porcelain") == "?? unsaved.txt"
    assert not (repo / ".fluid/skills").exists()
    assert svc.get_status(str(repo))["is_clean"] is True


def _nested_worktree(repo):
    _linked_worktree(repo, "new/child")


def _nested_clone(repo):
    init_repo(repo / "new/child", {"unsaved.txt": "unsaved\n"})


def _nested_worktree_with_lost_registration(repo):
    """Git no longer sees a checkout here and lists its files as ordinary new ones."""
    import shutil
    _nested_worktree(repo)
    shutil.rmtree(repo / ".git/worktrees/child")


@pytest.mark.parametrize(
    "nest", [_nested_worktree, _nested_clone, _nested_worktree_with_lost_registration])
@pytest.mark.parametrize("entry", ["new/", "new/child/", "new/child", "new/child/unsaved.txt"])
def test_discard_never_deletes_another_checkout(svc, repo, nest, entry):
    nest(repo)
    write(repo / "new/note.txt", "n\n")
    write(repo / "loose.txt", "l\n")

    ok, failed, reasons = svc.discard_changes(
        str(repo), [entry, "loose.txt"], {entry: "untracked", "loose.txt": "untracked"})

    assert (ok, failed) == (False, [entry])
    assert reasons == {
        entry: "new/child is a separate Git checkout, so its files were not touched."}
    assert (repo / "new/child/unsaved.txt").read_text() == "unsaved\n"
    assert (repo / "new/child/.git").exists()
    assert not (repo / "loose.txt").exists()
    assert (repo / "new/note.txt").exists() is (entry != "new/")


def test_discard_of_a_folder_keeps_ignored_files_and_removes_empty_folders(svc, repo):
    write(repo / ".git/info/exclude", "*.env\n")
    write(repo / "new/a/b.txt", "b\n")
    write(repo / "new/keep/.env", "secret\n")
    write(repo / "[ab]/x.txt", "x\n")   # a name that is also a glob for "a/"
    write(repo / "a/x.txt", "x\n")
    write(repo / "gone/x.txt", "x\n")
    (repo / "gone/empty/deeper").mkdir(parents=True)

    entries = ["new/", "[ab]/", "gone/"]
    result = svc.discard_changes(str(repo), entries, dict.fromkeys(entries, "untracked"))

    assert result == (True, [], {})
    assert (repo / "new/keep/.env").read_text() == "secret\n"
    assert not (repo / "new/a").exists()
    assert not (repo / "[ab]").exists() and (repo / "a/x.txt").exists()
    assert not (repo / "gone").exists()

    ok, failed, reasons = svc.discard_changes(str(repo), ["new"], {"new": "untracked"})
    assert (ok, failed) == (False, ["new"])  # only the ignored file is left
    assert reasons["new"] == "new has no new files, only ones Git ignores or tracks."
    assert (repo / "new/keep/.env").exists()


def test_discard_of_a_folder_deletes_nothing_when_git_cannot_list_it(svc, repo, monkeypatch):
    write(repo / "new/a.txt", "a\n")
    run = svc._run_git

    def failing(working_dir, args, **kwargs):
        if "ls-files" in args:
            raise subprocess.TimeoutExpired("git", 30)
        return run(working_dir, args, **kwargs)

    monkeypatch.setattr(svc, "_run_git", failing)
    ok, failed, reasons = svc.discard_changes(str(repo), ["new/"], {"new/": "untracked"})

    assert (ok, failed) == (False, ["new/"])
    assert "could not list" in reasons["new/"]
    assert (repo / "new/a.txt").exists()


def test_discard_of_a_folder_removes_a_link_in_it_and_never_its_target(svc, repo, tmp_path):
    from app.core.checkout_manager import _link_directory
    outside = init_repo(tmp_path / "outside", {"keep.txt": "keep\n"})
    write(repo / "new/a.txt", "a\n")
    _link_directory(outside, repo / "new/link")

    assert svc.discard_changes(str(repo), ["new/"], {"new/": "untracked"}) == (True, [], {})

    assert not (repo / "new").exists()
    assert (outside / "keep.txt").read_text() == "keep\n" and (outside / ".git").is_dir()


@pytest.mark.parametrize("ignore_file", ["untracked", "modified"])
def test_discard_deletes_only_what_was_new_before_the_request(svc, repo, ignore_file):
    """Discarding .gitignore in the same request changes what Git ignores."""
    if ignore_file == "modified":
        commit_file(repo, ".gitignore", "", "no rules yet")
    write(repo / ".gitignore", "*.env\n")
    write(repo / "new/note.txt", "n\n")
    write(repo / "new/secret.env", "secret\n")

    result = svc.discard_changes(
        str(repo), [".gitignore", "new/"], {".gitignore": ignore_file, "new/": "untracked"})

    assert result == (True, [], {})
    assert (repo / "new/secret.env").read_text() == "secret\n"
    assert not (repo / "new/note.txt").exists()


def test_discard_restores_a_file_that_also_sat_in_a_discarded_folder(svc, repo):
    git(repo, "rm", "-q", "--cached", "src/app.py")
    assert svc.get_status(str(repo))["untracked"] == ["src/"]

    result = svc.discard_changes(
        str(repo), ["src/app.py", "src/"], {"src/app.py": "staged", "src/": "untracked"})

    assert result == (True, [], {})
    assert (repo / "src/app.py").read_text() == "print(1)\n"
    assert svc.get_status(str(repo))["is_clean"] is True


def test_a_failed_restore_leaves_the_file_a_discarded_folder_also_held(svc, repo):
    git(repo, "rm", "-q", "--cached", "src/app.py")
    write(repo / "src/app.py", "edited\n")
    write(repo / "src/new.txt", "n\n")
    write(repo / "added.txt", "added\n")
    git(repo, "add", "added.txt")  # not in HEAD, so Git rejects the whole restore
    rows = {"src/app.py": "staged", "added.txt": "staged", "src/": "untracked"}

    ok, failed, _ = svc.discard_changes(str(repo), list(rows), rows)

    assert (ok, failed) == (False, ["src/app.py", "added.txt"])
    assert (repo / "src/app.py").read_text() == "edited\n"
    assert not (repo / "src/new.txt").exists()


@pytest.mark.parametrize("entry", ["new/", "new/name\ufffd"])
def test_discard_never_deletes_a_name_it_could_not_read(svc, repo, entry):
    """A name that is not UTF-8 decodes to the name of another, ignored file."""
    if not non_utf8_name_supported(repo):
        pytest.skip("the filesystem takes only valid names")
    write(repo / ".git/info/exclude", "name\ufffd\n")
    write(repo / "new/name\ufffd", "ignored\n")
    raw = os.path.join(os.fsencode(repo), b"new", b"name\xff")
    with open(raw, "wb") as handle:
        handle.write(b"listed\n")

    ok, failed, reasons = svc.discard_changes(str(repo), [entry], {entry: "untracked"})

    assert (ok, failed) == (False, [entry])
    assert "could not be read" in reasons[entry]
    assert (repo / "new/name\ufffd").read_text() == "ignored\n"
    assert os.path.exists(raw)


@pytest.mark.parametrize("category", ["untracked", "modified", "staged"])
def test_discard_refuses_a_row_below_a_link(svc, repo, tmp_path, category):
    from app.core.checkout_manager import _link_directory
    outside = tmp_path / "outside"
    write(outside / "app.py", "outside\n")
    _link_directory(repo / "src", repo / "src-link")
    _link_directory(outside, repo / "out-link")
    rows = ["src-link/app.py", "out-link/app.py"]

    ok, failed, reasons = svc.discard_changes(str(repo), rows, dict.fromkeys(rows, category))

    assert (ok, failed) == (False, rows)
    assert reasons["src-link/app.py"] == "src-link is a link, so nothing below it was touched."
    assert (repo / "src/app.py").read_text() == "print(1)\n"
    assert (outside / "app.py").read_text() == "outside\n"
    assert os.path.lexists(repo / "src-link")

    # The link as the entry is removed itself.
    links = ["src-link", "out-link"]
    assert svc.discard_changes(
        str(repo), links, dict.fromkeys(links, "untracked")) == (True, [], {})
    assert not os.path.lexists(repo / "src-link")
    assert (repo / "src/app.py").exists() and (outside / "app.py").exists()


@pytest.mark.parametrize("category", ["modified", "staged"])
def test_restoring_a_file_a_link_replaced_keeps_what_the_link_leads_to(
    svc, repo, tmp_path, category
):
    """Git replaces a symlink, but takes a Windows junction for a folder in the
    file's place and clears it, through to the files it leads to."""
    from app.core.checkout_manager import _link_directory
    outside = tmp_path / "outside"
    write(outside / "unsaved.txt", "unsaved\n")
    (repo / "a.txt").unlink()
    if category == "staged":
        git(repo, "rm", "-q", "--cached", "a.txt")
    _link_directory(outside, repo / "a.txt")
    before = git(repo, "diff", "--cached", "--name-status")

    ok, failed, reasons = svc.discard_changes(str(repo), ["a.txt"], {"a.txt": category})
    print("result:", ok, failed, reasons, git(repo, "status", "--porcelain"))

    assert (outside / "unsaved.txt").read_text() == "unsaved\n"
    if os.name == "nt":
        assert (ok, failed) == (False, ["a.txt"])
        assert "is a junction" in reasons["a.txt"]
        assert os.path.lexists(repo / "a.txt")
        assert git(repo, "diff", "--cached", "--name-status") == before
    else:
        assert (ok, failed, reasons) == (True, [], {})
        assert (repo / "a.txt").read_text() == "a\n" and not (repo / "a.txt").is_symlink()


def test_discarding_every_expanded_row_never_reaches_through_a_link(svc, repo, tmp_path):
    """On Windows the link is a real junction, which Git can list through."""
    from app.core.checkout_manager import _link_directory
    outside = tmp_path / "outside"
    write(outside / "keep.txt", "keep\n")
    write(repo / "new/a.txt", "a\n")
    _link_directory(outside, repo / "new/link")
    rows = svc.expand_untracked_dirs(str(repo), svc.get_status(str(repo))["untracked"])

    svc.discard_changes(str(repo), rows, dict.fromkeys(rows, "untracked"))
    assert not (repo / "new/a.txt").exists()
    assert (outside / "keep.txt").read_text() == "keep\n"

    write(repo / "new/a.txt", "a\n")
    svc.discard_changes(str(repo), ["new/"], {"new/": "untracked"})
    assert not (repo / "new/a.txt").exists()
    assert (outside / "keep.txt").read_text() == "keep\n"


def test_discarding_a_staged_file_leaves_other_staged_files_staged(svc, repo):
    for name in ("[ab].txt", "b.txt"):
        commit_file(repo, name, "old\n", name)
        write(repo / name, "new\n")
    write(repo / "a.txt", "new\n")
    git(repo, "add", "-A")

    assert svc.discard_changes(
        str(repo), ["[ab].txt"], {"[ab].txt": "staged"}) == (True, [], {})

    assert git(repo, "diff", "--cached", "--name-only").split() == ["a.txt", "b.txt"]
    assert (repo / "[ab].txt").read_text() == "old\n"


def test_discard_keeps_a_folder_whose_git_marker_is_empty(svc, repo):
    write(repo / "new/note.txt", "n\n")
    (repo / "new/child/.git").mkdir(parents=True)

    svc.discard_changes(str(repo), ["new/"], {"new/": "untracked"})

    assert not (repo / "new/note.txt").exists()
    assert (repo / "new/child/.git").is_dir()


def test_discard_stops_at_a_junction_git_listed_through(svc, repo, monkeypatch):
    """Git for Windows can list files through a junction; those are not ours."""
    junction = repo / "new" / "junc"
    write(junction / "keep.txt", "keep\n")
    removed = []
    monkeypatch.setattr(
        os.path, "isjunction", lambda p: os.fspath(p) == str(junction), raising=False)
    monkeypatch.setattr(git_commit_ops, "_remove_link", removed.append)

    svc.discard_changes(str(repo), ["new/"], {"new/": "untracked"})

    assert removed == [str(junction)]
    assert (junction / "keep.txt").read_text() == "keep\n"


@pytest.mark.parametrize("category", ["modified", "staged"])
def test_restoring_a_tracked_path_never_touches_a_checkout_in_its_place(svc, repo, category):
    """`git checkout -- <file>` writes through a checkout that occupies the
    folder, and deletes one that took the file's own place."""
    import shutil
    shutil.rmtree(repo / "src")
    (repo / "a.txt").unlink()
    if category == "staged":
        git(repo, "add", "-A")
    folder = _linked_worktree(repo, "src", "one")
    write(folder / "app.py", "other checkout\n")
    in_place = _linked_worktree(repo, "a.txt", "two")
    before = git(repo, "diff", "--cached", "--name-status")

    ok, failed, reasons = svc.discard_changes(
        str(repo), ["src/app.py", "a.txt"], {"src/app.py": category, "a.txt": category})

    assert (ok, failed) == (False, ["src/app.py", "a.txt"])
    assert reasons["src/app.py"].startswith("src is a separate Git checkout")
    assert reasons["a.txt"].startswith("a.txt is a separate Git checkout")
    assert (folder / "app.py").read_text() == "other checkout\n"
    assert (in_place / "unsaved.txt").read_text() == "unsaved\n"
    assert git(repo, "diff", "--cached", "--name-status") == before


def test_discard_still_handles_a_submodule_entry(svc, repo):
    sub = init_repo(repo / "sub", {"f.txt": "1\n"})
    git(repo, "add", "sub")
    git(repo, "commit", "-q", "-m", "add sub")
    pinned = git(repo, "rev-parse", "HEAD:sub")
    commit_file(sub, "f.txt", "2\n", "move")
    git(repo, "add", "sub")

    assert svc.discard_changes(str(repo), ["sub"], {"sub": "staged"}) == (True, [], {})
    assert git(repo, "rev-parse", ":sub") == pinned          # the staged move is undone
    assert svc.discard_changes(str(repo), ["sub"], {"sub": "modified"}) == (True, [], {})
    assert (sub / "f.txt").read_text() == "2\n"


# =============================================================================
# Pull / push / fetch
# =============================================================================


@pytest.fixture
def remote_pair(tmp_path, repo):
    bare = make_origin(tmp_path, repo)
    other = clone(tmp_path, bare, "other")
    return bare, other


def test_pull_on_detached_head_is_refused(svc, repo):
    git(repo, "checkout", "-q", "--detach")
    assert svc.pull(str(repo)) == (False, "Cannot pull: HEAD is detached", [], None)


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_fast_forward_and_rebase(svc, repo, remote_pair, strategy):
    _, other = remote_pair
    commit_file(other, "remote.txt", "r\n", "remote work")
    git(other, "push", "-q", "origin", "main")
    if strategy == "rebase":
        commit_file(repo, "local.txt", "l\n", "local work")

    ok, err, conflicts, target = svc.pull(str(repo), strategy=strategy)

    assert (ok, err, conflicts) == (True, None, [])
    assert (repo / "remote.txt").read_text() == "r\n"
    if strategy == "rebase":
        assert git(repo, "log", "-1", "--format=%s") == "local work"
        assert git(repo, "rev-list", "--count", "HEAD") == "3"


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_conflict_is_aborted_and_reported(svc, repo, remote_pair, strategy, caplog):
    _, other = remote_pair
    commit_file(other, "a.txt", "theirs\n", "remote edit")
    git(other, "push", "-q", "origin", "main")
    commit_file(repo, "a.txt", "ours\n", "local edit")
    before = git(repo, "rev-parse", "HEAD")

    with caplog.at_level("WARNING", logger="app.core.git_commit_ops"):
        ok, err, conflicts, target = svc.pull(str(repo), strategy=strategy)

    assert (ok, err, conflicts, target) == (
        False,
        "Pull from origin/main was stopped due to conflicts in a.txt. Nothing was changed.",
        ["a.txt"], "origin/main",
    )
    assert err in caplog.text
    assert not (repo / ".git" / "rebase-merge").exists()
    assert not (repo / ".git" / "rebase-apply").exists()
    assert git(repo, "rev-parse", "HEAD") == before
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert git(repo, "status", "--porcelain") == ""


@pytest.fixture
def two_remotes(svc, repo, remote_pair, tmp_path):
    _, origin_writer = remote_pair
    other_bare = tmp_path / "tracked.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(other_bare))
    git(repo, "remote", "add", "other", str(other_bare))
    git(repo, "fetch", "other")
    git(repo, "branch", "--set-upstream-to=other/main")
    other_writer = clone(tmp_path, other_bare, "tracked-writer")
    other_head = commit_file(other_writer, "other-only.txt", "tracked\n", "tracked change")
    git(other_writer, "push", "-q", "origin", "main")
    origin_head = commit_file(origin_writer, "origin-only.txt", "origin\n", "origin change")
    git(origin_writer, "push", "-q", "origin", "main")
    return origin_head, other_head


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
@pytest.mark.parametrize("renamed", [False, True])
def test_pull_uses_tracked_upstream(svc, repo, two_remotes, strategy, renamed):
    _, other_head = two_remotes
    remote = "other"
    if renamed:
        git(repo, "branch", "-m", "work/topic")
        git(repo, "remote", "rename", "other", "team/other")
        remote = "team/other"

    ok, err, conflicts, target = svc.pull(str(repo), strategy=strategy)

    assert (ok, err, conflicts, target) == (True, None, [], f"{remote}/main")
    assert git(repo, "rev-parse", "HEAD") == other_head
    assert (repo / "other-only.txt").read_text() == "tracked\n"
    assert not (repo / "origin-only.txt").exists()


def test_pull_fetches_missing_tracked_upstream_instead_of_falling_back(svc, repo, two_remotes):
    _, other_head = two_remotes
    git(repo, "update-ref", "-d", "refs/remotes/other/main")

    assert svc.pull(str(repo)) == (True, None, [], "other/main")
    assert git(repo, "rev-parse", "HEAD") == other_head


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_explicit_remote_overrides_upstream(svc, repo, two_remotes, strategy):
    origin_head, _ = two_remotes

    ok, err, conflicts, target = svc.pull(str(repo), remote="origin", strategy=strategy)

    assert (ok, err, conflicts, target) == (True, None, [], "origin/main")
    assert git(repo, "rev-parse", "HEAD") == origin_head
    assert not (repo / "other-only.txt").exists()


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_unrelated_history_is_refused(svc, repo, tmp_path, strategy):
    unrelated = init_repo(tmp_path / "unrelated", {"unrelated.txt": "different root\n"})
    bare = make_origin(tmp_path, unrelated)
    git(repo, "remote", "add", "origin", str(bare))  # no upstream configured
    before = git(repo, "rev-parse", "HEAD")
    write(repo / "a.txt", "local edits\n")
    before_status = git(repo, "status", "--porcelain")

    ok, err, conflicts, target = svc.pull(str(repo), strategy=strategy, auto_stash=True)

    assert (ok, err, conflicts, target) == (
        False,
        "Pull stopped: this branch and origin/main share no history (the remote may have changed). Nothing was changed.",
        [], "origin/main",
    )
    assert git(repo, "rev-parse", "HEAD") == before
    assert git(repo, "status", "--porcelain") == before_status
    assert (repo / "a.txt").read_text() == "local edits\n"
    assert git(repo, "stash", "list") == ""
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert not (repo / ".git" / "rebase-merge").exists()
    assert not (repo / ".git" / "rebase-apply").exists()


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_shallow_fork_requests_more_history(svc, tmp_path, strategy):
    source = init_repo(tmp_path / "deep-source")
    git(source, "branch", "topic")
    commit_file(source, "main.txt", "main work\n", "main work")
    git(source, "checkout", "-q", "topic")
    commit_file(source, "topic.txt", "topic work\n", "topic work")
    git(source, "checkout", "-q", "main")
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", "--no-single-branch", source.as_uri(), str(shallow))
    git(shallow, "config", "branch.main.merge", "refs/heads/topic")
    assert git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    before = git(shallow, "rev-parse", "HEAD")

    ok, err, conflicts, target = svc.pull(str(shallow), strategy=strategy)

    assert (ok, conflicts, target) == (False, [], "origin/topic")
    assert err == "Pull stopped: the shared history with origin/topic isn't in this shallow clone. Run `git fetch --unshallow` (or `--deepen`). Nothing was changed."
    assert "share no history" not in err
    assert git(shallow, "rev-parse", "HEAD") == before
    assert git(shallow, "status", "--porcelain") == ""


@pytest.mark.parametrize("remote", ["--all", "-v"])
def test_pull_rejects_option_like_remote_before_fetch(svc, repo, remote, monkeypatch):
    def unexpected_fetch(*args):
        pytest.fail("invalid remote must never reach fetch")
    monkeypatch.setattr(svc, "fetch", unexpected_fetch)
    before = git(repo, "rev-parse", "HEAD")

    assert svc.pull(str(repo), remote=remote) == (False, f"Invalid remote name: {remote}", [], None)
    assert git(repo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_terminates_options_before_integration_refs(svc, repo, remote_pair, strategy, monkeypatch):
    _, other = remote_pair
    commit_file(other, "new.txt", "new\n", "remote work")
    git(other, "push", "-q", "origin", "main")
    run_git = svc._run_git
    calls = []

    def record_run(working_dir, args, **kwargs):
        calls.append(args)
        return run_git(working_dir, args, **kwargs)

    monkeypatch.setattr(svc, "_run_git", record_run)
    assert svc.pull(str(repo), strategy=strategy) == (True, None, [], "origin/main")
    assert ["merge-base", "--", "HEAD", "origin/main"] in calls
    assert [strategy, "--", "origin/main"] in calls


@pytest.mark.parametrize("broken_config", ["missing-remote", "unmapped-branch"])
def test_pull_refuses_unresolvable_configured_upstream(svc, repo, two_remotes, broken_config, monkeypatch):
    if broken_config == "missing-remote":
        git(repo, "config", "--remove-section", "remote.other")
    else:
        git(repo, "config", "remote.other.fetch", "+refs/heads/different:refs/remotes/other/different")
    before = git(repo, "rev-parse", "HEAD")

    def unexpected_fetch(*args):
        pytest.fail("a broken upstream must not silently fetch origin")

    monkeypatch.setattr(svc, "fetch", unexpected_fetch)
    ok, err, conflicts, target = svc.pull(str(repo))

    assert (ok, conflicts, target) == (False, [], None)
    assert err == "Pull stopped: the configured upstream for main could not be resolved. Check the remote and fetch refspec configuration. Nothing was changed."
    assert git(repo, "rev-parse", "HEAD") == before
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_pull_abort_failure_preserves_and_names_stash(svc, repo, remote_pair, strategy, monkeypatch):
    _, other = remote_pair
    commit_file(other, "a.txt", "theirs\n", "remote edit")
    git(other, "push", "-q", "origin", "main")
    commit_file(repo, "a.txt", "ours\n", "local edit")
    write(repo / "src/app.py", "local edits\n")
    run_git = svc._run_git

    def fail_abort(working_dir, args, **kwargs):
        if args == [strategy, "--abort"]:
            return subprocess.CompletedProcess(args, 1, "", "simulated abort failure")
        return run_git(working_dir, args, **kwargs)

    monkeypatch.setattr(svc, "_run_git", fail_abort)
    ok, err, conflicts, target = svc.pull(str(repo), strategy=strategy, auto_stash=True)

    assert (ok, conflicts, target) == (False, ["a.txt"], "origin/main")
    assert "could not be aborted" in err
    assert "Your changes are saved in the stash." in err
    assert "Nothing was changed" not in err
    assert "auto-stash before pull" in git(repo, "stash", "list")
    assert git(repo, "show", "stash@{0}:src/app.py") == "local edits"


def test_pull_auto_stash_keeps_local_edits(svc, repo, remote_pair):
    _, other = remote_pair
    commit_file(other, "remote.txt", "r\n", "remote work")
    git(other, "push", "-q", "origin", "main")
    write(repo / "src/app.py", "print(2)\n")

    ok, err, _, target = svc.pull(str(repo), auto_stash=True)

    assert (ok, err) == (True, None)
    assert (repo / "remote.txt").exists()
    assert (repo / "src/app.py").read_text() == "print(2)\n"
    assert git(repo, "stash", "list") == ""


def test_stash_refuses_a_checkout_deeper_in_a_replaced_file(svc, repo):
    """The stash covers the whole repository, also when run from a subfolder."""
    git(repo, "rm", "-q", "a.txt")
    git(repo, "worktree", "add", "-q", "--detach", "a.txt/chat")
    unsaved = write(repo / "a.txt" / "chat" / "unsaved.txt", "work in progress\n")

    with pytest.raises(StashRefused, match="^a.txt is a folder, and restoring it could delete files in it"):
        svc.stash_push(str(repo / "src"))

    assert unsaved.read_text() == "work in progress\n"
    assert git(repo, "stash", "list") == ""


@pytest.mark.skipif(os.name == "nt", reason="Windows file names cannot hold control characters")
@pytest.mark.parametrize("name", ["docs\r", "docs\n"])
def test_stash_refuses_a_name_with_a_line_break(svc, repo, name):
    """A carriage return is read back as a newline, which names another path."""
    commit_file(repo, name, "tracked\n", "odd name")
    git(repo, "rm", "-q", "--", name)
    git(repo, "worktree", "add", "-q", "--detach", str(repo / name))
    unsaved = write(repo / name / "unsaved.txt", "work in progress\n")

    with pytest.raises(StashRefused) as refused:
        svc.stash_push(str(repo))

    assert str(refused.value) == "The name of docs\ufffd could not be read, so nothing was stashed."
    assert unsaved.read_text() == "work in progress\n"
    assert git(repo, "stash", "list") == ""


def test_stash_leaves_a_moved_submodule_to_git(svc, repo):
    init_repo(repo / "sub")
    git(repo, "add", "sub")
    git(repo, "commit", "-q", "-m", "submodule")
    commit_file(repo / "sub", "s.txt", "s\n", "submodule work")
    write(repo / "sub" / "unsaved.txt", "work in progress\n")
    git(repo, "add", "sub")
    write(repo / "a.txt", "local edit\n")

    assert svc.stash_push(str(repo)) is True

    assert (repo / "a.txt").read_text() == "a\n"
    assert (repo / "sub" / "unsaved.txt").read_text() == "work in progress\n"


def test_pull_auto_stash_restored_when_fetch_fails(svc, repo):
    write(repo / "src/app.py", "print(2)\n")

    ok, err, _, target = svc.pull(str(repo), auto_stash=True)

    assert (ok, err) == (False, "Failed to fetch from 'origin'")
    assert (repo / "src/app.py").read_text() == "print(2)\n"
    assert git(repo, "stash", "list") == ""


def test_push_set_upstream_rejection_and_force_with_lease(svc, repo, remote_pair):
    bare, other = remote_pair
    git(repo, "checkout", "-q", "-b", "feature")
    commit_file(repo, "f.txt", "f\n", "feature")

    assert svc.push(str(repo), branch="feature", set_upstream=True) == (True, None)
    assert git(repo, "rev-parse", "--abbrev-ref", "feature@{upstream}") == "origin/feature"
    assert git(bare, "rev-parse", "feature") == git(repo, "rev-parse", "HEAD")

    # Someone else pushes to main: our stale main is rejected, not forced.
    commit_file(other, "o.txt", "o\n", "other")
    git(other, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "main")
    commit_file(repo, "mine.txt", "m\n", "mine")
    ok, err = svc.push(str(repo), branch="main")
    assert ok is False and "rejected" in err

    # After rewriting our own pushed branch, --force-with-lease succeeds.
    git(repo, "checkout", "-q", "feature")
    git(repo, "commit", "-q", "--amend", "-m", "feature (amended)")
    assert svc.push(str(repo), branch="feature")[0] is False
    assert svc.push(str(repo), branch="feature", force=True) == (True, None)


def test_run_git_disables_terminal_prompts(svc, repo, monkeypatch):
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    seen = {}

    def fake_popen(args, **kwargs):
        from unittest.mock import Mock

        seen.clear()
        seen.update(kwargs["env"])
        return Mock(returncode=0)

    monkeypatch.setattr("app.core.git_service.subprocess.Popen", fake_popen)
    svc._run_git(str(repo), ["fetch", "origin"])
    assert seen["GIT_TERMINAL_PROMPT"] == "0"
    svc._run_git(str(repo), ["fetch"], env={"PATH": os.environ["PATH"]})
    assert seen["GIT_TERMINAL_PROMPT"] == "0"
    svc._run_git(str(repo), ["fetch"], env={"GIT_TERMINAL_PROMPT": "1"})
    assert seen["GIT_TERMINAL_PROMPT"] == "1"  # an explicit caller value wins


# =============================================================================
# Worktree mixin
# =============================================================================


def test_worktree_add_list_remove_and_prune(svc, tmp_path, repo):
    wt_new = tmp_path / "wt-new"
    wt_existing = tmp_path / "wt-existing"
    wt_detached = tmp_path / "wt-detached"
    git(repo, "branch", "existing")

    assert svc.add_worktree(str(repo), str(wt_new), "fresh", new_branch=True, base_branch="main") == (True, None)
    assert svc.add_worktree(str(repo), str(wt_existing), "existing") == (True, None)
    git(repo, "worktree", "add", "-q", "--detach", str(wt_detached))
    ok, err = svc.add_worktree(str(repo), str(tmp_path / "again"), "existing")
    assert ok is False and "already" in err

    listed = {os.path.realpath(w["path"]): w for w in svc.list_worktrees(str(repo))}
    main = listed[os.path.realpath(repo)]
    assert main["is_main"] is True and main["branch"] == "main"
    assert listed[os.path.realpath(wt_new)]["branch"] == "fresh"
    assert listed[os.path.realpath(wt_existing)]["is_main"] is False
    detached = listed[os.path.realpath(wt_detached)]
    assert detached["is_detached"] is True and detached["branch"] is None
    assert all(w["is_bare"] is False for w in listed.values())

    write(wt_existing / "dirty.txt", "d\n")
    assert svc.remove_worktree(str(repo), str(wt_existing)) is False     # dirty
    assert svc.remove_worktree(str(repo), str(wt_existing), force=True) is True
    assert not wt_existing.exists()

    import shutil
    shutil.rmtree(wt_new)
    assert svc.prune_worktrees(str(repo)) is True
    remaining = {os.path.realpath(w["path"]) for w in svc.list_worktrees(str(repo))}
    assert os.path.realpath(wt_new) not in remaining
    assert svc.delete_branch(str(repo), "fresh", force=True) is True


def test_add_worktree_prefers_origin_base(svc, tmp_path, repo, remote_pair):
    _, other = remote_pair
    tip = commit_file(other, "remote.txt", "r\n", "only on origin")
    git(other, "push", "-q", "origin", "main")
    local_only = tmp_path / "local-base"
    git(repo, "branch", "local-base-branch")

    assert svc.add_worktree(str(repo), str(tmp_path / "wt"), "feat", new_branch=True, base_branch="main") == (True, None)
    # The fetch-before-branch picks up origin/main's newer tip.
    assert git(tmp_path / "wt", "rev-parse", "HEAD") == tip
    # No origin counterpart -> falls back to the local branch.
    assert svc.add_worktree(
        str(repo), str(local_only), "feat2", new_branch=True, base_branch="local-base-branch"
    ) == (True, None)
    assert git(local_only, "rev-parse", "HEAD") == git(repo, "rev-parse", "local-base-branch")
