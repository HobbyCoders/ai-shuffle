import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { LiveSnapshot } from '$lib/api/live';
import type { SttStreamHandlers } from '$lib/services/sttStream';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), start: vi.fn(), abort: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: mocks, isRouteMissing: () => false, getErrorMessage: () => 'Refresh Live' }));
vi.mock('$lib/api/installs', () => ({ listInstalls: async () => ({ installs: [
	{ id: 'local', is_self: true, device_name: 'Local' },
	{ id: 'legacy', device_id: 'desk/1', device_name: 'Office', online: true },
	{ id: 'unapproved', approved: false, device_name: 'Not paired', online: true }
] }) }));
// Use the shared recorder and its real sink lifecycle. Only stand in for the
// browser audio stream and the services behind it.
vi.mock('$app/env', () => ({ browser: true }));
vi.mock('$lib/api/voice', () => ({ loadVoiceSettings: async () => ({ voice_input_mode: 'toggle' }) }));
vi.mock('$lib/services/keyboard', () => ({ registerShortcut: vi.fn() }));
vi.mock('$lib/stores/hotkeyPreferences.svelte', () => ({ hotkeyPreferences: {} }));
vi.mock('$lib/utils/earcon', () => ({ playEarcon: vi.fn(), primeEarcons: vi.fn(), setEarconsEnabled: vi.fn() }));
vi.mock('$lib/services/sttStream', () => ({
	fetchSttCapability: async () => ({ supported: true, partials: true }),
	startSttStream: mocks.start, SttUnsupportedError: class extends Error {}
}));
import { cancelVoiceInput, toggleVoiceInput } from '$lib/services/globalStt';
import LiveCompanion from './LiveCompanion.svelte';

const path = '/computer-use/live';
const remote = path + '?device_id=desk%2F1';
const ready: LiveSnapshot = {
	available: true, reason: '', active: true, phase: 'ready', target: 'Document', mode: 'guide',
	message: '', revision: 8, shortcut: 'Ctrl+Alt+Space', model: 'Example', session: 'pin', latency_ms: null
};
const flush = () => vi.advanceTimersByTimeAsync(0);
const click = async (name: string) => {
	await fireEvent.click(screen.getByRole('button', { name }));
	await flush();
};
const field = () => screen.getByLabelText('Live prompt') as HTMLTextAreaElement;
const selectWorker = async (value: string) => {
	await fireEvent.change(screen.getByLabelText('Live worker'), { target: { value } });
	await flush();
};

let audio: SttStreamHandlers;
beforeEach(() => {
	vi.useFakeTimers();
	mocks.get.mockResolvedValue(ready);
	mocks.start.mockImplementation(async (sink: SttStreamHandlers) => {
		audio = sink;
		audio.onCapture?.();
		return { stop: async () => 'page size', abort: mocks.abort };
	});
});
afterEach(() => {
	cleanup();
	cancelVoiceInput();
	vi.restoreAllMocks();
	vi.resetAllMocks();
	vi.useRealTimers();
});

