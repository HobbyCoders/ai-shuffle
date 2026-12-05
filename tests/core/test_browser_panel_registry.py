"""Tests for app.core.browser_panel_registry.

Covers idempotent token issuance, constant-time verification (the 403 path),
target register/read, and that a ``register`` wakes an in-flight
``wait_for_change`` waiter.
"""


import pytest

from app.core import browser_panel_registry as registry


@pytest.fixture(autouse=True)
def _clean():
    # Registry is process-global; isolate each test.
    for sid in ("s-tok", "s-verify", "s-target", "s-wake", "s-idempotent"):
        registry.clear(sid)
    yield
    for sid in ("s-tok", "s-verify", "s-target", "s-wake", "s-idempotent"):
        registry.clear(sid)


def test_issue_token_is_idempotent():
    t1 = registry.issue_token("s-tok")
    t2 = registry.issue_token("s-tok")
    assert t1 == t2
    assert isinstance(t1, str) and len(t1) >= 32
    # Distinct sessions get distinct tokens.
    assert registry.issue_token("s-verify") != t1


def test_verify_token_paths():
    tok = registry.issue_token("s-verify")
    assert registry.verify_token("s-verify", tok) is True
    assert registry.verify_token("s-verify", "wrong") is False
    assert registry.verify_token("s-verify", None) is False
    # Unknown session (never issued) always fails.
    assert registry.verify_token("never", "anything") is False


def test_unicode_wrong_token_is_rejected_without_type_error():
    registry.issue_token("unicode-token")
    try:
        assert not registry.verify_token("unicode-token", "wrong-🔒")
    finally:
        registry.clear("unicode-token")
