"""Desktop handover through the same SDK and routes the chat uses. No native input."""
import asyncio
import json
import threading
import time
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api import computer_use as api, sessions_helpers
from app.api.auth import require_auth
from app.mcp.computer_use import abort, activity, background, safety, uia
from app.mcp.sdk_compat import patch_sdk_server
from tests.mcp.test_computer_use_background import call, desktop as desktop


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    def owner(request: Request):
        request.state.is_admin = True
        return 'owner'

    app.dependency_overrides[require_auth] = owner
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
    assert not status(client)['can_authorize']
    for action in ('resume', 'borrow'):
        assert command(client, action, opened['control_id']).status_code == 403
    for token in ('preview:test', 'api_key:restricted'):
        client.app.dependency_overrides[require_auth] = lambda: token
        # Routine polling cannot reveal ownership, activity or even existence.
        public = status(client, session_id=None)
        assert status(client) == status(client, session_id='unknown') == public
        assert not any(public[name] for name in ('active', 'app', 'chat_title', 'recent', 'image', 'control_id'))
        assert client.get('status?session_id=test&panel=true').status_code == 403
        assert command(client, 'pause', opened['control_id']).status_code == 403
        assert not status(client, session_id=None)['active']


async def test_foreground_escape_returns_on_handback(desktop, client):
    activity.record(1, session_id='test', mode='foreground')
    assert status(client)['escape_available']
    assert command(client, 'pause').is_success
    assert not status(client)['escape_available']
    assert command(client, 'resume').is_success
    resumed = status(client)
    assert resumed['mode'] == 'foreground' and resumed['escape_available']


async def test_pause_and_hand_back(desktop, client):
    shot = await desktop.tools['screenshot']({'window_id': 101, 'include_elements': True})
    info, tree = [json.loads(item['text']) for item in shot['content'] if item['type'] == 'text']
    element = tree['elements'][2].split()[0]
    assert command(client, 'pause').is_success
    paused = status(client, panel=True)
    assert paused['mode'] == 'paused' and not paused.get('image')
    assert not paused['escape_available']
    assert safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
    assert activity.paused('test') and not abort.is_stopped('test') and not activity.paused('other')
    for name in ('screenshot', 'type', 'computer_batch', 'ui_tree', 'request_access'):
        result = await desktop.tools[name]({})
        assert not result.get('isError') and json.loads(result['content'][0]['text'])['code'] == 'USER_IN_CONTROL'
    assert command(client, 'resume').is_success
    assert not status(client)['escape_available']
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
        from app.mcp.computer_use import access, overlay
        released = await desktop.tools['release_control']({})
        assert not released.get('isError') and access.is_granted('test')
        for name in ('request_access', 'screenshot', 'type'):
            assert (await call(desktop, name))['code'] == 'USER_IN_CONTROL'
        paused = status(client, panel=True)
        assert paused['control_id'] == old and paused['mode'] == 'paused' and not paused['image']
        assert overlay.chat_label(paused['mode'], 'Notes') == 'Paused. You have control'
        abort.complete_turn('test', None)
    elif end == 'stop':
        assert command(client, 'stop').is_success
    elif end == 'complete':
        abort.complete_turn('test', None)
    else:
        monkeypatch.setattr(api, 'set_system_setting', lambda *args: None)
        await api.set_enabled(api.SetEnabledRequest(enabled=False))
    assert not activity.paused('test') and not status(client, panel=True).get('image')
    assert command(client, 'resume', old).status_code == 409


async def test_hand_back_finishes_a_paused_release(desktop, client):
    from app.mcp.computer_use import access

    await call(desktop, 'screenshot', window_id=101)
    assert command(client, 'pause').is_success
    paused = status(client)
    assert (await call(desktop, 'release_control'))['action'] == 'release_control'
    assert activity.active_sessions() == ['test']
    assert command(client, 'resume', 'stale').status_code == 409
    assert (await call(desktop, 'request_access'))['code'] == 'USER_IN_CONTROL'
    assert command(client, 'resume', paused['control_id']).is_success
    assert not status(client)['active'] and not activity.active_sessions()
    assert access.is_granted('test') and not abort.is_stopped('test')
    assert command(client, 'resume', paused['control_id']).status_code == 409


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


