import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import { tick } from 'svelte';
const stores = vi.hoisted(() => ({ active: null as any, layout: null as any, sessions: null as any, call: null as any }));
const controls = vi.hoisted(() => ({ toggleMic: vi.fn(), toggleAgent: vi.fn(), hangup: vi.fn(), reconcileVoiceCall: vi.fn(), showCallNotice: vi.fn() }));
const desk = vi.hoisted(() => ({ bridge: { voiceCall: undefined as any } }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: stores.active }));
vi.mock('$lib/stores/layout.svelte', () => ({ layout: stores.layout }));
vi.mock('$lib/stores/app-data.svelte', () => ({ sessions: stores.sessions }));
vi.mock('$lib/services/desktop', () => ({ desktop: desk.bridge }));
vi.mock('$lib/services/voiceCall', () => ({ ...controls, voiceCallState: stores.call, MIC_PROBLEM_LABEL: 'Microphone not reaching the call',
	isCallSurfaceActive: (s: any, id: string) => !!id && s.sessionId === id && ['live', 'connecting', 'reconnecting'].includes(s.status) }));
const video = vi.hoisted(() => ({ state: null as any, stopVideo: vi.fn() }));
vi.mock('$lib/services/voiceVideo', () => ({ voiceVideoState: video.state, stopVideo: video.stopVideo }));
video.state = writable({ phase: 'off', source: null });
stores.active = writable({ sessionId: 'other' });
stores.layout = writable({ activeView: { type: 'session' } });
stores.sessions = writable([{ id: 'owner', title: 'Fix voice tools' }]);
stores.call = writable({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false });
const { default: ActiveVoiceCallBar } = await import('./ActiveVoiceCallBar.svelte');
afterEach(() => {
	cleanup();
	vi.clearAllMocks();
	vi.restoreAllMocks();
	localStorage.clear();
	desk.bridge.voiceCall = undefined;
	stores.call.set({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false });
	stores.active.set({ sessionId: 'other' });
	video.state.set({ phase: 'off', source: null });
});

describe('call video on other pages', () => {
	it('keeps the video Stop on every page, and on screen even with the controls popped out', async () => {
		render(ActiveVoiceCallBar, { onReturn: vi.fn() });
		expect(screen.queryByRole('button', { name: /Stop camera|Stop sharing screen/ })).toBeNull();
		video.state.set({ phase: 'sharing', source: 'screen' });
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Stop sharing screen' }));
		expect(video.stopVideo).toHaveBeenCalledOnce();
		cleanup();
		const bridge = { open: vi.fn(async () => true), update: vi.fn(), close: vi.fn(), onCommand: vi.fn(() => () => {}), onClosed: vi.fn(() => () => {}) };
		desk.bridge.voiceCall = bridge;
		video.state.set({ phase: 'off', source: null });
		render(ActiveVoiceCallBar, { onReturn: vi.fn() });
		await fireEvent.click(screen.getByRole('button', { name: 'Pop out call controls' }));
		await tick();
		expect(screen.queryByTestId('active-voice-call-bar')).toBeNull();
		video.state.set({ phase: 'starting', source: 'camera' });
		await tick();
		expect(screen.getByRole('button', { name: 'Bring call controls back' })).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Stop camera' }));
		expect(video.stopVideo).toHaveBeenCalledTimes(2);
		// No Stop for a call that is over.
		stores.call.set({ sessionId: 'owner', status: 'ended', micMuted: false, agentMuted: false });
		await tick();
		expect(screen.queryByRole('button', { name: 'Stop camera' })).toBeNull();
	});
});

