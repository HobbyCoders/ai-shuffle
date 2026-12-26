import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import git_operations, git_owner, github
from app.core import git_activity as activity


@pytest.fixture
def target(monkeypatch, tmp_path):
    here = tmp_path / 'checkout'
    here.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    sessions = [{'id': 'busy', 'project_id': 'legacy', 'project_v2_id': 'pv2', 'branch': 'feature'}]
    monkeypatch.setattr(activity, 'get_checkouts_by_path', lambda _: [{'project_id': 'pv2'}])
    monkeypatch.setattr(activity, 'resolve_project_v2', lambda _: {'id': 'pv2'})
    listing = Mock(side_effect=lambda *args: sessions)
    monkeypatch.setattr(activity, 'list_sessions_for_cleanup', listing)
    monkeypatch.setattr(activity, '_live_session_ids', lambda: {'busy'})
    monkeypatch.setattr(activity.task_registry, 'has_active_background_work', lambda _: False)
    monkeypatch.setattr(activity.control, 'owner_of', lambda _: None)
    monkeypatch.setattr(activity, 'resolve_existing_cwd', lambda _: str(other))
    monkeypatch.setattr(activity.git_service, 'get_current_branch', lambda path: 'feature' if path == str(here) else sessions[0]['branch'] or 'feature')
    return str(here), str(other), sessions, listing

def test_same_branch_different_directory_is_busy(target):
    here, _, _, listing = target
    assert activity.busy_git_target_sessions('legacy', here) == ['busy']
    # Only sessions that can be active are read, never the whole project.
    listing.assert_called_with('legacy', 'pv2', {'busy'})

def test_late_linked_folder_reads_sessions_of_both_identities(target, monkeypatch):
    here, _, _, listing = target
    # #802: a late-linked folder has the remote identity's row and the
    # placeholder's; a busy chat on the placeholder must still count.
    monkeypatch.setattr(activity, 'get_checkouts_by_path',
                        lambda _: [{'project_id': 'pv2'}, {'project_id': 'local:legacy'}])
    assert activity.busy_git_target_sessions('legacy', here) == ['busy']
    listing.assert_called_with('legacy', ['pv2', 'local:legacy'], {'busy'})

def test_same_directory_different_branch_metadata_is_busy(target, monkeypatch):
    here, _, sessions, _ = target
    sessions[0]['branch'] = 'stale-metadata'
    monkeypatch.setattr(activity, 'resolve_existing_cwd', lambda _: here)
    assert activity.busy_git_target_sessions('legacy', here) == ['busy']

def test_main_checkout_branch_without_metadata_is_busy(target):
    here, _, sessions, _ = target
    sessions[0]['branch'] = None
    assert activity.busy_git_target_sessions('legacy', here) == ['busy']

def test_unrelated_known_branch_directory_remains_idle(target, monkeypatch):
    here, _, sessions, _ = target
    sessions[0]['branch'] = 'other-feature'
    assert activity.busy_git_target_sessions('legacy', here) == []


def test_project_listing_reads_only_possibly_active_sessions(mock_db):
    from app.db import database
    from app.db.sessions import list_sessions_for_cleanup

    for sid in ('live', 'finished', 'elsewhere'):
        database.create_session(sid, 'default')
    cursor = mock_db.cursor()
    cursor.execute("UPDATE sessions SET project_v2_id='pv2' WHERE id IN ('live', 'finished')")
    mock_db.commit()
    assert {row['id'] for row in list_sessions_for_cleanup('legacy', 'pv2')} == {'live', 'finished'}
    assert [row['id'] for row in list_sessions_for_cleanup('legacy', 'pv2', {'live', 'elsewhere'})] == ['live']
    assert list_sessions_for_cleanup('legacy', 'pv2', set()) == []

def test_background_work_without_model_lease_is_busy(target, monkeypatch):
    monkeypatch.setattr(activity, '_live_session_ids', lambda: set())
    monkeypatch.setattr(activity.task_registry, 'active_session_ids', lambda: ['busy'])
    monkeypatch.setattr(activity.task_registry, 'has_active_background_work', lambda _: True)
    assert activity.busy_git_target_sessions('legacy', target[0]) == ['busy']

