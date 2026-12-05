"""Display caching must not supply authorization evidence."""
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.core import account_hub


@pytest.fixture
def display(monkeypatch):
    binding = dict(hub_url='https://hub.example', server_id='worker',
                   linked_by='owner', encrypted_secret='encrypted', active=True)
    now = [0.0]
    monkeypatch.setattr(account_hub.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(account_hub.store, 'get_binding', lambda: binding.copy())
    hub = Mock(return_value={'account': {'id': 'account', 'username': 'first', 'profile_complete': True},
                             'servers': [{'secret': 'not-for-badge'}]})
    monkeypatch.setattr(account_hub, 'call', hub)
    account_hub.reset_display_cache()
    yield binding, now, hub
    account_hub.reset_display_cache()


def test_display_ttl_and_inventory_is_not_retained(display):
    binding, now, hub = display
    assert set(account_hub.account_display(binding)) == {'account'}
    account_hub.account_display(binding)
    assert hub.call_count == 1
    now[0] = account_hub._DISPLAY_TTL
    account_hub.account_display(binding)
    assert hub.call_count == 2


@pytest.mark.parametrize('change', ['rename', 'disconnect', 'replacement'])
def test_display_rejects_inflight_response_after_identity_change(display, change):
    binding, _, hub = display
    original = binding.copy()
    def fetch(*args):
        if change == 'rename':
            account_hub.reset_display_cache()
        elif change == 'disconnect':
            binding['active'] = False
        else:
            binding['encrypted_secret'] = 'replacement'
        return hub.return_value
    hub.side_effect = fetch
    with pytest.raises(HTTPException) as error:
        account_hub.account_display(original)
    assert error.value.status_code == 409
    hub.side_effect = None
    if change != 'disconnect':
        hub.return_value['account']['username'] = 'new'
        assert account_hub.account_display(binding)['account']['username'] == 'new'
        assert hub.call_count == 2


def test_display_does_not_populate_authorization_cache(display):
    binding, _, _ = display
    before = dict(account_hub._verdicts)
    account_hub.account_display(binding)
    assert account_hub._verdicts == before
