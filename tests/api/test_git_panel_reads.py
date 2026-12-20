"""The Git header fan-out against a real checkout, excluding auth and routing."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request

from app.api import git as api
from app.core.git_service import git_service
from tests.git_repo_helpers import git, hermetic_git_env, init_repo, write


async def test_chat_open_shares_one_diff_and_ref_inventory(tmp_path, monkeypatch):
    hermetic_git_env(monkeypatch, tmp_path)
    repo = init_repo(tmp_path / "repo", {"a": "one\n"})
    write(repo / "a", "one\ntwo\n")
    git(repo, "add", "a")
    write(repo / "a", "one\ntwo\nthree\n")
    request = Request({"type": "http", "method": "GET", "query_string": b""})
    monkeypatch.setattr(api, "check_project_access", lambda *_: None)
    monkeypatch.setattr(api, "get_project_path", lambda *a, **kw: str(repo))
    monkeypatch.setattr(api, "get_working_dir_async", AsyncMock(return_value=str(repo)))
    monkeypatch.setattr(api.database, "get_git_repository_by_project", lambda _: None)
    run = Mock(wraps=git_service._run_git)
    monkeypatch.setattr(git_service, "_run_git", run)

    def read(endpoint, **kwargs):
        return endpoint(request, "project", **kwargs)

    stats, changes, branches, again = await asyncio.gather(
        read(api.get_diff_stats), read(api.get_changed_files),
        read(api.list_branches), read(api.list_branches),
    )
    assert (stats.files_changed, stats.additions, stats.deletions) == (1, 2, 0)
    assert {f.category for f in changes.files} == {"staged", "modified"}
    assert branches == again and branches.current_branch == "main"
    commands = [call.args[1] for call in run.call_args_list]
    assert sum("--numstat" in args for args in commands) <= 2
    assert sum(args[0] == "for-each-ref" for args in commands) <= 1
    # One strict guard plus the status and branch services' own root checks.
    assert sum("--show-toplevel" in args for args in commands) <= 3

    staged = await read(api.get_diff_stats, include_unstaged=False)
    assert (staged.files_changed, staged.additions) == (1, 1)
    write(repo / "a", "one\ntwo\n")
    git_service.invalidate_status_cache(str(repo))
    fresh = await read(api.get_diff_stats)
    assert (fresh.files_changed, fresh.additions) == (1, 1)


async def test_cancelled_waiter_does_not_poison_a_scan_or_cross_invalidation(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()
    path = str(tmp_path)
    calls = []

    async def run(fn, cwd):
        calls.append(cwd)
        if len(calls) == 1:
            started.set()
            await release.wait()
            return "old"
        return "new"

    def poll():
        return api.shared_git_read(git_service.get_status, path, runner=run)

    first = asyncio.create_task(poll())
    other = asyncio.create_task(poll())
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    git_service.invalidate_status_cache(path)
    release.set()
    assert await poll() == "new"
    assert await other == "old"
    assert calls == [path, path]
