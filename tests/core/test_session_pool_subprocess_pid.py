"""The session pool reaches the delegated leg's claude CLI process.

``subprocess_pid`` feeds the dead-tree reaper and the OOM-score adjustment. It
reads ``adapter.subprocess_pid()``, which the harness adapter answers from the
DelegatedLoop's live process; the native leg runs in-process and has none.
"""

from types import SimpleNamespace


from app.core.provider.harness_adapter import HarnessAdapter


def _adapter(*, delegated: bool, engine) -> HarnessAdapter:
    adapter = HarnessAdapter()
    adapter._is_delegated = delegated
    adapter._engine = engine
    return adapter


def test_harness_adapter_reports_the_delegated_cli_pid():
    adapter = _adapter(delegated=True, engine=SimpleNamespace(pid=4242))
    assert adapter.subprocess_pid() == 4242


def test_harness_adapter_has_no_child_on_the_native_leg_or_before_connect():
    assert _adapter(delegated=False, engine=SimpleNamespace(pid=4242)).subprocess_pid() is None
    assert _adapter(delegated=True, engine=None).subprocess_pid() is None
    # Delegated, but the first turn has not spawned the CLI yet.
    assert _adapter(delegated=True, engine=SimpleNamespace(pid=None)).subprocess_pid() is None