def test_monitor_background_work_without_model_lease_is_busy(target, monkeypatch, mock_db):
    from app.core.task_registry import TaskRegistry
    from app.db import database

    database.create_session('busy', 'default')
    registry = TaskRegistry()
    monkeypatch.setattr(activity, 'task_registry', registry)
    monkeypatch.setattr(activity, '_live_session_ids', lambda: set())
    registry.start_task('busy', 'monitor-only', 'shell', 'Working')
    registry.mark_monitor_shell_task('busy', 'monitor-only')
    assert not registry.has_active_background_work('busy')  # Monitor is not SDK work.
    assert activity.busy_git_target_sessions('legacy', target[0]) == ['busy']
    registry.complete_task('busy', 'monitor-only', 'completed', notify=False)
    assert activity.busy_git_target_sessions('legacy', target[0]) == []


def test_explicit_destination_branch_is_protected(target, monkeypatch):
    monkeypatch.setattr(activity.git_service, 'get_current_branch', lambda _: 'unrelated')
    assert activity.busy_git_target_sessions('legacy', target[0], ['feature']) == ['busy']

@pytest.mark.parametrize('branch', [None, 'main', 'other-feature'])
def test_remote_session_does_not_block_local_checkout(target, monkeypatch, branch):
    target[2][0]['branch'] = branch
    monkeypatch.setattr(activity.control, 'owner_of', lambda _: 'other-worker')
    monkeypatch.setattr(activity.git_service, 'get_current_branch', lambda _: 'main')
    resolve = Mock(side_effect=AssertionError('remote cwd must not be resolved locally'))
    monkeypatch.setattr(activity, 'resolve_existing_cwd', resolve)
    assert activity.busy_git_target_sessions('legacy', target[0], {'main'}) == []
    assert activity.git_target_mutations_blocked('legacy', target[0]) is False
    activity.require_idle_git_target('legacy', target[0], {'main'})
    resolve.assert_not_called()


def test_remote_same_branch_is_protected_for_shared_github_operations(target, monkeypatch):
    monkeypatch.setattr(activity.control, 'owner_of', lambda _: 'other-worker')
    assert activity.busy_git_target_sessions('legacy', target[0], include_remote=True) == ['busy']


def test_remote_unknown_branch_fails_closed_for_shared_github_operations(target, monkeypatch):
    target[2][0]['branch'] = None
    monkeypatch.setattr(activity.control, 'owner_of', lambda _: 'other-worker')
    with pytest.raises(activity.GitActivityUnavailable, match=r'Unknown branch.*session busy'):
        activity.busy_git_target_sessions('legacy', target[0], {'main'}, include_remote=True)

def test_excluded_sessions_are_skipped_but_others_still_count(target, monkeypatch):
    # A handoff accounts for its own reservations; an unknown-cwd local session
    # it excluded must not make the check fail closed.
    here, _, sessions, _ = target
    sessions[0]['branch'] = None
    monkeypatch.setattr(activity, 'resolve_existing_cwd', lambda _: None)
    assert activity.busy_git_target_sessions('legacy', here, exclude=('busy',)) == []
    sessions.append({'id': 'second', 'project_id': 'legacy', 'branch': 'feature'})
    monkeypatch.setattr(activity, '_live_session_ids', lambda: {'busy', 'second'})
    assert activity.busy_git_target_sessions('legacy', here, exclude=('busy',)) == ['second']

def test_activity_errors_fail_closed(target, monkeypatch):
    monkeypatch.setattr(activity, '_live_session_ids', Mock(side_effect=RuntimeError('DB offline')))
    assert activity.git_target_mutations_blocked('legacy', target[0]) is True
    with pytest.raises(HTTPException) as error:
        activity.require_idle_git_target('legacy', target[0])
    assert error.value.status_code == 503