@pytest.mark.parametrize('end', ['complete', 'escape', 'cancel'])
async def test_escape_during_allowed_borrow(desktop, client, monkeypatch, end):
    await call(desktop, 'focus_window', window_id=101, view=False)
    monkeypatch.setattr(safety, '_physical', time.monotonic())
    monkeypatch.setattr(background, 'QUIET', 30)
    task = asyncio.create_task(call(desktop, 'hold_key', text='a', duration=.5, view=False))
    async with asyncio.timeout(3):
        while activity.snapshot()['mode'] != 'waiting':
            await asyncio.sleep(.01)
        assert not status(client)['escape_available']
        assert command(client, 'borrow').is_success
        while not desktop.keyboard.press.called:
            if task.done():
                pytest.fail(str(await task))
            await asyncio.sleep(.01)
        armed = status(client, panel=True)
        assert armed['mode'] == 'borrowing' and armed['escape_available']
        if end == 'escape':
            activity.record(1, session_id='other', mode='working')
            try:
                assert safety._win32_event_filter(0x100, SimpleNamespace(time=1, flags=0, vkCode=27))
                assert abort.stop_reason('test') == 'escape'
                assert activity.active_sessions() == ['other'] and not abort.is_stopped('other')
            finally:
                activity.finish('other')
        elif end == 'cancel':
            abort.cancel_inflight('test')
        result = await task
    assert not status(client, panel=True)['escape_available']
    assert abort.is_stopped('test') == (end == 'escape')
    assert result['success'] == (end == 'complete')
    desktop.keyboard.release.assert_called_once()
    assert desktop.native.focused == [101, 202]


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
    monkeypatch.setattr(background, 'WAIT', .5)
    second = asyncio.create_task(call(desktop, 'key', text='b', view=False))
    async with asyncio.timeout(2):
        while activity.snapshot()['mode'] != 'waiting':
            await asyncio.sleep(.01)
        old = status(client)['control_id']
        assert (await second)['code'] == 'USER_BUSY'
    # The old wait already ended. A delayed click authorizes just the next one.
    monkeypatch.setattr(background, 'WAIT', 0)
    assert command(client, 'borrow', old).is_success
    assert (await call(desktop, 'key', text='c', view=False))['route'] == 'borrowed'
    assert (await call(desktop, 'key', text='d', view=False))['code'] == 'USER_BUSY'
    assert command(client, 'borrow', old).status_code == 409
    assert command(client, 'borrow', 'other-target').status_code == 409


def test_borrow_expires_and_real_input_cancels(monkeypatch):
    activity.record(1, session_id='wait', mode='waiting')
    try:
        key = activity.snapshot('wait')['control_id']
        now = 10
        monkeypatch.setattr(activity, 'time', SimpleNamespace(monotonic=lambda: now))
        assert activity.allow_borrow('wait', key, 1)
        now += 4
        assert not activity.consume_borrow('wait', 1)
        assert not activity.allow_borrow('wait', key, 1)
        assert activity.allow_borrow('wait', activity.snapshot('wait')['control_id'], 1)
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
        assert desktop.native.focused == [101, 202]
        assert not status(client)['escape_available']
        result = await task
    assert not result.get('isError') and json.loads(result['content'][-1]['text'])['code'] == 'USER_IN_CONTROL'
    if action == 'left_click_drag':
        desktop.mouse.release.assert_called_once()
    else:
        assert packets == ['x'*64] and not desktop.keyboard.press.called
    assert 'xxxx' not in json.dumps(status(client, panel=True))


@pytest.mark.parametrize('action', ['pause', 'stop'])
async def test_safety_buttons_survive_target_change_and_two_viewers(desktop, client, action):
    await call(desktop, 'screenshot', window_id=101)
    old = status(client, panel=True)['control_id']
    activity.record(1, session_id='test', mode='waiting')
    assert status(client)['control_id'] != old
    assert command(client, action, old).is_success
    current = status(client)
    assert client.post('control', json={'session_id': 'test', 'command': action}).is_success
    assert status(client)['control_id'] == current['control_id']
    if action == 'pause':
        assert current['mode'] == 'paused'
        assert command(client, 'resume', old).status_code == 409
    else:
        assert not current['active'] and abort.is_stopped('test')


@pytest.mark.parametrize('action', ['pause', 'stop'])
async def test_safety_click_after_release(desktop, client, action):
    await call(desktop, 'screenshot', window_id=101)
    old = status(client)['control_id']
    await call(desktop, 'release_control')
    assert command(client, action, old).is_success
    assert activity.paused('test') if action == 'pause' else abort.is_stopped('test')


