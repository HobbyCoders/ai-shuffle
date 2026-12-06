"""Account plan metadata never gates local use."""
from unittest.mock import Mock

import pytest

from app.core import account_hub, license as licensing
from app.db import mobile_hub

BINDING = {"active": 1, "hub_url": "https://hobbycoders.com", "server_id": "server",
           "linked_by": "account", "encrypted_secret": "sealed", "instance_id": "local"}


@pytest.fixture(autouse=True)
def cache(monkeypatch):
    monkeypatch.setattr(licensing, "_entry", None)
    monkeypatch.setattr(licensing, "_generation", 0)
    monkeypatch.setattr(mobile_hub, "get_binding", lambda: dict(BINDING))


def plan(**overrides):
    return {"plan": "paid", "status": "active", "remote_worker_limit": 100,
            "seats": 100, "used": 7, "renews_at": 1800000000000, **overrides}


def test_not_linked_never_calls_hub(monkeypatch):
    monkeypatch.setattr(mobile_hub, "get_binding", lambda: None)
    call = Mock(side_effect=AssertionError("must not call"))
    monkeypatch.setattr(account_hub, "call", call)
    result = licensing.status()
    assert result["state"] == "not_linked" and result["allowed"] is True
    assert result["source"] == "account" and result["remote_worker_limit"] == 0
    assert result["tier"] is None
    assert result["key_hint"] is result["install_id"] is None
    assert result["lease_state"] == "none" and result["server_configured"] is False
    call.assert_not_called()


@pytest.mark.parametrize("stale", [4, 10, 100])
def test_lapsed_paid_never_shows_stale_paid_limit(monkeypatch, stale):
    monkeypatch.setattr(account_hub, "call", Mock(return_value=plan(status="none", remote_worker_limit=stale, seats=stale)))
    result = licensing.status()
    assert result["state"] == "free" and result["remote_worker_limit"] == result["seats"] == 3


@pytest.mark.parametrize("state", ["active", "trialing", "grace"])
def test_paid_with_one_hundred_seats(monkeypatch, state):
    call = Mock(return_value=plan(status=state))
    monkeypatch.setattr(account_hub, "call", call)
    result = licensing.status()
    assert result["state"] == result["plan"] == "paid"
    assert result["remote_worker_limit"] == result["seats"] == 100
    assert result["seats_used"] == 7 and result["allowed"] is True
    assert result["expires_at"] == "2027-01-15T08:00:00+00:00"
    assert result["renews_at"] == 1800000000000
    assert result["grace"] is (state == "grace")
    assert result["message"] == "Paid plan: 100 remote workers."
    assert result["tier"] is None
    call.assert_called_once_with(BINDING, "GET", "plan", timeout=licensing.PLAN_TIMEOUT)


@pytest.mark.parametrize("tier, limit, message", [
    ("pro", 10, "Pro plan: 10 remote workers."),
    ("ultimate", 30, "Ultimate plan: 30 remote workers."),
    # The owner's complimentary licence: a custom tier keeps the paid wording.
    ("custom", 100, "Paid plan: 100 remote workers."),
])
def test_tier_names_the_plan(monkeypatch, tier, limit, message):
    monkeypatch.setattr(account_hub, "call", Mock(return_value=plan(tier=tier, remote_worker_limit=limit, seats=limit)))
    result = licensing.status()
    assert result["state"] == result["plan"] == "paid" and result["tier"] == tier
    assert result["remote_worker_limit"] == limit and result["message"] == message


def test_tier_never_sets_the_limit(monkeypatch):
    # The hub's count wins even when it disagrees with the tier's usual size.
    monkeypatch.setattr(account_hub, "call", Mock(return_value=plan(tier="pro", remote_worker_limit=25, seats=25)))
    assert licensing.status()["remote_worker_limit"] == 25
    licensing.invalidate_plan_cache()
    monkeypatch.setattr(account_hub, "call", Mock(return_value=plan(tier="ultimate", remote_worker_limit=None, seats=None)))
    assert licensing.status()["remote_worker_limit"] == licensing.PAID_WORKERS


def test_paid_plan_with_free_tier_keeps_paid_wording(monkeypatch):
    monkeypatch.setattr(account_hub, "call", Mock(return_value=plan(tier="free", remote_worker_limit=10, seats=10)))
    result = licensing.status()
    assert result["state"] == "paid" and result["tier"] is None
    assert result["message"] == "Paid plan: 10 remote workers."


def test_initial_hub_error_is_free_and_allowed(monkeypatch):
    monkeypatch.setattr(account_hub, "call", Mock(side_effect=TimeoutError()))
    assert licensing.status()["remote_worker_limit"] == 3
    assert licensing.status()["allowed"] is True


def test_relink_does_not_reuse_previous_accounts_plan(monkeypatch):
    call = Mock(side_effect=[plan(), account_hub.HubResponseError("offline", 503)])
    monkeypatch.setattr(account_hub, "call", call)
    assert licensing.status()["state"] == "paid"
    monkeypatch.setattr(mobile_hub, "get_binding", lambda: dict(BINDING, linked_by="other"))
    assert licensing.status()["state"] == "free"
    assert call.call_count == 2
