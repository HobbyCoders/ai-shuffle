/** The voice island for a call in another chat or page. Dictation: VoiceIsland.dictation.test.ts. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import { tick } from 'svelte';
const stores = vi.hoisted(() => ({ active: null as any, layout: null as any, sessions: null as any, call: null as any, stt: null as any, draft: null as any, home: { open: false } }));
const controls = vi.hoisted(() => ({ toggleMic: vi.fn(), toggleAgent: vi.fn(), hangup: vi.fn(), reconcileVoiceCall: vi.fn(), showCallNotice: vi.fn(), togglePcAudio: vi.fn() }));
const dictation = vi.hoisted(() => ({ cancelVoiceInput: vi.fn(), clearError: vi.fn(), triggerToggle: vi.fn() }));
const desk = vi.hoisted(() => ({ bridge: { voiceCall: undefined as any } }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: stores.active }));
vi.mock('$lib/stores/layout.svelte', () => ({ layout: stores.layout }));
vi.mock('$lib/stores/app-data.svelte', () => ({ sessions: stores.sessions }));
vi.mock('$lib/navigation/phone-home.svelte', () => ({ phoneHome: stores.home }));
vi.mock('$lib/services/desktop', () => ({ desktop: desk.bridge }));
vi.mock('$lib/services/composerDictation', () => ({ composerDictation: stores.draft }));
vi.mock('$lib/services/globalStt', async () => {
	const { writable } = await import('svelte/store');
	return { ...dictation, globalSttState: stores.stt, globalSttAudio: writable({ level: 0, bands: [] }), globalSttUpload: writable(null) };
});
vi.mock('$lib/services/voiceCall', () => ({ ...controls, voiceCallState: stores.call, MIC_PROBLEM_LABEL: 'Microphone not reaching the call',
	isCallSurfaceActive: (s: any, id: string) => !!id && s.sessionId === id && ['live', 'connecting', 'reconnecting'].includes(s.status) }));
const video = vi.hoisted(() => ({ state: null as any, stopVideo: vi.fn() }));
vi.mock('$lib/services/voiceVideo', () => ({ voiceVideoState: video.state, stopVideo: video.stopVideo }));

const LIVE = { sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false };
const QUIET = { source: 'global', isPreparing: false, isRecording: false, isTranscribing: false, error: null, mode: 'idle', partial: '', segments: [] };
video.state = writable({ phase: 'off', source: null });
stores.active = writable({ sessionId: 'other' });
stores.layout = writable({ activeView: { type: 'session' } });
stores.sessions = writable([{ id: 'owner', title: 'Fix voice tools' }]);
stores.call = writable(LIVE);
stores.stt = writable(QUIET);
stores.draft = writable(null);
const { default: VoiceIsland } = await import('./VoiceIsland.svelte');

const show = (onReturn = vi.fn()) => { render(VoiceIsland, { onReturn }); return onReturn; };
const pill = () => screen.getByRole('button', { name: /Fix voice tools|Goes to/ });
const openIsland = () => fireEvent.click(pill());
const button = (name: string) => screen.getByRole('button', { name });

beforeEach(() => stores.call.set(LIVE));
afterEach(() => {
	cleanup();
	vi.clearAllMocks();
	vi.restoreAllMocks();
	vi.useRealTimers();
	localStorage.clear();
	document.body.replaceChildren();
	desk.bridge.voiceCall = undefined;
	stores.home.open = false;
	stores.stt.set(QUIET);
	stores.active.set({ sessionId: 'other' });
	stores.layout.set({ activeView: { type: 'session' } });
	video.state.set({ phase: 'off', source: null });
});

describe('the closed pill', () => {
	it.each([
		['Talking', {}],
		['Muted', { micMuted: true }],
		['No mic', { micProblem: true }],
		['Connecting', { status: 'connecting' }],
		['Reconnecting', { status: 'reconnecting' }],
		['PC control', { computerControl: true }]
	])('says %s in one word, with the chat for a screen reader', async (word, state) => {
		stores.call.set({ ...LIVE, ...state });
		show();
		expect(pill().textContent).toContain(word);
		expect(pill().getAttribute('aria-expanded')).toBe('false');
		expect(screen.queryByRole('button', { name: 'End voice call' })).toBeNull();
		expect(screen.getByTestId('voice-island').classList.contains('warn')).toBe(word === 'Muted' || word === 'No mic');
	});
	it('counts the time', async () => {
		vi.useFakeTimers();
		stores.call.set({ ...LIVE, startedAt: Date.now() - 61_000 });
		show();
		await vi.advanceTimersByTimeAsync(0);
		expect(pill().textContent).toContain('1:01');
		await vi.advanceTimersByTimeAsync(2000);
		expect(pill().textContent).toContain('1:03');
	});
	it('shows away from the chat only: another chat, another page, the phone home over it', async () => {
		stores.active.set({ sessionId: 'owner' });
		show();
		expect(screen.queryByTestId('voice-island')).toBeNull();
		stores.layout.set({ activeView: { type: 'settings' } });
		await tick();
		expect(pill()).toBeTruthy();
		cleanup();
		stores.layout.set({ activeView: { type: 'session' } });
		stores.home.open = true;
		show();
		expect(pill()).toBeTruthy();
	});
});

describe('opening and closing', () => {
	it('opens on a tap and closes on a tap on it, a tap outside or Escape', async () => {
		show();
		const page = document.body.appendChild(document.createElement('button'));
		for (const close of [() => openIsland(), () => fireEvent.pointerDown(page), () => fireEvent.keyDown(page, { key: 'Escape' })]) {
			await openIsland();
			expect(pill().getAttribute('aria-expanded')).toBe('true');
			await fireEvent.pointerDown(button('End voice call'));
			expect(button('End voice call')).toBeTruthy();
			await close();
			expect(pill().getAttribute('aria-expanded')).toBe('false');
			expect(screen.queryByRole('button', { name: 'End voice call' })).toBeNull();
		}
		expect(controls.hangup).not.toHaveBeenCalled();
	});
	it('gives the keyboard back to the pill when it closes over a focused button', async () => {
		show();
		await openIsland();
		button('Open chat').focus();
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(document.activeElement).toBe(pill());
	});
	it('returns to the chat and has every control', async () => {
		const onReturn = show();
		await openIsland();
		for (const name of ['Mute microphone', 'Mute speaker', 'End voice call']) await fireEvent.click(button(name));
		expect(controls.toggleMic).toHaveBeenCalledTimes(1);
		expect(controls.toggleAgent).toHaveBeenCalledTimes(1);
		expect(controls.hangup).toHaveBeenCalledTimes(1);
		stores.call.set({ ...LIVE, micMuted: true, agentMuted: true });
		await tick();
		expect(button('Unmute microphone').getAttribute('aria-pressed')).toBe('true');
		expect(button('Unmute speaker').getAttribute('aria-pressed')).toBe('true');
		await fireEvent.click(button('Open chat'));
		expect(onReturn).toHaveBeenCalledWith('owner');
	});
	it('explains a microphone problem and a call notice', async () => {
		stores.call.set({ ...LIVE, micProblem: true, notice: 'Could not change PC sound sharing.' });
		show();
		await openIsland();
		expect(screen.getAllByText('Microphone not reaching the call').length).toBeGreaterThan(0);
		expect(screen.getByText('Could not change PC sound sharing.')).toBeTruthy();
	});
	it('has PC sound instead of the speaker on a PC control call', async () => {
		stores.call.set({ ...LIVE, computerControl: true, model: (await import('$lib/constants/voice-engines')).ASTRA_CONTROL_MODEL });
		show();
		await openIsland();
		expect(screen.queryByRole('button', { name: 'Mute speaker' })).toBeNull();
		await fireEvent.click(button('Share PC sound with Astra'));
		expect(controls.togglePcAudio).toHaveBeenCalledOnce();
		await fireEvent.click(button('End call and stop PC control'));
		expect(controls.hangup).toHaveBeenCalledOnce();
	});
});

describe('call video on other pages', () => {
	it('keeps Stop one tap away while closed, open and popped out', async () => {
		show();
		expect(screen.queryByRole('button', { name: /Stop camera|Stop sharing screen/ })).toBeNull();
		video.state.set({ phase: 'sharing', source: 'screen' });
		await tick();
		expect(pill().getAttribute('aria-expanded')).toBe('false');
		await fireEvent.click(button('Stop sharing screen'));
		expect(video.stopVideo).toHaveBeenCalledTimes(1);
		await openIsland();
		await fireEvent.click(button('Stop sharing screen'));
		expect(video.stopVideo).toHaveBeenCalledTimes(2);
		cleanup();
		desk.bridge.voiceCall = { open: vi.fn(async () => true), update: vi.fn(), close: vi.fn(), onCommand: vi.fn(() => () => {}), onClosed: vi.fn(() => () => {}) };
		video.state.set({ phase: 'off', source: null });
		show();
		await openIsland();
		await fireEvent.click(button('Pop out call controls'));
		await tick();
		expect(screen.queryByTestId('voice-island')).toBeNull();
		video.state.set({ phase: 'starting', source: 'camera' });
		await tick();
		expect(button('Bring call controls back')).toBeTruthy();
		await fireEvent.click(button('Stop camera'));
		expect(video.stopVideo).toHaveBeenCalledTimes(3);
		// No Stop for a call that is over.
		stores.call.set({ ...LIVE, status: 'ended' });
		await tick();
		expect(screen.queryByRole('button', { name: 'Stop camera' })).toBeNull();
	});
});

describe('moving it', () => {
	const SAVED = 'voice-call-bar-position';
	beforeEach(() => {
		vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
			return (this.classList.contains('area') ? new DOMRect(0, 0, 1000, 800) : new DOMRect(400, 0, 200, 40));
		});
	});
	const pointer = (type: string, clientX: number, clientY: number) => {
		const event = new MouseEvent(type, { clientX, clientY, bubbles: true, button: 0 });
		Object.assign(event, { pointerId: 1, pointerType: 'touch' });
		return event;
	};
	async function drag(x: number, y: number) {
		pill().dispatchEvent(pointer('pointerdown', 410, 10));
		window.dispatchEvent(pointer('pointermove', x, y));
		window.dispatchEvent(pointer('pointerup', x, y));
		await tick();
	}
	it('is dragged by itself, keeps the spot, and the drag is not a tap', async () => {
		show();
		await drag(415, 12);
		expect(localStorage.getItem(SAVED)).toBeNull();
		await fireEvent.click(pill(), { detail: 1 });
		expect(pill().getAttribute('aria-expanded')).toBe('true');
		await fireEvent.click(pill(), { detail: 1 });
		await drag(810, 390);
		expect(JSON.parse(localStorage.getItem(SAVED)!)).toEqual({ x: 1, y: 0.5 });
		await fireEvent.click(pill(), { detail: 1 });
		expect(pill().getAttribute('aria-expanded')).toBe('false');
		expect(document.querySelector<HTMLElement>('.float')!.style.getPropertyValue('--y')).toBe('0.5');
		cleanup();
		show();
		expect(document.querySelector('.float')).toBeTruthy();
		await openIsland();
		await fireEvent.click(button('Put back at the top'));
		expect(document.querySelector('.float')).toBeNull();
		expect(localStorage.getItem(SAVED)).toBeNull();
	});
	it('moves with the arrow keys and goes back with Home, keeping the keyboard on it', async () => {
		show();
		pill().focus();
		await fireEvent.keyDown(pill(), { key: 'ArrowDown' });
		await tick();
		expect(JSON.parse(localStorage.getItem(SAVED)!).y).toBeCloseTo(16 / 760);
		expect(document.activeElement).toBe(pill());
		await fireEvent.keyDown(pill(), { key: 'Home' });
		await tick();
		expect(document.querySelector('.float')).toBeNull();
		expect(document.activeElement).toBe(pill());
	});
});

describe('dictation and a call together', () => {
	it('is one island: the pill shows the dictation, opening it has both', async () => {
		stores.call.set({ ...LIVE, micMuted: true });
		video.state.set({ phase: 'sharing', source: 'camera' });
		stores.stt.set({ ...QUIET, isRecording: true, mode: 'live', partial: 'hello there' });
		show();
		expect(screen.getAllByTestId('voice-island')).toHaveLength(1);
		expect(pill().textContent).toMatch(/Listening.*Voice call: Muted/s);
		await fireEvent.click(button('Stop camera'));
		expect(video.stopVideo).toHaveBeenCalledOnce();
		await openIsland();
		expect(screen.getByText('hello there')).toBeTruthy();
		await fireEvent.click(button('Unmute microphone'));
		await fireEvent.click(button('Finish voice input'));
		expect(dictation.triggerToggle).toHaveBeenCalledOnce();
		expect(controls.toggleMic).toHaveBeenCalledOnce();
		await fireEvent.click(button('End voice call'));
		expect(controls.hangup).toHaveBeenCalledOnce();
		// The dictation ends: the same island goes on as the call's pill.
		stores.stt.set(QUIET);
		await tick();
		expect(pill().textContent).toContain('Muted');
		expect(pill().getAttribute('aria-expanded')).toBe('false');
	});
});

describe('the call outside this page', () => {
	it('mirrors the call into the Android call notification and acts on its buttons', async () => {
		const postMessage = vi.fn();
		const win = window as unknown as { shuffleShell?: unknown };
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://worker.test', token: 'test', native: { platform: 'android', bridge: 1, capabilities: ['voice-call-controls'] } };
		win.shuffleShell = { postMessage };
		const press = (command: string) => window.dispatchEvent(new CustomEvent('shufflevoicecall', { detail: { command } }));
		try {
			stores.call.set({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false, startedAt: 1700000000000 });
			show();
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
		show();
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
		show(onReturn);
		await openIsland();
		await fireEvent.click(button('Pop out call controls'));
		expect(bridge.open).toHaveBeenCalledWith({ label: 'Voice call · live', title: 'Fix voice tools', micMuted: false, agentMuted: false, micProblem: false });
		await tick();
		expect(screen.queryByTestId('voice-island')).toBeNull();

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
		expect(screen.getByTestId('voice-island')).toBeTruthy();
	});

	it('can bring the controls back from inside the app without a native close event or a hangup', async () => {
		const { bridge } = fakeBridge();
		show();
		await openIsland();
		await fireEvent.click(button('Pop out call controls'));
		stores.active.set({ sessionId: 'owner' });
		await tick();
		expect(screen.getByRole('button', { name: 'Bring call controls back' })).toBeTruthy();
		stores.active.set({ sessionId: 'other' });
		await tick();
		expect(bridge.close).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Bring call controls back' }));
		expect(bridge.close).toHaveBeenCalledTimes(1);
		await openIsland();
		expect(button('Mute microphone')).toBeTruthy();
		expect(controls.hangup).not.toHaveBeenCalled();
	});

	it('closes the window when the call ends, and stays docked when the shell refuses', async () => {
		const { bridge } = fakeBridge();
		show();
		await openIsland();
		await fireEvent.click(button('Pop out call controls'));
		await tick();
		stores.call.set({ sessionId: 'owner', status: 'idle', micMuted: false, agentMuted: false });
		await tick();
		expect(bridge.close).toHaveBeenCalledTimes(1);

		stores.call.set({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false });
		bridge.open.mockResolvedValueOnce(false);
		await tick();
		await openIsland();
		await fireEvent.click(button('Pop out call controls'));
		await tick();
		expect(screen.getByTestId('voice-island')).toBeTruthy();
	});
});