async def test_zoom_keeps_window_frame(desktop, client):
    shot = await call(desktop, 'screenshot', window_id=101)
    frame = status(client, panel=True)
    result = await desktop.tools['zoom']({'screenshot_id': shot['screenshot_id'], 'region': [0, 0, 35, 30]})
    assert not result.get('isError'), result['content'][0]
    assert status(client, panel=True)['image'] == frame['image']


async def test_local_indicator_only_names_readable_chats(desktop, client, monkeypatch):
    await call(desktop, 'screenshot', window_id=101)
    monkeypatch.setattr(sessions_helpers.database, 'get_session', lambda sid: {'id': sid, 'title': 'Invoices'})
    assert not status(client, session_id='other')['active']
    local = status(client, session_id=None)
    assert local['active'] and local['chat_title'] == 'Invoices' and not local['image']
    from fastapi import HTTPException
    monkeypatch.setattr(sessions_helpers, 'require_transcript_session', AsyncMock(side_effect=HTTPException(403)))
    hidden = status(client, session_id=None)
    assert not hidden['escape_available']
    assert hidden['active'] and not hidden['chat_title'] and not hidden['app'] and not hidden['apps']
    assert client.post('stop').is_success and abort.is_stopped('test')


async def test_approved_task_stop(desktop, client, monkeypatch, tmp_path):
    from tests.mcp import test_chat_control as control
    for chat in control.chat.__wrapped__(desktop, monkeypatch):
        await control.approve(chat, tmp_path, monkeypatch, voice=False)
        assert (await call(desktop, 'request_access', **control.ARGS))['granted_apps'] == ['Notepad']
        active = status(client, panel=True)
        assert active['voice_control'] and active['approved_task']
        assert not active['control_id'] and not active['can_front']
        assert client.post('control', json={'session_id': 'test', 'command': 'stop'}).is_success
        assert abort.is_stopped('test') and not api.talk_control.voice_activity('test')
        assert not status(client)['active']


@pytest.mark.parametrize('mode', ['working', 'waiting', 'borrowing', 'foreground', 'paused'])
async def test_front_when_idle_or_paused_only(desktop, client, mode):
    await call(desktop, 'screenshot', window_id=101)
    window = activity.snapshot('test')['window']
    if mode == 'paused':
        assert command(client, 'pause').is_success
    else:
        activity.record(1, session_id='test', window=window, mode=mode)
    state = status(client, panel=True)
    assert state['can_front'] == (mode == 'paused')
    assert command(client, 'front', state['control_id']).is_success == state['can_front']
    activity.idle('test')
    assert status(client)['can_front'] and command(client, 'front', state['control_id']).is_success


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
        assert status(client) == status(client, session_id=None)
        assert client.get('status?session_id=test&panel=true').status_code == 403
        assert command(client, 'pause', key).status_code == 403
        assert client.post('stop').status_code == 403
    monkeypatch.setattr(api.talk_control, 'voice_activity', lambda sid: True)
    current = status(client, panel=True)
    assert current['voice_control'] and not current['control_id'] and not current['image']
    assert command(client, 'pause', key).status_code == 409


@pytest.fixture
async def cut_call(desktop, monkeypatch):
    """Begin a call as each engine does and get what cuts it: the native engine
    cancels it, Claude Code closes its connection ("Send now", Stop)."""
    from app.core.provider.fluid_tool_bridge import register_recorded_sdk_servers
    from app.mcp import computer_use_sdk as sdk
    from fluid.tools.mcp.bundled_server import serve_registry_socket
    from fluid.tools.registry import ToolCtx, ToolRegistry

    monkeypatch.setattr('app.mcp.sdk_compat.patch_sdk_server', patch_sdk_server)
    registry, servers, cancel, cancelled = ToolRegistry(), [], abort.cancel_inflight, asyncio.Event()
    register_recorded_sdk_servers(registry, {'computer-use': sdk.create_computer_use_server(enabled=True, session_id='test')})

    def invalidate(*args, **kwargs):
        begin.go_on.set()  # the held input has the short input fence, which the cut waits for on this loop
        cancel(*args, **kwargs)
        cancelled.set()

    async def act(name, **args):
        return json.JSONDecoder().raw_decode((await registry.dispatch(f'mcp__computer-use__{name}', args)).text)[0]

    async def begin(lane, name, args):
        name = f'mcp__computer-use__{name}'
        if lane == 'native':
            cut = asyncio.create_task(registry.dispatch(name, args)).cancel
        else:
            servers.append(await serve_registry_socket(registry, 'tcp:127.0.0.1:0', ToolCtx(), token='tok'))
            _, writer = await asyncio.open_connection(*servers[-1].sockets[0].getsockname()[:2])
            writer.write(json.dumps({'op': 'call', 'name': name, 'arguments': args, 'token': 'tok'}).encode() + b'\n')
            cut = writer.close

        async def end():
            cut()
            await asyncio.wait_for(cancelled.wait(), 5)
        return end

    begin.act, begin.go_on = act, threading.Event()
    monkeypatch.setattr(abort, 'cancel_inflight', invalidate)
    yield begin
    for server in servers:
        server.close()


