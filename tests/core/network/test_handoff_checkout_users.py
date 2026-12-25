"""The hand-off's checkout scan finds every chat that a per-session lookup finds.

A missed chat would let two chats change one folder during a move. The scan
rules most sessions out in bulk, so compare it with the plain loop it replaced
(``one_by_one``) over many random histories.
"""
import random
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import project_resolver
from app.core.config import settings
from app.db import base
from app.db.sessions import list_sessions_for_cleanup
from app.network import control, engine, handoff, runners
from tests.git_repo_helpers import git, hermetic_git_env, init_repo
from tests.shared_fixtures import foreign_keys_off as foreign_keys_off  # autouse fixture

ME, PEER = "me", "peer-install"
PROJECT, PLACEHOLDER, OTHER, STALE = "pv2-project", "pv2-placeholder", "pv2-other", "pv2-gone"
TABLES = ("sessions", "worktrees", "git_repositories", "checkouts", "project_catalog_aliases", "projects", "projects_v2")


def one_by_one(session, project, path, branch):
    """The reference: resolve every session of the project on its own."""
    target = Path(path).resolve() if path else None
    users = []
    for row in list_sessions_for_cleanup(session.get("project_id") or project["id"], project["id"]):
        sid = row.get("id")
        if not sid or sid == session["id"] or control.owner_of(row) is not None:
            continue
        if branch and handoff._bound_branch(row) == branch:
            users.append(sid)
            continue
        if target is None:
            continue
        if not row.get("worktree_id"):
            folder = project_resolver.existing_checkout_path(row)
            if not folder or Path(folder).resolve() != target:
                continue
        cwd = handoff._session_cwd(row)
        if cwd and Path(cwd).resolve() == target:
            users.append(sid)
    return users


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """One workspace: a repository, two branch checkouts and other spellings of them."""
    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "repo", branch="main")
    for branch in ("one", "two"):
        git(repo, "worktree", "add", "-b", branch, str(tmp_path / branch))
    (tmp_path / "repo-link").symlink_to(repo)
    (tmp_path / "one-link").symlink_to(tmp_path / "one")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    (tmp_path / "plain").mkdir()
    monkeypatch.setattr(type(settings), "effective_instance_id", property(lambda self: ME))
    monkeypatch.setattr(type(settings), "effective_workspace_dir", property(lambda self: tmp_path))
    monkeypatch.setattr(engine, "context", lambda **_: SimpleNamespace(device_id="dev-me"))
    monkeypatch.setattr(runners, "device_for_instance", {ME: "dev-me", PEER: "dev-peer"}.get)
    return tmp_path


def spellings(root):
    return {
        "repo": [str(root / "repo"), str(root / "repo-link"), f"{root}/one/../repo", f"{root}/repo/", "repo"],
        "one": [str(root / "one"), str(root / "one-link"), f"{root}/repo/../one", "one"],
        "two": [str(root / "two"), "./two"],
        "none": [str(root / "missing"), "missing", str(root / "loop"), str(root / "plain"), "C:\\work\\repo"],
    }


