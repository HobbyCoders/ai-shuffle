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
import { cancelVoiceInput, initGlobalStt } from '$lib/services/globalStt';
import GlobalVoiceInput from './GlobalVoiceInput.svelte';

describe('global voice input', () => {
	let handlers: SttStreamHandlers;
	let dispose: () => void;
	let stop: ReturnType<typeof vi.fn>;
	let writeText: ReturnType<typeof vi.fn>;

	beforeEach(() => {
		vi.useFakeTimers();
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
		document.body.replaceChildren();
		vi.useRealTimers();
		vi.unstubAllGlobals();
		vi.clearAllMocks();
	});

	async function activate() {
		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'm', ctrlKey: true, shiftKey: true, bubbles: true }));
		await vi.advanceTimersByTimeAsync(0);
	}

	it('shows setup and recoverable errors outside the composer', async () => {
		let fail!: (error: Error) => void;
		mocks.start.mockImplementation(() => new Promise((_, reject) => { fail = reject; }));
		render(GlobalVoiceInput);
		await activate();
		expect(screen.getByRole('status').textContent).toContain('Getting microphone ready');
		fail(new Error('Microphone access denied'));
		await vi.advanceTimersByTimeAsync(0);
		expect(screen.getByRole('alert').textContent).toBe('Microphone access denied');
		await fireEvent.click(screen.getByRole('button', { name: 'Dismiss voice input error' }));
		expect(screen.queryByRole('complementary')).toBeNull();
	});
});
