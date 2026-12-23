"""Two process-local hubs sharing only a fake PostgreSQL notification channel."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app.core.global_events import GlobalEvents


class Gateway:
    def __init__(self):
        self.listeners = []
        self.messages = []
        self.transactions = 0

    def notify_all(self, messages):
        self.transactions += 1
        for message in messages:
            self.notify(message)

    async def received(self, count):
        async with asyncio.timeout(5):
            while len(self.messages) < count:
                await asyncio.sleep(0.005)

    def add_message_listener(self, kind, listener):
        self.listeners.append(listener)

    def remove_message_listener(self, kind, listener):
        self.listeners.remove(listener)

    def notify(self, message):
        self.messages.append(message)
        for listener in self.listeners.copy():
            listener(message)


@pytest.mark.asyncio
async def test_cross_worker_identity_delivery_deduplication_and_shutdown(monkeypatch):
    gateway = Gateway()
    monkeypatch.setattr('app.core.event_gateway.get_gateway', lambda: gateway)
    monkeypatch.setattr(GlobalEvents, '_notify', staticmethod(gateway.notify_all))
    first, second = GlobalEvents(), GlobalEvents()
    first.start()
    second.start()
    alice, bob = AsyncMock(), AsyncMock()
    second.register(alice, 'account', 'hub#alice')
    second.register(bob, 'account', 'hub#bob')
    try:
        first.preference_changed('account', 'hub#alice', 'composer')
        await gateway.received(1)
        for _ in range(12):
            await asyncio.sleep(0)
        assert json.loads(alice.send_text.call_args.args[0]) == {'type': 'preferences_changed', 'keys': ['composer']}
        assert bob.send_text.call_count == 1  # sync_ready only
        assert len(gateway.messages) == 1  # peer delivery did not publish again
        gateway.notify(gateway.messages[0])
        await asyncio.sleep(0)
        assert alice.send_text.call_count == 2  # duplicate was suppressed
        first.lifecycle('alice', {'type': 'user_session_updated', 'session_id': 'secret'}, user_type='api_user')
        await gateway.received(2)
        assert 'secret' not in json.dumps(gateway.messages[-1])
    finally:
        await first.shutdown()
        await second.shutdown()
    assert gateway.listeners == []


def test_relay_rejects_payloads_other_than_bounded_descriptors():
    assert GlobalEvents._invalidation({'type': 'resources_changed', 'resources': ['projects'], 'secret': 'x'}) == {
        'type': 'resources_changed', 'resources': ['projects']}
    assert GlobalEvents._invalidation({'type': 'preferences_changed', 'keys': ['x'] * 65}) is None
    assert GlobalEvents._invalidation({'type': 'token', 'value': 'secret'}) is None


@pytest.mark.asyncio
async def test_local_thread_ingress_is_bounded_and_overflow_requests_snapshot():
    hub = GlobalEvents()
    socket = AsyncMock()
    socket_id = hub.register(socket, 'account', 'alice')
    try:
        for _ in range(4):
            await asyncio.sleep(0)
        # Do not yield: this is the same backlog a busy loop sees when a DB
        # thread publishes faster than loop callbacks can be processed.
        for index in range(10000):
            hub.preference_changed('account', 'alice', str(index))
        assert len(hub._deliveries) == 1
        assert len(hub._deliveries[socket_id]) <= 256
        assert '{"type":"sync_reconcile"}' in hub._deliveries[socket_id]
        for _ in range(12):
            await asyncio.sleep(0)
        assert not hub._deliveries
    finally:
        await hub.shutdown()


@pytest.mark.asyncio
async def test_relay_cannot_broadcast_an_account_preference_or_leak_legacy_payload():
    hub = GlobalEvents()
    alice, bob = AsyncMock(), AsyncMock()
    hub.register(alice, 'account', 'alice')
    hub.register(bob, 'account', 'bob')
    try:
        hub._receive({'id': 'a' * 32, 'source': 'b' * 32, 'user_type': 'account',
                      'user_id': None, 'message': {'type': 'preferences_changed', 'keys': ['private-key']}})
        hub.lifecycle('admin', {'type': 'user_session_updated', 'session_id': 'private', 'title': 'secret'}, user_type='admin')
        for _ in range(12):
            await asyncio.sleep(0)
        for socket in (alice, bob):
            assert [json.loads(c.args[0]) for c in socket.send_text.call_args_list] == [
                {'type': 'sync_ready'}, {'type': 'resources_changed', 'resources': ['sessions']}]
    finally:
        await hub.shutdown()


@pytest.mark.asyncio
async def test_oversized_descriptor_uses_bounded_reconciliation_marker(monkeypatch):
    gateway = Gateway()
    monkeypatch.setattr('app.core.event_gateway.get_gateway', lambda: gateway)
    monkeypatch.setattr(GlobalEvents, '_notify', staticmethod(gateway.notify_all))
    hub = GlobalEvents()
    hub.start()
    try:
        hub.publish({'type': 'preferences_changed', 'keys': ['漢' * 256] * 64},
                    user_type='account', user_id='alice')
        await gateway.received(1)
        assert len(gateway.messages) == 1
        assert gateway.messages[0]['message'] == {'type': 'sync_reconcile'}
        assert gateway.messages[0]['user_id'] == 'alice'
        assert len(json.dumps(gateway.messages[0]).encode('utf-8')) <= 7000
    finally:
        await hub.shutdown()


@pytest.mark.asyncio
async def test_a_burst_of_repeats_is_sent_once_and_loses_nothing_distinct(monkeypatch, caplog):
    gateway = Gateway()
    monkeypatch.setattr('app.core.event_gateway.get_gateway', lambda: gateway)
    monkeypatch.setattr(GlobalEvents, '_notify', staticmethod(gateway.notify_all))
    hub = GlobalEvents()
    hub.start()
    try:
        def busy_worker():
            for _ in range(5000):
                hub.resources_changed('sessions')
                hub.resources_changed('sessions', user_type='api_user', user_id='alice')
            hub.resources_changed('projects')

        await asyncio.to_thread(busy_worker)
        async with asyncio.timeout(5):
            while not any(m['message']['resources'] == ['projects'] for m in gateway.messages):
                await asyncio.sleep(0.005)
        sent = {(m['user_type'], m['user_id'], m['message']['resources'][0]) for m in gateway.messages}
        assert sent == {('admin', None, 'sessions'), ('api_user', 'alice', 'sessions'), ('admin', None, 'projects')}
        assert gateway.transactions < 50
        assert 'queue full' not in caplog.text
        # A change after a send is a new change, not a repeat of the one sent.
        before = len(gateway.messages)
        hub.resources_changed('projects')
        await gateway.received(before + 1)
    finally:
        await hub.shutdown()


@pytest.mark.asyncio
async def test_overflow_is_reported_once_not_per_lost_message(monkeypatch, caplog):
    gateway = Gateway()
    monkeypatch.setattr('app.core.event_gateway.get_gateway', lambda: gateway)
    monkeypatch.setattr(GlobalEvents, '_notify', staticmethod(gateway.notify_all))
    hub = GlobalEvents()
    hub.start()
    try:
        for index in range(1000):  # without yielding, so nothing is sent meanwhile
            hub.preference_changed('account', 'alice', str(index))
        assert caplog.text.count('queue full') == 1
        await gateway.received(256)
        assert gateway.transactions == 1
    finally:
        await hub.shutdown()
