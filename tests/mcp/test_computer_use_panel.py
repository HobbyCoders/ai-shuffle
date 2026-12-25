"""Desktop handover through the same SDK and routes the chat uses. No native input."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api import computer_use as api, sessions_helpers
from app.api.auth import require_auth
from app.mcp.computer_use import abort, activity, background, safety
from tests.mcp.test_computer_use_background import call, desktop  # noqa: F401


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_auth] = lambda: 'owner'
    monkeypatch.setattr(sessions_helpers.database, 'get_session', lambda sid: {'id': sid})
    monkeypatch.setattr(api.control, 'owner_of', lambda session: None)
    monkeypatch.setattr(api, 'computer_use_available', lambda: (True, 'ok'))
    monkeypatch.setattr(api, 'get_computer_use_input_mode', lambda: 'shared_desktop')
    with TestClient(app, base_url='http://testserver/api/v1/computer-use/') as client:
        yield client


def status(client, **params):
    response = client.get('status', params={'session_id': 'test', **params})
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    return response.json()


def command(client, action, control_id=None):
    return client.post('control', json={'session_id': 'test', 'command': action,
                                       'control_id': control_id or status(client)['control_id']})


async def test_panel_frames_and_scope(desktop, client, monkeypatch):
    desktop.uia.window_hit = 202
    shot = await desktop.tools['screenshot']({'window_id': 101})
    with safety.DESKTOP_LOCK:
        assert not status(client).get('image')
        opened = status(client, panel=True)
    assert opened['image'] == shot['content'][1]['data'] and opened['possibly_stale']
    assert not status(client, panel=True, known=opened['frame_id']).get('image')
    assert not status(client, panel=True, session_id='other')['active']
    assert 'title' not in opened
    from app.core import artifact_access

    def paired(request: Request):
        request.state.paired_client = {'id': 'viewer'}
        return 'paired_client:viewer'

    client.app.dependency_overrides[require_auth] = paired
    monkeypatch.setattr(artifact_access.mobile_hub, 'ownership', lambda **kwargs: None)
    monkeypatch.setattr(artifact_access, 'session_provenance', lambda row: None)
    assert client.get('status?session_id=test&panel=true').status_code == 403
    assert command(client, 'pause', opened['control_id']).status_code == 403
    monkeypatch.setattr(artifact_access, 'session_provenance', lambda row: {'owner': 'paired:viewer'})
    assert status(client, panel=True)['image'] == opened['image']
    for token in ('preview:test', 'api_key:restricted'):
        client.app.dependency_overrides[require_auth] = lambda: token
        assert client.get('status?session_id=test&panel=true').status_code == 403
        assert command(client, 'pause', opened['control_id']).status_code == 403
        assert not status(client, session_id=None)['active']


async def test_pause_and_hand_back(desktop, client):
    shot = await desktop.tools['screenshot']({'window_id': 101, 'include_elements': True})
    info, tree = [json.loads(item['text']) for item in shot['content'] if item['type'] == 'text']
    element = tree['elements'][2].split()[0]
    assert command(client, 'pause').is_success
    paused = status(client, panel=True)
    assert paused['mode'] == 'paused' and not paused.get('image')
    assert not abort.is_stopped('test') and not activity.paused('other')
    for name in ('screenshot', 'type', 'computer_batch', 'ui_tree', 'request_access'):
        result = await desktop.tools[name]({})
        assert not result.get('isError') and json.loads(result['content'][0]['text'])['code'] == 'USER_IN_CONTROL'
    assert command(client, 'resume').is_success
    for name, params in [('key', {'text': 'a'}), ('click_element', {'element_id': element}),
                         ('left_click', {'coordinate': [3, 3], 'screenshot_id': info['screenshot_id']})]:
        assert (await call(desktop, name, **params))['code'] == 'STALE_OBSERVATION'
    fresh = await call(desktop, 'screenshot', window_id=101)
    assert fresh['screenshot_id'] != info['screenshot_id']
    assert (await call(desktop, 'click_element', element_id=element))['code'] == 'STALE_OBSERVATION'
    assert command(client, 'pause').is_success
    assert command(client, 'resume', paused['control_id']).status_code == 409


@pytest.mark.parametrize('end', ['release', 'stop', 'complete', 'disable'])
async def test_end(desktop, client, monkeypatch, end):
    await call(desktop, 'screenshot', window_id=101)
    assert status(client, panel=True)['image']
    if end != 'disable':
        assert command(client, 'pause').is_success
    old = status(client)['control_id']
    if end == 'release':
        await call(desktop, 'release_control')
    elif end == 'stop':
        assert command(client, 'stop').is_success
    elif end == 'complete':
        abort.complete_turn('test', None)
    else:
        monkeypatch.setattr(api, 'set_system_setting', lambda *args: None)
        await api.set_enabled(api.SetEnabledRequest(enabled=False))
    assert not activity.paused('test') and not status(client, panel=True).get('image')
    assert command(client, 'resume', old).status_code == 409


async def test_pause_during_wait(desktop, client, monkeypatch):
    await call(desktop, 'focus_window', window_id=101, view=False)
    monkeypatch.setattr(safety, '_physical', time.monotonic())
    monkeypatch.setattr(background, 'QUIET', 30)
    task = asyncio.create_task(desktop.tools['key']({'text': 'a', 'view': False}))
    async with asyncio.timeout(2):
        while activity.snapshot()['mode'] != 'waiting':
            await asyncio.sleep(.01)
        assert (await asyncio.to_thread(command, client, 'pause')).is_success
        result = await task
    assert json.loads(result['content'][0]['text'])['code'] == 'USER_IN_CONTROL'
    assert not result.get('isError') and not desktop.native.focused


async def test_one_borrow(desktop, client, monkeypatch):
    await call(desktop, 'focus_window', window_id=101, view=False)
    monkeypatch.setattr(safety, '_physical', time.monotonic())
    monkeypatch.setattr(background, 'QUIET', 30)
    task = asyncio.create_task(call(desktop, 'key', text='a', view=False))
    async with asyncio.timeout(2):
        while activity.snapshot()['mode'] != 'waiting':
            await asyncio.sleep(.01)
        assert (await asyncio.to_thread(command, client, 'borrow')).is_success
        assert (await task)['route'] == 'borrowed'
    monkeypatch.setattr(background, 'WAIT', 0)
    assert (await call(desktop, 'key', text='b', view=False))['code'] == 'USER_BUSY'
    assert command(client, 'borrow').status_code == 409


def test_borrow_expires_and_real_input_cancels(monkeypatch):
    from types import SimpleNamespace
    activity.record(1, session_id='wait', mode='waiting')
    try:
        key = activity.snapshot('wait')['control_id']
        now = 10
        monkeypatch.setattr(activity, 'time', SimpleNamespace(monotonic=lambda: now))
        assert activity.allow_borrow('wait', key, 1)
        now += 4
        assert not activity.consume_borrow('wait', 1)
        assert activity.allow_borrow('wait', key, 1)
        assert not activity.consume_borrow('wait', 2)
        assert not activity.consume_borrow('wait', 1)
    finally:
        activity.finish('wait')


@pytest.mark.parametrize('action', ['type', 'left_click_drag', 'computer_batch'])
async def test_pause_during_input(desktop, client, monkeypatch, action):
    await call(desktop, 'screenshot', window_id=101)
    # Stop between input packets, outside the short per-packet abort fence.
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    original = safety.SafeInput.check
    packets = []
    monkeypatch.setattr(background.windows, 'unicode_available', lambda: True)
    monkeypatch.setattr(background.windows, 'send_text', lambda text: packets.append(text) or len(text)*2)

    def check(self):
        if packets or self.held:
            loop.call_soon_threadsafe(event.set)
            deadline = time.monotonic() + 3
            while not activity.paused('test') and time.monotonic() < deadline:
                original(self)
                time.sleep(.005)
        original(self)

    monkeypatch.setattr(safety.SafeInput, 'check', check)
    args = {'type': {'text': 'x'*300},
            'left_click_drag': {'start_coordinate': [30, 20], 'coordinate': [40, 20]},
            'computer_batch': {'actions': [{'action': 'type', 'text': 'x'*300},
                                           {'action': 'key', 'text': 'b'}]}}[action]
    task = asyncio.create_task(desktop.tools[action]({**args, 'view': False}))
    async with asyncio.timeout(4):
        await event.wait()
        assert (await asyncio.to_thread(command, client, 'pause')).is_success
        assert desktop.windows[1].foreground and desktop.mouse.position == (20, 20)
        result = await task
    assert not result.get('isError') and json.loads(result['content'][-1]['text'])['code'] == 'USER_IN_CONTROL'
    if action == 'left_click_drag':
        desktop.mouse.release.assert_called_once()
    else:
        assert packets == ['x'*64] and not desktop.keyboard.press.called
    assert 'xxxx' not in json.dumps(status(client, panel=True))


async def test_only_granted_window(desktop, client):
    from app.mcp.computer_use import access
    await call(desktop, 'screenshot', window_id=101)
    assert command(client, 'front').is_success
    assert desktop.native.focused == [101]
    access.revoke('test')
    assert command(client, 'front').status_code == 409


async def test_mirror_routes_to_owner_and_never_falls_back(desktop, client, monkeypatch):
    await call(desktop, 'screenshot', window_id=101)
    monkeypatch.setattr(api.control, 'owner_of', lambda session: 'remote')
    monkeypatch.setattr(api.desktop_live, '_active_worker', lambda device: True)
    peer = AsyncMock(return_value={'ok': True})
    monkeypatch.setattr(api.control, 'call', peer)
    assert command(client, 'pause', 'other-turn').is_success
    peer.assert_awaited_once_with('remote', 'computer-panel', {
        'session_id': 'test', 'command': 'pause', 'control_id': 'other-turn'}, secure=True, timeout=6)
    peer.side_effect = TimeoutError
    assert client.get('status?session_id=test&panel=true').status_code == 503
    assert command(client, 'pause', 'other-turn').status_code == 503
    assert not activity.paused('test')


def test_late_uia_lookup_cannot_dispatch_after_handback(desktop):
    from app.mcp.computer_use import uia
    element = desktop.uia.trees[101][2]
    abandoned = []

    class Interrupted:
        def call(self, run, check, on_timeout):
            abandoned.append(run)
            raise abort.Aborted()

    with pytest.raises(abort.Aborted):
        uia.act(Interrupted(), 101, element, route_for=lambda _: 'toggle',
                value=None, check=lambda: None, on_dispatch=lambda: None)
    # A new generation has been installed, so the shared check passes now.
    with pytest.raises(abort.Aborted):
        abandoned[0](desktop.uia)
    assert not desktop.uia.performed


async def test_pause_does_not_survive_disable_or_touch_another_chat(desktop, client, monkeypatch):
    await call(desktop, 'screenshot', window_id=101)
    activity.record(1, session_id='other', mode='working')
    assert command(client, 'pause').is_success
    assert activity.snapshot('other')['mode'] == 'working' and not abort.is_stopped('other')
    monkeypatch.setattr(api, 'set_system_setting', lambda *args: None)
    await api.set_enabled(api.SetEnabledRequest(enabled=False))
    assert not activity.paused('test') and not activity.snapshot('test')['active']


async def test_preview_cookie_and_call_mode(desktop, client, monkeypatch):
    await call(desktop, 'screenshot', window_id=101)
    key = status(client)['control_id']
    with monkeypatch.context() as preview:
        preview.setattr(api.preview_access, 'grant', lambda request: object())
        assert client.get('status?session_id=test&panel=true').status_code == 403
        assert command(client, 'pause', key).status_code == 403
        assert client.post('stop').status_code == 403
    monkeypatch.setattr(api.talk_control, 'voice_activity', lambda sid: True)
    current = status(client, panel=True)
    assert current['voice_control'] and not current['control_id'] and not current['image']
    assert command(client, 'pause', key).status_code == 409