def test_unknown_busy_cwd_fail_closed(target, monkeypatch):
    target[2][0]['branch'] = None
    monkeypatch.setattr(activity, 'resolve_existing_cwd', lambda _: None)
    with pytest.raises(activity.GitActivityUnavailable, match=r'Unknown cwd of an active session \(session busy\)'):
        activity.busy_git_target_sessions('legacy', target[0], {'main'})
    with pytest.raises(HTTPException) as error:
        activity.require_idle_git_target('legacy', target[0])
    assert error.value.status_code == 503


def test_unexpected_local_resolution_error_names_session(target, monkeypatch):
    target[2][0]['branch'] = None
    monkeypatch.setattr(activity, 'resolve_existing_cwd', Mock(side_effect=RuntimeError('unavailable')))
    with pytest.raises(activity.GitActivityUnavailable, match=r'Cannot verify checkout activity.*session busy'):
        activity.busy_git_target_sessions('legacy', target[0], {'main'})


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(git_owner._MUTATING_ACTIONS))
async def test_every_owner_mutation_checks_idle_before_git(name, monkeypatch):
    monkeypatch.setattr('app.api.common.check_project_access', lambda *a: None)
    monkeypatch.setattr('app.api.git_helpers.get_working_dir_async', AsyncMock(return_value='/checkout'))
    check = Mock(side_effect=HTTPException(409, 'busy'))
    monkeypatch.setattr(activity, 'require_idle_git_target', check)
    with pytest.raises(HTTPException) as error:
        await git_owner._guard_mutation(name, {'request': object(), 'project_id': 'p', 'body': None})
    assert error.value.status_code == 409
    check.assert_called_once()

@pytest.mark.asyncio
async def test_checkout_checks_the_requested_ref(monkeypatch):
    monkeypatch.setattr('app.api.common.check_project_access', lambda *a: None)
    monkeypatch.setattr('app.api.git_helpers.get_working_dir_async', AsyncMock(return_value='/checkout'))
    check = Mock()
    monkeypatch.setattr(activity, 'require_idle_git_target', check)
    await git_owner._guard_mutation('checkout_branch', {'request': object(), 'project_id': 'p', 'body': SimpleNamespace(ref='other-active')})
    assert 'other-active' in check.call_args.args[2]

@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["get_file_diff", "stage_files"])
@pytest.mark.parametrize("failure", [PermissionError("unreadable"), subprocess.TimeoutExpired("git", 5)])
async def test_scope_probe_failure_stays_unavailable(monkeypatch, action, failure):
    monkeypatch.setattr('app.api.common.check_project_access', lambda *a: None)
    monkeypatch.setattr('app.api.git_helpers.get_working_dir_async', AsyncMock(return_value='/checkout'))
    monkeypatch.setattr(git_owner, '_enclosing_repository', Mock(side_effect=failure))
    check = Mock(side_effect=AssertionError('must stop before mutation checks'))
    monkeypatch.setattr(activity, 'require_idle_git_target', check)
    with pytest.raises(HTTPException) as error:
        await git_owner._guard_mutation(action, {'request': object(), 'project_id': 'p'})
    assert error.value.status_code == 503
    assert error.value.detail == ('Permission denied while probing the Git checkout.' if isinstance(failure, PermissionError) else 'Git checkout probe timed out after 5 seconds.')
    check.assert_not_called()


@pytest.mark.asyncio
async def test_read_only_action_checks_scope_but_never_locks_git(monkeypatch, tmp_path):
    monkeypatch.setattr('app.api.common.check_project_access', lambda *a: None)
    resolve = AsyncMock(return_value=str(tmp_path))
    monkeypatch.setattr('app.api.git_helpers.get_working_dir_async', resolve)
    check = Mock(side_effect=AssertionError('reads must remain available while busy'))
    monkeypatch.setattr(activity, 'require_idle_git_target', check)
    await git_owner._guard_mutation('get_file_diff', {'request': object(), 'project_id': 'p'})
    resolve.assert_awaited_once_with('p', None, None)
    check.assert_not_called()