async def lock_free():
    async with asyncio.timeout(5):
        while not safety.DESKTOP_LOCK.acquire(blocking=False):
            await asyncio.sleep(.01)
        safety.DESKTOP_LOCK.release()


@pytest.mark.parametrize('lane', ['native', 'claude-code'])
@pytest.mark.parametrize('panel', ['pause', 'stop'])
@pytest.mark.parametrize('first', ['panel', 'cut'])
async def test_send_now_and_the_panel_end_one_action_together(desktop, client, cut_call, lane, panel, first):
    """The user takes over, or stops, in the panel as "Send now" cuts the click
    in progress. Nothing more is sent, the mouse and the focus go back, and what
    the panel said stays so."""
    act, pressed = cut_call.act, threading.Event()
    desktop.mouse.press.side_effect = lambda *args: (pressed.set(), cut_call.go_on.wait(5))
    click = {'action': 'left_click', 'coordinate': [30, 15]}
    shot = await act('screenshot', window_id=101)
    end = await cut_call(lane, 'computer_batch', {'actions': [click, click], 'view': False})
    assert await asyncio.to_thread(pressed.wait, 5)

    async def press_panel():
        return await asyncio.to_thread(client.post, 'control', json={'session_id': 'test', 'command': panel})

    both = [press_panel, end] if first == 'panel' else [end, press_panel]
    running = asyncio.create_task(both[0]())
    await asyncio.sleep(.02)
    await asyncio.gather(running, both[1]())
    await lock_free()
    assert desktop.mouse.press.call_count == 1 and desktop.mouse.position == (20, 20)
    assert desktop.native.focused[-1] == 202
    desktop.mouse.press.side_effect = None
    if panel == 'stop':
        assert abort.is_stopped('test') and abort.stop_reason('test') == 'user' and not status(client)['active']
        return
    paused = status(client)
    assert activity.paused('test') and not abort.is_stopped('test') and paused['mode'] == 'paused'
    assert (await act('left_click', coordinate=[30, 15]))['code'] == 'USER_IN_CONTROL'
    assert command(client, 'resume', paused['control_id']).is_success
    old = await act('left_click', coordinate=[30, 15], screenshot_id=shot['screenshot_id'])
    assert old['code'] == 'STALE_OBSERVATION'
    await act('screenshot', window_id=101)
    assert (await act('left_click', coordinate=[30, 15], view=False))['success']


@pytest.mark.parametrize('lane', ['native', 'claude-code'])
async def test_send_now_after_hand_back_still_asks_for_a_new_look(desktop, client, cut_call, monkeypatch, lane):
    """The first look after a hand back is cut: control stays with the agent, which looks again first."""
    act = cut_call.act
    await act('screenshot', window_id=101)
    assert command(client, 'pause').is_success and command(client, 'resume').is_success
    looking, guard = threading.Event(), safety.SafeInput.check

    def check(self):
        looking.set()
        cut_call.go_on.wait(5)
        guard(self)

    with monkeypatch.context() as held:
        held.setattr(safety.SafeInput, 'check', check)
        end = await cut_call(lane, 'screenshot', {'window_id': 101})
        assert await asyncio.to_thread(looking.wait, 5)
        await end()
        await lock_free()
    assert not activity.paused('test') and not abort.is_stopped('test') and activity.needs_view('test')
    assert (await act('key', text='a', view=False))['code'] == 'STALE_OBSERVATION'
    await act('screenshot', window_id=101)
    assert (await act('key', text='a', view=False))['success']