def history(rng, root):
    """Rows of every table the scan reads, as {table: [row, ...]}."""
    names = spellings(root)
    anywhere = [path for paths in names.values() for path in paths]
    branches = [None, None, "", " ", "one", "two", "three"]
    rows = {table: [] for table in TABLES}
    rows["projects_v2"] = [
        {"id": PROJECT, "origin": "git:example/repo", "name": "repo"},
        {"id": PLACEHOLDER, "origin": "local:late", "name": "repo"},
        {"id": OTHER, "origin": "git:example/other", "name": "other"},
    ]
    for legacy, link in (("late", rng.choice([None, "git:example/repo"])), ("alias", "git:example/repo"),
                         ("unseeded", None)):
        if rng.random() < 0.8:  # a base folder registered here, elsewhere or by nobody
            rows["projects"].append({"id": legacy, "name": legacy, "path": rng.choice(anywhere),
                                     "link_group_id": link, "instance_id": rng.choice([ME, ME, "", None, PEER])})
    if rng.random() < 0.5:
        rows["project_catalog_aliases"].append({
            "original_id": PLACEHOLDER, "legacy_id": "late", "replacement_id": rng.choice([None, PROJECT]),
            "revoked": rng.random() < 0.2})
    seen = set()
    for number in range(rng.randint(0, 14)):
        # Half are where they belong; the rest are stale, adopted or relinked.
        branch, tidy = rng.choice(branches), rng.random() < 0.5
        path = rng.choice(names.get((branch or "").strip() or "repo", names["none"]) if tidy else anywhere)
        key = (rng.choice([PROJECT, PROJECT, PLACEHOLDER, OTHER]), rng.choice([ME, ME, "", PEER]), path)
        if key in seen:
            continue
        seen.add(key)
        rows["checkouts"].append({
            "id": f"checkout-{number}", "project_id": key[0], "runner_id": key[1], "path": path,
            "branch": branch, "status": rng.choice(["active", "active", "archived", "removed", ""]),
            "created_at": f"2026-01-{rng.randint(1, 5):02d}"})
    rows["git_repositories"].append({"id": "repository", "project_id": "alias"})
    for number in range(3):
        rows["worktrees"].append({
            "id": f"worktree-{number}", "repository_id": "repository", "branch_name": rng.choice(["one", "two"]),
            # A loop fails both scans (see the test for it); keep it out here.
            "worktree_path": rng.choice([path for path in anywhere if "loop" not in path]),
            "cleanup_owner": rng.choice([None, "{}", '{"retargeted": false}']),
            "status": rng.choice(["active", "completed", "deleted"])})
    rows["sessions"].append({"id": "moving", "project_v2_id": PROJECT})
    for number in range(rng.randint(5, 40)):
        rows["sessions"].append({
            "id": f"session-{number:02d}",
            "project_id": rng.choice([None, "late", "alias", "unseeded", PROJECT]),
            "project_v2_id": rng.choice([None, PROJECT, PROJECT, PLACEHOLDER, OTHER, STALE]),
            "branch": rng.choice(branches), "worktree_branch": rng.choice([None, None, "", "one", "two"]),
            "worktree_id": rng.choice([None] * 6 + ["worktree-0", "worktree-1", "worktree-2", "worktree-gone"]),
            "owner_device_id": rng.choice([None, None, "", "dev-me", "dev-peer"]),
            "instance_id": rng.choice([None, "", ME, ME, PEER, "unknown-install"]),
            "hidden": rng.choice([None, True]), "is_worker": rng.choice([None, True])})
    session = {"id": "moving", "project_id": rng.choice([None, "late", "alias", PROJECT])}
    move = (session, {"id": rng.choice([PROJECT, PROJECT, PLACEHOLDER])},
            rng.choice([None, None, None, str(root / "missing"),
                        *names["repo"][:4] * 3, *names["one"][:3] * 3, *names["two"][:1] * 3]),
            rng.choice([None, "one", "two", "three", "unused"]))
    return rows, move


def store(rows):
    with base.get_db() as conn:
        cursor = conn.cursor()
        for table in TABLES:
            cursor.execute(f"DELETE FROM {table}")
        for table in reversed(TABLES):
            for row in rows[table]:
                cursor.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
                               tuple(row.values()))


def bindings():
    """What a scan writes: a session's first resolution binds it to its project and branch."""
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, project_v2_id, branch FROM sessions ORDER BY id")
        return [tuple(row.values()) for row in map(dict, cursor.fetchall())]