@pytest.mark.asyncio
async def test_merge_checks_base_branch_before_github_write(monkeypatch):
    monkeypatch.setattr(activity, 'project_has_active_git_sessions', lambda *args: True)
    monkeypatch.setattr(github.github_service, 'get_pull', lambda *a: SimpleNamespace(head_branch='feature', base_branch='main'))
    check = Mock(side_effect=HTTPException(409, 'base active'))
    monkeypatch.setattr(activity, 'require_idle_git_target', check)
    with pytest.raises(HTTPException):
        await github.require_idle_pull_branches('p', 'owner/repo', 1)
    check.assert_called_once_with('p', None, ('feature', 'main'), include_remote=True)

@pytest.mark.asyncio
async def test_queued_merge_rechecks_activity_before_write(monkeypatch):
    monkeypatch.setattr(github, 'require_idle_pull_branches', AsyncMock(side_effect=HTTPException(409, 'busy')))
    merge = Mock(side_effect=AssertionError('must not merge'))
    monkeypatch.setattr(git_operations.github_service, 'merge_pull', merge)
    op = git_operations.Operation(id='operation', project_id='p', kind='finish', steps=[git_operations._step('merge', 'Merge pull request')])
    assert await git_operations._merge_step(op, 'owner/repo', 1, 'squash') is False
    assert op.status == 'error'
    merge.assert_not_called()


# --- Another session's checkout left its branch (#2409): real Git, real rows ----


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def left(mock_db, monkeypatch, tmp_path):
    """A busy session bound to ``task`` in its own worktree, next to one on ``mine``."""
    from app.core.config import settings
    from app.db import checkouts, database, projects_v2

    monkeypatch.setattr(type(settings), 'effective_instance_id', property(lambda self: 'here'))
    base = tmp_path / 'base'
    base.mkdir()
    _git(base, 'init', '-b', 'main')
    _git(base, 'config', 'user.email', 't@t.test')
    _git(base, 'config', 'user.name', 'T')
    for text in ('one', 'two'):
        (base / 'file').write_text(text)
        _git(base, 'add', '-A')
        _git(base, 'commit', '-m', text)
    project = projects_v2.upsert_project('git:left', name='Left')['id']
    checkouts.upsert_checkout(project, 'here', str(base))
    folders = {}
    for branch in ('task', 'mine'):
        folders[branch] = tmp_path / branch
        _git(base, 'worktree', 'add', str(folders[branch]), '-b', branch)
        checkouts.upsert_checkout(project, 'here', str(folders[branch]), branch=branch)
    database.create_session('worker', 'default', project_v2_id=project)
    database.set_session_branch('worker', 'task', project)
    monkeypatch.setattr(activity, '_live_session_ids', lambda: {'worker'})
    return SimpleNamespace(project=project, base=base, task=folders['task'], mine=folders['mine'])


@pytest.mark.parametrize('leave', [('checkout', '--detach', 'HEAD~1'), ('switch', '-c', 'elsewhere')])
def test_checkout_off_its_branch_blocks_only_its_folder_and_branches(left, leave):
    from app.core.project_resolver import resolve_existing_cwd
    from app.db import database

    _git(left.task, *leave)
    assert resolve_existing_cwd(database.get_session('worker')) is None  # still refused for its own turns
    assert activity.busy_git_target_sessions(left.project, str(left.mine), ['mine']) == []
    assert activity.git_target_mutations_blocked(left.project, str(left.mine)) is False
    activity.require_idle_git_target(left.project, None, ['mine', 'main'], include_remote=True)
    # Its folder and its bound branch stay protected, and so does the branch it is on now.
    assert activity.busy_git_target_sessions(left.project, str(left.task), ['mine']) == ['worker']
    assert activity.busy_git_target_sessions(left.project, None, ['task']) == ['worker']
    if leave[0] == 'switch':
        assert activity.busy_git_target_sessions(left.project, str(left.mine), ['elsewhere']) == ['worker']