async def test_the_chats_stop_ends_a_take_over(desktop, client):
    """Stop in the chat while the user has control: no pause and no late hand back outlive the turn."""
    from app.mcp.computer_use import access

    await call(desktop, 'screenshot', window_id=101)
    assert command(client, 'pause').is_success
    key = status(client)['control_id']
    abort.request_stop('test', reason=abort.interrupt_reason('user_stop'))
    abort.complete_turn('test', None)
    assert not activity.paused('test') and not activity.active_sessions()
    assert command(client, 'resume', key).status_code == 409
    assert command(client, 'stop').is_success and abort.stop_reason('test') == 'interrupt:user_stop'
    abort.resume('test')  # the next turn, which asks for the app again
    access.grant('test', ['Notepad'])
    assert not activity.paused('test')
    assert (await call(desktop, 'screenshot', window_id=101))['success']


@pytest.mark.parametrize('end', ['pause', 'stop'])
async def test_no_settled_screen_is_taken_once_the_panel_ended_the_action(desktop, client, end):
    """The step's screen is taken after its last action: not while the user has control or after a stop."""
    from fluid.tools.registry import StepView, current_step_view

    await call(desktop, 'screenshot', window_id=101)
    step = StepView()
    token = current_step_view.set(step)
    try:
        assert (await call(desktop, 'left_click', coordinate=[30, 15]))['success'] and step.capture
    finally:
        current_step_view.reset(token)
    assert command(client, end).is_success
    settled = await asyncio.wait_for(step.capture(), 5)
    assert not settled.images and json.loads(settled.text)['view_missing']
    assert activity.paused('test') == (end == 'pause')


@pytest.mark.parametrize('leaves', [True, False])
@pytest.mark.parametrize('what', ['batch', 'drag', 'element'])
async def test_a_call_sends_nothing_after_its_client_left(desktop, cut_call, monkeypatch, what, leaves):
    """Claude Code only closes the connection of a call that was cut. The call
    looks for itself before each input: the loop's own look comes too late here."""
    monkeypatch.setattr('fluid.tools.mcp.bundled_server._GONE_POLL_SECONDS', 60)
    started, points = asyncio.Event(), []
    loop, sample = asyncio.get_running_loop(), safety.SafeInput.move

    def begun(*_):
        loop.call_soon_threadsafe(started.set)

    def move(inputs, point):
        points.append(tuple(point))
        sample(inputs, point)

    monkeypatch.setattr(safety.SafeInput, 'move', move)
    await cut_call.act('screenshot', window_id=101)
    if what == 'batch':
        sleep = safety.SafeInput.sleep

        def wait(inputs, seconds):
            if seconds == .3:
                begun()
            sleep(inputs, seconds)

        monkeypatch.setattr(safety.SafeInput, 'sleep', wait)
        name, args = 'computer_batch', {'actions': [{'action': 'wait', 'duration': .3}, {'action': 'key', 'text': 'a'}]}
    elif what == 'drag':
        desktop.mouse.press.side_effect = begun
        name, args = 'left_click_drag', {'start_coordinate': [5, 5], 'coordinate': [30, 15], 'duration': .4}
    else:
        tree = await cut_call.act('ui_tree', window_id=101)

        def find():
            begun()
            time.sleep(.3)

        desktop.uia.on_find = find
        monkeypatch.setattr(uia, '_POLL_S', 5)  # only UI Automation's own thread looks
        name, args = 'click_element', {'element_id': tree['elements'][2].split()[0]}
    end = await cut_call('claude-code', name, {**args, 'view': False})
    await asyncio.wait_for(started.wait(), 5)
    if leaves:
        with suppress(TimeoutError):
            await end()
    await asyncio.sleep(.6)
    await lock_free()

    keys = [c.args[0] for c in desktop.keyboard.press.call_args_list]
    if what == 'batch':
        assert keys == ([] if leaves else ['a'])
    elif what == 'drag':
        # Cancelled in the app (Escape) before the button is let go, not dropped half way.
        assert desktop.mouse.press.call_count == 1 and desktop.mouse.release.called
        assert (keys, len(points) > 20) == ((['esc'], False) if leaves else ([], True))
    else:
        assert len(desktop.uia.performed) == (0 if leaves else 1)
    assert desktop.mouse.position == (20, 20) and not abort.is_stopped('test')
    desktop.mouse.press.side_effect = desktop.uia.on_find = None
    await cut_call.act('screenshot', window_id=101)
    assert (await cut_call.act('key', text='b', view=False))['success']
