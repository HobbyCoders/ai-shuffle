/** The voice island for dictation away from its composer. Calls: VoiceIsland.call.test.ts. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
vi.mock('$lib/api/voice', () => ({ loadVoiceSettings: vi.fn().mockResolvedValue({voice_input_mode:'auto', voice_input_silence_seconds:5}) }));
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { SttStreamHandlers } from '$lib/services/sttStream';

const mocks = vi.hoisted(() => ({ start: vi.fn(), capability: vi.fn() }));
vi.mock('$lib/services/sttStream', () => ({
	fetchSttCapability: mocks.capability, startSttStream: mocks.start,
	SttUnsupportedError: class extends Error {}
}));
vi.mock('$lib/utils/earcon', () => ({ playEarcon: vi.fn(), primeEarcons: vi.fn(), setEarconsEnabled: vi.fn() }));
vi.mock('$lib/stores/hotkeyPreferences.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { hotkeyPreferences: writable({
		globalSttEnabled: true, globalSttHotkey: { key: 'm', cmdOrCtrl: true, shift: true }
	}) };
});
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { sessions: writable([{ id: 'a', title: 'Release plan' }]) };
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: writable({ sessionId: 'b' }) };
});
vi.mock('$lib/stores/layout.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { layout: writable({ activeView: { type: 'session' } }) };
});
import { get } from 'svelte/store';
import { tick } from 'svelte';
import { cancelVoiceInput, globalSttState, globalSttUpload, initGlobalStt, toggleVoiceInput } from '$lib/services/globalStt';
import { composerDictation } from '$lib/services/composerDictation';
import VoiceIsland from './VoiceIsland.svelte';

describe('the voice island for dictation', () => {
	let handlers: SttStreamHandlers;
	let dispose: () => void;
	let stop: ReturnType<typeof vi.fn>;
	let writeText: ReturnType<typeof vi.fn>;
	const onReturn = vi.fn();

	beforeEach(() => {
		vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date', 'performance'] });
		mocks.capability.mockResolvedValue({ supported: true, model_name: 'Live transcribe', partials: true });
		stop = vi.fn().mockResolvedValue('Hello world.');
		mocks.start.mockImplementation(async (callbacks: SttStreamHandlers) => {
			handlers = callbacks;
			callbacks.onCapture?.();
			return { stop, abort: vi.fn(), getText: vi.fn() };
		});
		writeText = vi.fn().mockResolvedValue(undefined);
		vi.stubGlobal('navigator', { clipboard: { writeText } });
		Object.defineProperty(document, 'execCommand', { configurable: true, value: vi.fn().mockReturnValue(false) });
		dispose = initGlobalStt();
	});

	afterEach(() => {
		cancelVoiceInput();
		dispose();
		cleanup();
		composerDictation.set(null);
		document.body.replaceChildren();
		vi.useRealTimers();
		vi.unstubAllGlobals();
		vi.clearAllMocks();
	});

	async function activate() {
		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'm', ctrlKey: true, shiftKey: true, bubbles: true }));
		await vi.advanceTimersByTimeAsync(0);
	}
	const pill = () => screen.getByRole('button', { name: /Goes to|^Failed/ });
	const isOpen = () => pill().getAttribute('aria-expanded') === 'true';
	const escape = async (repeat = false) => { await fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape', repeat }); };

	it('shows setup, and an error opens it by itself without taking the cursor', async () => {
		let fail!: (error: Error) => void;
		mocks.start.mockImplementation(() => new Promise((_, reject) => { fail = reject; }));
		const field = document.body.appendChild(document.createElement('textarea'));
		field.focus();
		render(VoiceIsland, { onReturn });
		await activate();
		expect(screen.getByRole('status').textContent).toContain('Getting microphone ready');
		expect(pill().textContent).toContain('Starting');
		expect(isOpen()).toBe(false);
		fail(new Error('Microphone access denied'));
		await vi.advanceTimersByTimeAsync(0);
		expect(isOpen()).toBe(true);
		expect(screen.getByRole('alert').textContent).toBe('Microphone access denied');
		expect(document.activeElement).toBe(field);
		// Closed, the pill still tells an error from a healthy voice.
		await fireEvent.pointerDown(field);
		expect(isOpen()).toBe(false);
		expect(pill().textContent).toContain('Failed');
		expect(screen.getByTestId('voice-island').classList.contains('error')).toBe(true);
		await fireEvent.click(pill());
		await fireEvent.click(screen.getByRole('button', { name: 'Dismiss voice input error' }));
		expect(screen.queryByTestId('voice-island')).toBeNull();
	});

	it('shows the live words and the time, and Finish sends them on', async () => {
		render(VoiceIsland, { onReturn });
		await activate();
		await vi.advanceTimersByTimeAsync(2000);
		expect(pill().textContent).toMatch(/Listening\s*0:02/);
		// A press on the island leaves the cursor where the words will go.
		expect(await fireEvent.mouseDown(pill())).toBe(false);
		await fireEvent.click(pill());
		handlers.onTranscript?.('Hello');
		await tick();
		expect(screen.getByText('Hello')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Finish voice input' }));
		await vi.advanceTimersByTimeAsync(0);
		expect(stop).toHaveBeenCalledOnce();
		expect(writeText).toHaveBeenCalledWith('Hello world.');
		expect(screen.queryByTestId('voice-island')).toBeNull();
	});

	it('shows how far the upload is, closed and open', async () => {
		render(VoiceIsland, { onReturn });
		globalSttState.update((s) => ({ ...s, isTranscribing: true, mode: 'batch' }));
		globalSttUpload.set(0.45);
		await tick();
		expect(pill().textContent).toMatch(/Transcribing\s*45%/);
		await fireEvent.click(pill());
		expect(screen.getByRole('progressbar', { name: 'Uploading recording' })).toBeTruthy();
	});

	it('Escape only closes an open island; a held or doubled press discards nothing', async () => {
		render(VoiceIsland, { onReturn });
		await activate();
		await fireEvent.click(pill());
		await escape();
		expect(isOpen()).toBe(false);
		await escape(true);
		await vi.advanceTimersByTimeAsync(300);
		await escape();
		expect(get(globalSttState).isRecording).toBe(true);
		await vi.advanceTimersByTimeAsync(1000);
		await escape();
		expect(get(globalSttState).isRecording).toBe(false);
		expect(writeText).not.toHaveBeenCalled();
		expect(screen.queryByTestId('voice-island')).toBeNull();
	});

	it('Discard gives the keyboard back to the field it came from', async () => {
		const field = document.body.appendChild(document.createElement('textarea'));
		field.focus();
		render(VoiceIsland, { onReturn });
		await activate();
		await fireEvent.click(pill());
		screen.getByRole('button', { name: 'Discard voice input' }).focus();
		await fireEvent.click(screen.getByRole('button', { name: 'Discard voice input' }));
		expect(get(globalSttState).isRecording).toBe(false);
		expect(document.activeElement).toBe(field);
	});

	it('names the chat it dictates into only while that composer is out of sight', async () => {
		render(VoiceIsland, { onReturn });
		composerDictation.set({ sessionId: 'a', attached: true });
		toggleVoiceInput(vi.fn());
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.queryByTestId('voice-island')).toBeNull();
		composerDictation.set({ sessionId: 'a', attached: false });
		await tick();
		expect(pill().textContent).toContain('Goes to Release plan');
		await fireEvent.click(pill());
		await fireEvent.click(screen.getByRole('button', { name: 'Open chat' }));
		expect(onReturn).toHaveBeenCalledWith('a');
	});
});