@pytest.mark.parametrize("seed", range(8))
def test_the_scan_equals_one_lookup_per_session(mock_db, folders, seed):
    rng = random.Random(seed)
    covered = Counter()
    for number in range(150):
        rows, move = history(rng, folders)
        store(rows)
        expected, bound = one_by_one(*move), bindings()
        store(rows)
        found = handoff._checkout_users(*move)
        assert sorted(found) == sorted(expected), (seed, number, move)
        assert bindings() == bound, (seed, number)
        by_id = {row["id"]: row for row in rows["sessions"]}
        target, branch = move[2], move[3]
        for sid in found:
            row = by_id[sid]
            on_branch = bool(branch) and handoff._bound_branch(row) == branch
            covered["branch, no folder" if on_branch and not (target and Path(target).exists())
                    else "branch" if on_branch else "legacy worktree" if row["worktree_id"]
                    else "folder, own branch" if handoff._bound_branch(row) else "folder, no branch"] += 1
            covered["another spelling"] += not on_branch and target not in {
                *(c["path"] for c in rows["checkouts"]), *(w["worktree_path"] for w in rows["worktrees"])}
            covered["hidden"] += bool(row["hidden"])
            covered["unbound alias"] += not row["project_v2_id"]
            covered["stale binding"] += row["project_v2_id"] == STALE
            covered["no recorded owner"] += not row["owner_device_id"] and not row["instance_id"]
        covered["ownerless checkout"] += bool(found) and not any(c["runner_id"] == ME for c in rows["checkouts"])
        covered["owned by a peer"] += any(
            row.get("owner_device_id") == "dev-peer" and row["id"] not in found for row in rows["sessions"])
    # Every kind of match is really in the sample, in each seed.
    assert len(covered) == 12 and min(covered.values()) >= 5, covered


@pytest.mark.parametrize("scan", [one_by_one, handoff._checkout_users])
def test_an_unreadable_legacy_worktree_still_refuses_the_move(mock_db, folders, scan):
    """Neither scan may skip a session whose recorded folder cannot be read."""
    store({**{table: [] for table in TABLES},
           "projects_v2": [{"id": PROJECT, "origin": "git:example/repo", "name": "repo"}],
           "worktrees": [{"id": "broken", "repository_id": "r", "branch_name": "one", "worktree_path": ""}],
           "sessions": [{"id": "legacy", "project_v2_id": PROJECT, "worktree_id": "broken"}]})
    with pytest.raises(ValueError, match="has no worktree_path"):
        scan({"id": "moving"}, {"id": PROJECT}, str(folders / "repo"), None)


def test_the_scan_loads_every_column_that_decides_a_folder(mock_db, folders):
    """A resolver that starts reading another session column must add it to the scan."""
    read = set()

    class Row(dict):
        def get(self, key, default=None):
            read.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            read.add(key)
            return super().__getitem__(key)

    rng = random.Random(0)
    for _ in range(20):
        rows, _move = history(rng, folders)
        store(rows)
        for row in list_sessions_for_cleanup(PROJECT, PROJECT):
            handoff._bound_branch(Row(row))
            handoff._session_cwd(Row(row))
            control.owner_of(Row(row))
    assert read <= set(handoff._USER_COLUMNS), read
    assert read - {"id", *handoff._OWNER_COLUMNS} == set(project_resolver.CWD_COLUMNS)


def test_reads_do_not_grow_with_the_number_of_sessions(mock_db, folders, monkeypatch):
    def scan_with(count):
        store({**{table: [] for table in TABLES},
               "projects_v2": [{"id": PROJECT, "origin": "git:example/repo", "name": "repo"}],
               "checkouts": [{"id": "base", "project_id": PROJECT, "runner_id": ME, "path": str(folders / "repo")},
                             *({"id": f"c{n}", "project_id": PROJECT, "runner_id": ME, "branch": f"b{n}",
                                "path": str(folders / f"gone-{n}")} for n in range(count))],
               "sessions": [{"id": f"s{n}", "project_v2_id": PROJECT, "instance_id": ME,
                             "branch": f"b{n}" if n % 2 else None} for n in range(count)]})
        reads = []
        connect = base.get_connection
        with monkeypatch.context() as scoped:
            scoped.setattr(base, "get_connection", lambda: reads.append(1) or connect())
            found = handoff._checkout_users({"id": "moving"}, {"id": PROJECT}, str(folders / "repo"), "moving")
        assert len(found) == count // 2
        return len(reads)

    assert scan_with(400) == scan_with(20) <= 8