@pytest.mark.parametrize('operation', ['rebase', 'bisect'])
def test_branch_of_a_paused_git_operation_stays_protected(left, operation):
    _git(left.task, 'switch', '-c', 'elsewhere', 'HEAD~1')
    if operation == 'rebase':
        (left.task / 'file').write_text('conflict')
        _git(left.task, 'commit', '-am', 'conflict')
        with pytest.raises(subprocess.CalledProcessError):
            _git(left.task, 'rebase', 'main')
    else:
        _git(left.task, 'bisect', 'start')
        _git(left.task, 'checkout', '--detach')
    assert activity.git_service.get_current_branch(str(left.task)) is None
    assert activity.busy_git_target_sessions(left.project, None, ['elsewhere']) == ['worker']
    assert activity.busy_git_target_sessions(left.project, str(left.mine)) == []


@pytest.mark.parametrize('lost', ['folder gone', 'not its own checkout', 'two folders'])
def test_checkout_that_cannot_be_located_still_blocks(left, lost, tmp_path):
    from app.db import checkouts

    _git(left.task, 'checkout', '--detach')
    if lost == 'folder gone':
        left.task.rename(tmp_path / 'moved')
    elif lost == 'not its own checkout':
        # Git run here would act on whatever repository encloses the folder.
        (left.task / '.git').unlink()
    else:
        other = tmp_path / 'second'
        _git(left.base, 'worktree', 'add', '--detach', str(other))
        checkouts.upsert_checkout(left.project, 'here', str(other), branch='task')
    with pytest.raises(activity.GitActivityUnavailable, match=r'Unknown cwd.*session worker'):
        activity.busy_git_target_sessions(left.project, str(left.mine), ['mine'])
    assert activity.git_target_mutations_blocked(left.project, str(left.mine)) is True


def test_unreadable_head_of_a_refused_checkout_still_blocks(left, monkeypatch):
    _git(left.task, 'checkout', '--detach')
    monkeypatch.setattr(activity.git_service, 'get_held_branches', Mock(side_effect=ValueError('unreadable')))
    with pytest.raises(activity.GitActivityUnavailable, match=r'session worker'):
        activity.busy_git_target_sessions(left.project, str(left.mine), ['mine'])


def test_worktree_cleanup_ignores_an_unrelated_detached_checkout(left, monkeypatch):
    monkeypatch.setattr(git_operations, '_session_is_busy', lambda sid: sid == 'worker')
    _git(left.task, 'checkout', '--detach')
    assert git_operations._checkout_busy_session_ids(left.project, str(left.mine)) == []
    # Its own folder is kept, not taken as permission to stop the session.
    assert git_operations._checkout_busy_session_ids(left.project, str(left.task)) is None
    left.task.rename(left.task.with_name('moved'))
    assert git_operations._checkout_busy_session_ids(left.project, str(left.mine)) is None


def _nested(left, branch='child'):
    """An app-created checkout inside ``mine``, holding the worker's unfinished file."""
    from app.db import checkouts, database

    folder = left.mine / '.fluid' / 'worktrees' / branch
    _git(left.mine, 'worktree', 'add', str(folder), '-b', branch)
    checkouts.upsert_checkout(left.project, 'here', str(folder), branch=branch)
    database.set_session_branch('worker', branch, left.project)
    (folder / 'unfinished').write_text('work')
    return folder


@pytest.fixture
def monitor_only(monkeypatch):
    """The worker's turn is over; only its Monitor shell still runs."""
    from app.core import task_registry as module

    registry = module.TaskRegistry()
    registry.start_task('worker', 'server', 'shell', 'Serving')
    registry.mark_monitor_shell_task('worker', 'server')
    assert not registry.has_active_background_work('worker')
    monkeypatch.setattr(module, 'task_registry', registry)
    return registry


def test_worktree_cleanup_counts_a_session_with_only_a_monitor(left, monitor_only):
    assert git_operations._checkout_busy_session_ids(left.project, str(left.task)) == ['worker']
    assert git_operations._checkout_busy_session_ids(left.project, str(left.mine)) == []
    monitor_only.complete_task('worker', 'server', 'completed', notify=False)
    assert git_operations._checkout_busy_session_ids(left.project, str(left.task)) == []