describe('Live controls', () => {
	it('does not poll unavailable workers and addresses only the chosen paired worker', async () => {
		mocks.get.mockResolvedValueOnce({ ...ready, active: false, available: false, reason: 'Windows required' });
		render(LiveCompanion);
		await vi.advanceTimersByTimeAsync(30_000);
		expect(screen.getByText('Windows required')).toBeTruthy();
		expect(screen.queryByText('Not paired')).toBeNull();
		expect(mocks.get).toHaveBeenCalledExactlyOnceWith(path, { cache: 'no-store', signal: expect.any(AbortSignal) });
		mocks.get.mockResolvedValueOnce({ ...ready, model: 'Local controls' });
		await selectWorker('desk/1');
		expect(mocks.get).toHaveBeenLastCalledWith(remote, expect.anything());
		expect(field().placeholder).toBe('Show me Square root');
		await fireEvent.input(field(), { target: { value: '  Show me  ' } });
		mocks.post.mockResolvedValue({ ...ready, phase: 'thinking' });
		await click('Send');
		expect(mocks.post).toHaveBeenCalledExactlyOnceWith(remote, {
			action: 'ask', session: 'pin', revision: 8, prompt: 'Show me', mode: 'guide'
		}, { signal: expect.any(AbortSignal) });
	});

	it('clears a pending input before dictation and never sends speech by itself', async () => {
		mocks.get.mockResolvedValue({ ...ready, phase: 'approval' });
		mocks.post.mockResolvedValue({ ...ready, revision: 9 });
		render(LiveCompanion);
		await flush();
		expect(mocks.start).not.toHaveBeenCalled();
		await fireEvent.input(field(), { target: { value: 'Show' } });
		await click('Dictate');
		expect(mocks.post).toHaveBeenCalledWith(path, { action: 'clear', session: 'pin', revision: 8 }, expect.anything());
		expect(mocks.post).toHaveBeenCalledBefore(mocks.start);
		audio.onTranscript?.('page');
		await flush();
		expect(field().value).toBe('Show page');
		await click('Finish dictation');
		expect(field().value).toBe('Show page size');
		expect(mocks.post).toHaveBeenCalledTimes(1);
	});

	it('does not start the microphone on a stale clear or replay the command', async () => {
		mocks.get.mockResolvedValue({ ...ready, phase: 'thinking' });
		mocks.post.mockRejectedValue({ status: 409 });
		render(LiveCompanion);
		await flush();
		await click('Dictate');
		expect(screen.getByRole('alert').textContent).toContain('Refresh Live');
		expect(mocks.start).not.toHaveBeenCalled();
		await click('Check again');
		expect(mocks.post).toHaveBeenCalledTimes(1);
	});

	it('discards only owned speech on a new revision and clears the draft on repin', async () => {
		render(LiveCompanion);
		await flush();
		await fireEvent.input(field(), { target: { value: 'Keep' } });
		await click('Dictate');
		audio.onTranscript?.('partial');
		mocks.get.mockResolvedValue({ ...ready, revision: 9 });
		await vi.advanceTimersByTimeAsync(2500);
		expect(mocks.abort).toHaveBeenCalledOnce();
		audio.onTranscript?.('too late');
		await flush();
		expect(field().value).toBe('Keep');
		mocks.get.mockResolvedValue({ ...ready, session: 'another pin', revision: 1 });
		await vi.advanceTimersByTimeAsync(2500);
		expect(field().value).toBe('');
	});

	it('stops an in-flight request and cannot restore a stopped window with a late reply', async () => {
		let resolve!: (value: LiveSnapshot) => void;
		mocks.post.mockReturnValueOnce(new Promise<LiveSnapshot>((done) => { resolve = done; }))
			.mockResolvedValueOnce({ ...ready, phase: 'pick', target: '', revision: 9 });
		render(LiveCompanion);
		await flush();
		await fireEvent.input(field(), { target: { value: 'Explain this' } });
		await click('Send');
		await click('Stop sharing');
		expect(mocks.post.mock.calls[0][2].signal.aborted).toBe(true);
		expect(mocks.post).toHaveBeenLastCalledWith(path, { action: 'stop', session: 'pin' }, expect.anything());
		resolve({ ...ready, phase: 'answer' });
		await flush();
		expect(screen.queryByLabelText('Live prompt')).toBeNull();
	});

	it('stops capture and polling while hidden and never resumes the mic automatically', async () => {
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
		render(LiveCompanion);
		await flush();
		await click('Dictate');
		hidden.mockReturnValue(true);
		document.dispatchEvent(new Event('visibilitychange'));
		await vi.advanceTimersByTimeAsync(30_000);
		expect(mocks.abort).toHaveBeenCalledOnce();
		expect(mocks.get).toHaveBeenCalledTimes(1);
		hidden.mockReturnValue(false);
		document.dispatchEvent(new Event('visibilitychange'));
		await flush();
		expect(mocks.get).toHaveBeenCalledTimes(2);
		expect(mocks.start).toHaveBeenCalledOnce();
	});

	it('aborts stale requests, drops late replies and leaves another recorder alone', async () => {
		let resolve!: (value: LiveSnapshot) => void;
		mocks.get.mockReturnValueOnce(new Promise<LiveSnapshot>((done) => { resolve = done; }));
		const { unmount } = render(LiveCompanion);
		await flush();
		await selectWorker('desk/1');
		expect(mocks.get.mock.calls[0][1].signal.aborted).toBe(true);
		resolve({ ...ready, target: 'Old target' });
		await flush();
		expect(screen.queryByText('Old target')).toBeNull();
		toggleVoiceInput(vi.fn());
		await flush();
		await unmount();
		expect(mocks.abort).not.toHaveBeenCalled();
		await vi.advanceTimersByTimeAsync(30_000);
		expect(mocks.get).toHaveBeenCalledTimes(2);
	});
});