describe('global voice call bar', () => {
	it('returns to the owner and exposes owner controls from another page', async () => {
		stores.active.set({ sessionId: 'other' });
		const onReturn = vi.fn();
		render(ActiveVoiceCallBar, { onReturn });
		await fireEvent.click(screen.getByRole('button', { name: /Fix voice tools/ }));
		expect(onReturn).toHaveBeenCalledWith('owner');
		await fireEvent.click(screen.getByRole('button', { name: 'Mute microphone' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Mute speaker' }));
		await fireEvent.click(screen.getByRole('button', { name: 'End voice call' }));
		expect(controls.toggleMic).toHaveBeenCalledTimes(1);
		expect(controls.toggleAgent).toHaveBeenCalledTimes(1);
		expect(controls.hangup).toHaveBeenCalledTimes(1);
	});
	it('mirrors the call into the Android call notification and acts on its buttons', async () => {
		const postMessage = vi.fn();
		const win = window as unknown as { shuffleShell?: unknown };
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://worker.test', token: 'test', native: { platform: 'android', bridge: 1, capabilities: ['voice-call-controls'] } };
		win.shuffleShell = { postMessage };
		const press = (command: string) => window.dispatchEvent(new CustomEvent('shufflevoicecall', { detail: { command } }));
		try {
			stores.call.set({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false, startedAt: 1700000000000 });
			render(ActiveVoiceCallBar, { onReturn: vi.fn() });
			await tick();
			expect(postMessage).toHaveBeenLastCalledWith(JSON.stringify({ type: 'voice-call-state', status: 'live', muted: false, since: 1700000000000, title: 'Fix voice tools' }));
			press('unmute');
			expect(controls.toggleMic).not.toHaveBeenCalled();
			press('mute');
			expect(controls.toggleMic).toHaveBeenCalledTimes(1);
			stores.call.set({ sessionId: 'owner', status: 'live', micMuted: true, agentMuted: false, startedAt: 1700000000000 });
			await tick();
			expect(JSON.parse(postMessage.mock.lastCall![0]).muted).toBe(true);
			press('unmute');
			expect(controls.toggleMic).toHaveBeenCalledTimes(2);
			press('notifications-off');
			expect(controls.showCallNotice).toHaveBeenCalledWith(expect.stringContaining('Notifications are off'));
			press('hangup');
			expect(controls.hangup).toHaveBeenCalledTimes(1);
			const sent = postMessage.mock.calls.length;
			stores.call.set({ sessionId: 'owner', status: 'ended', micMuted: false, agentMuted: false });
			await tick();
			press('hangup');
			expect(controls.hangup).toHaveBeenCalledTimes(1);
			expect(postMessage).toHaveBeenCalledTimes(sent);
		} finally { delete win.shuffleShell; delete window.__SHUFFLE_MOBILE__; }
	});
	it('reconciles on visibility return without starting another call', async () => {
		render(ActiveVoiceCallBar, { onReturn: vi.fn() });
		Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
		document.dispatchEvent(new Event('visibilitychange'));
		expect(controls.reconcileVoiceCall).toHaveBeenCalledTimes(1);
		cleanup();
		document.dispatchEvent(new Event('visibilitychange'));
		expect(controls.reconcileVoiceCall).toHaveBeenCalledTimes(1);
	});
});

describe('desktop pop-out', () => {
	function fakeBridge() {
		const listeners = { command: null as null | ((c: string) => void), closed: null as null | (() => void) };
		const bridge = {
			open: vi.fn(async (_state: unknown) => true),
			update: vi.fn(),
			close: vi.fn(),
			onCommand: vi.fn((l: (c: string) => void) => { listeners.command = l; return () => { listeners.command = null; }; }),
			onClosed: vi.fn((l: () => void) => { listeners.closed = l; return () => { listeners.closed = null; }; })
		};
		desk.bridge.voiceCall = bridge;
		return { bridge, listeners };
	}

	it('hands the same call to the window, runs its buttons here, and docks back when it closes', async () => {
		const { bridge, listeners } = fakeBridge();
		const onReturn = vi.fn();
		render(ActiveVoiceCallBar, { onReturn });
		await fireEvent.click(screen.getByRole('button', { name: 'Pop out call controls' }));
		expect(bridge.open).toHaveBeenCalledWith({ label: 'Voice call · live', title: 'Fix voice tools', micMuted: false, agentMuted: false, micProblem: false });
		await tick();
		expect(screen.queryByTestId('active-voice-call-bar')).toBeNull();

		stores.call.set({ sessionId: 'owner', status: 'live', micMuted: true, agentMuted: false });
		await tick();
		expect(bridge.update).toHaveBeenLastCalledWith(expect.objectContaining({ micMuted: true }));

		listeners.command!('toggle-mic');
		listeners.command!('toggle-agent');
		listeners.command!('hangup');
		listeners.command!('return');
		expect(controls.toggleMic).toHaveBeenCalledTimes(1);
		expect(controls.toggleAgent).toHaveBeenCalledTimes(1);
		expect(controls.hangup).toHaveBeenCalledTimes(1);
		expect(onReturn).toHaveBeenCalledWith('owner');

		listeners.closed!();
		await tick();
		expect(screen.getByTestId('active-voice-call-bar')).toBeTruthy();
	});

	it('can bring the controls back from inside the app without a native close event or a hangup', async () => {
		const { bridge } = fakeBridge();
		render(ActiveVoiceCallBar, { onReturn: vi.fn() });
		await fireEvent.click(screen.getByRole('button', { name: 'Pop out call controls' }));
		stores.active.set({ sessionId: 'owner' });
		await tick();
		expect(screen.getByRole('button', { name: 'Bring call controls back' })).toBeTruthy();
		stores.active.set({ sessionId: 'other' });
		await tick();
		expect(bridge.close).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Bring call controls back' }));
		expect(bridge.close).toHaveBeenCalledTimes(1);
		expect(screen.getByRole('button', { name: 'Mute microphone' })).toBeTruthy();
		expect(controls.hangup).not.toHaveBeenCalled();
	});

	it('closes the window when the call ends, and stays docked when the shell refuses', async () => {
		const { bridge } = fakeBridge();
		render(ActiveVoiceCallBar, { onReturn: vi.fn() });
		await fireEvent.click(screen.getByRole('button', { name: 'Pop out call controls' }));
		await tick();
		stores.call.set({ sessionId: 'owner', status: 'idle', micMuted: false, agentMuted: false });
		await tick();
		expect(bridge.close).toHaveBeenCalledTimes(1);

		stores.call.set({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false });
		bridge.open.mockResolvedValueOnce(false);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Pop out call controls' }));
		await tick();
		expect(screen.getByTestId('active-voice-call-bar')).toBeTruthy();
	});
});