@pytest.mark.parametrize('detached', [True, False])
def test_worktree_cleanup_keeps_a_checkout_that_holds_a_busy_one(left, monitor_only, detached):
    from app.db import checkouts, database

    child = _nested(left)
    if detached:
        _git(child, 'checkout', '--detach')
    assert git_operations._checkout_busy_session_ids(left.project, str(left.mine)) is None
    # The other way round nothing of the session is removed: it works in the parent.
    checkouts.archive_checkout_by_path(left.project, str(child))
    database.set_session_branch('worker', 'mine', left.project)
    if detached:
        _git(left.mine, 'checkout', '--detach')
    assert git_operations._checkout_busy_session_ids(left.project, str(child)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('worktree_id', [None, 'legacy'])
async def test_cleanup_never_removes_a_checkout_nested_in_the_merged_one(left, monkeypatch, worktree_id):
    """Git deletes a nested checkout with its parent, unasked, busy or not."""
    child = _nested(left)
    _git(child, 'checkout', '--detach')
    monkeypatch.setattr(git_operations, '_session_is_busy', lambda sid: False)
    monkeypatch.setattr(git_operations, '_release_checkout_sessions', AsyncMock(return_value=True))
    legacy = AsyncMock(return_value=True)
    monkeypatch.setattr(git_operations.worktree_manager, 'cleanup_worktree', legacy)
    op = git_operations.Operation(project_id=left.project, kind='finish', steps=[git_operations._step('cleanup', 'Clean up')])
    await git_operations._do_cleanup(op, str(left.mine), worktree_id, 'mine', 'main', None)
    assert (child / 'unfinished').read_text() == 'work'
    assert op.steps[0]['status'] == git_operations.STEP_WARNING
    assert 'another checkout is inside' in op.steps[0]['detail']
    legacy.assert_not_awaited()
    # Once the nested checkout is gone, the merged one goes too.
    _git(left.base, 'worktree', 'remove', '--force', str(child))
    await git_operations._do_cleanup(op, str(left.mine), None, 'mine', 'main', None)
    assert op.steps[0]['status'] == git_operations.STEP_DONE
    assert not left.mine.exists()


def test_discard_never_deletes_another_checkout(left):
    child = _nested(left)
    (left.mine / 'junk').mkdir()
    (left.mine / 'junk' / 'file').write_text('x')
    inside = '.fluid/worktrees/child/unfinished'
    files = ['.fluid', '.fluid/worktrees/child', inside, 'junk']
    ok, failed = activity.git_service.discard_changes(str(left.mine), files, dict.fromkeys(files, 'untracked'))
    assert not ok and failed == files[:3]
    assert (child / 'unfinished').read_text() == 'work'
    assert not (left.mine / 'junk').exists()


@pytest.fixture
def from_base(left, monkeypatch):
    """Call a Git endpoint for the project's base checkout, guard included."""
    from app.api import git
    from starlette.requests import Request

    monkeypatch.setattr(git, 'check_project_access', lambda *a: None)
    monkeypatch.setattr(git, 'get_project_path', lambda _: str(left.base))
    monkeypatch.setattr(git, 'get_working_dir_async', AsyncMock(return_value=str(left.base)))
    request = Request({'type': 'http', 'method': 'POST', 'path': '/', 'headers': [], 'query_string': b''})
    return lambda name, **values: getattr(git, name)(
        request=request, project_id=left.project, token='t', **values)


@pytest.mark.asyncio
async def test_commit_on_new_branch_cannot_take_the_bound_branch(left, from_base):
    from app.api.schemas.git import CommitRequest

    # The agent detached after its merge and deleted its local branch.
    _git(left.task, 'checkout', '--detach')
    _git(left.base, 'branch', '-D', 'task')
    (left.base / 'file').write_text('three')
    with pytest.raises(HTTPException) as error:
        await from_base('create_commit', body=CommitRequest(message='m', new_branch='task'))
    assert error.value.status_code == 409
    assert _git(left.base, 'branch', '--show-current') == 'main'
    assert _git(left.base, 'branch', '--list', 'task') == ''
    assert (await from_base('create_commit', body=CommitRequest(message='m', new_branch='free'))).success


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['checkout_branch', 'delete_branch'])
async def test_branch_shorthand_cannot_reach_the_bound_branch(left, from_base, action):
    from app.api.schemas.git import CheckoutRequest

    # Git reads @{-1} as "the branch before this one", here the bound branch.
    _git(left.task, 'checkout', '--detach')
    _git(left.base, 'switch', 'task')
    _git(left.base, 'switch', 'main')
    call = {'body': CheckoutRequest(ref='@{-1}')} if action == 'checkout_branch' else {'branch_name': '@{-1}', 'force': True}
    with pytest.raises(HTTPException) as error:
        await from_base(action, **call)
    assert error.value.status_code == 400
    assert _git(left.base, 'branch', '--show-current') == 'main'
    assert _git(left.base, 'branch', '--list', 'task')


