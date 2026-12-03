"""An explicit Task ``base_commit`` this repository has not fetched yet.

The commit is typically a pull-request head pushed from another machine. The
worker checkout fetches it from origin once before giving up, and a refusal
names the commit. Origin here is a local bare repository: no network.
"""
import logging
import subprocess

import pytest

from app.core import worker_checkout
from tests.core.test_worker_checkout import dispatch, git, repo, worker_runtime  # noqa: F401
from tests.shared_fixtures import clean_task_registry, foreign_keys_off, pin_runner  # noqa: F401


@pytest.fixture
def origin(repo, tmp_path):  # noqa: F811
    """A bare origin holding a commit the project's checkout never fetched."""
    row, parent, base, tip = repo
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    git(base, "remote", "add", "origin", str(bare))
    git(base, "push", "origin", "main")
    elsewhere = tmp_path / "elsewhere"
    git(tmp_path, "clone", str(bare), str(elsewhere))
    git(elsewhere, "config", "user.name", "Elsewhere")
    git(elsewhere, "config", "user.email", "elsewhere@example.test")
    (elsewhere / "code.txt").write_text("pull request head\n")
    git(elsewhere, "commit", "-am", "pull request head")
    git(elsewhere, "push", "origin", "HEAD:refs/heads/feat/pull-request")
    pushed = git(elsewhere, "rev-parse", "HEAD")
    missing = subprocess.run(["git", "cat-file", "-e", f"{pushed}^{{commit}}"], cwd=base)
    assert missing.returncode != 0, "the fixture commit must start out unfetched here"
    return row, parent, pushed


def test_unfetched_base_commit_is_fetched_from_origin_once(origin, monkeypatch):
    row, parent, pushed = origin
    from app.core import checkout_transfer

    fetches = []
    real_run = checkout_transfer._run

    def counting_run(cwd, *args, **kwargs):
        if args and args[0] == "fetch":
            fetches.append(args)
        return real_run(cwd, *args, **kwargs)

    monkeypatch.setattr(checkout_transfer, "_run", counting_run)
    checkout = worker_checkout.prepare_worker_checkout(row, "fetched-base", "coder", base_commit=pushed)
    assert checkout is not None
    assert checkout.base_commit == pushed
    assert git(checkout.path, "rev-parse", "HEAD") == pushed
    assert [args[-1] for args in fetches] == [pushed]


def test_base_commit_missing_on_origin_too_names_the_commit(origin):
    row, parent, _ = origin
    absent = "1" * 40
    with pytest.raises(worker_checkout.WorkerCheckoutError) as refused:
        worker_checkout.prepare_worker_checkout(row, "absent-base", "coder", base_commit=absent)
    message = str(refused.value)
    assert absent in message
    assert "not on origin either" in message
    assert not git(parent, "branch", "--list", "chore/task-absent-base")


def test_base_commit_with_no_origin_to_fetch_from_is_not_called_missing_on_origin(repo):  # noqa: F811
    row, parent, base, _ = repo
    assert not git(base, "remote")
    absent = "3" * 40
    with pytest.raises(worker_checkout.WorkerCheckoutError) as refused:
        worker_checkout.prepare_worker_checkout(row, "no-origin", "coder", base_commit=absent)
    message = str(refused.value)
    assert absent in message
    assert "could not be fetched from origin" in message
    assert "not on origin" not in message
    assert not git(parent, "branch", "--list", "chore/task-no-origin")


def test_task_error_names_the_commit_and_logs_a_warning_without_traceback(origin, worker_runtime, caplog):  # noqa: F811
    absent = "2" * 40
    with caplog.at_level(logging.WARNING, logger="app.core.provider_agent"):
        outcome = dispatch(worker="absent-dispatch", base_commit=absent)
    assert not outcome.ok
    assert absent in outcome.error
    records = [r for r in caplog.records if r.name == "app.core.provider_agent"]
    assert records, "the refusal is still logged"
    assert all(r.levelno == logging.WARNING and r.exc_info is None for r in records)
    assert worker_runtime == []