def test_guard_sees_every_field_that_can_name_a_branch():
    """A new text field of a mutating action must be guarded or listed as harmless."""
    from app.api import git, git_operations as ops  # noqa: F401  (registers the actions)

    harmless = {
        'session_id', 'worktree_id', 'message', 'title', 'body', 'draft', 'remote', 'strategy',
        'merge_method', 'generation_model', 'files', 'file_statuses', 'clone_url', 'github_repo_name',
        'start_point',     # read, never moved
        'base',            # the PR's target: opening a PR leaves it alone, the merge checks it
        'default_branch',  # init only runs where there is no repository yet
    }
    for name in git_owner._MUTATING_ACTIONS:
        _, signature, hints = git_owner._actions[name]
        fields = {key for key in signature.parameters if 'str' in str(hints.get(key))} - {'project_id', 'token'}
        model = hints.get('body')
        fields |= {key for key, field in getattr(model, 'model_fields', {}).items() if 'str' in str(field.annotation)}
        assert fields - harmless - {'branch_name', *git_owner._BRANCH_FIELDS} == set(), name


# --- The same for a session of a legacy worktree row ----------------------------


@pytest.fixture
def legacy(left, monkeypatch):
    from app.db import database

    row = {'id': 'wt', 'worktree_path': str(left.task), 'branch_name': 'task'}
    session = {**database.get_session('worker'), 'worktree_id': 'wt'}
    monkeypatch.setattr(activity.database, 'get_worktree', lambda _: row)
    monkeypatch.setattr(activity, 'list_sessions_for_cleanup', lambda *a, **k: [session])
    return left


def test_legacy_worktree_protects_the_branch_of_a_paused_rebase(legacy):
    _git(legacy.task, 'switch', '-c', 'elsewhere', 'HEAD~1')
    (legacy.task / 'file').write_text('conflict')
    _git(legacy.task, 'commit', '-am', 'conflict')
    with pytest.raises(subprocess.CalledProcessError):
        _git(legacy.task, 'rebase', 'main')
    assert activity.busy_git_target_sessions(legacy.project, None, ['elsewhere']) == ['worker']
    assert activity.busy_git_target_sessions(legacy.project, None, ['task']) == ['worker']
    assert activity.busy_git_target_sessions(legacy.project, str(legacy.task)) == ['worker']
    assert activity.busy_git_target_sessions(legacy.project, str(legacy.mine)) == []


@pytest.mark.parametrize('lost', ['folder gone', 'not its own checkout'])
def test_legacy_worktree_that_cannot_be_located_blocks(legacy, lost):
    if lost == 'folder gone':
        legacy.task.rename(legacy.task.with_name('moved'))
    else:
        (legacy.task / '.git').unlink()
    with pytest.raises(activity.GitActivityUnavailable, match='session worker'):
        activity.busy_git_target_sessions(legacy.project, str(legacy.mine), ['mine'])
