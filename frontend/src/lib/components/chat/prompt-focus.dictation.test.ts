/** A prompt never takes the keyboard from someone dictating into the message box.
 *  The composer, its editor and the dictation are real; the speech service is not. */
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import type { Editor } from '@tiptap/core';
import type { SttStreamHandlers } from '$lib/services/sttStream';
import '$lib/test-stubs/composer-fetch';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';

const mocks = vi.hoisted(() => ({ start: vi.fn() }));
vi.mock('$lib/api/voice', async (original) => ({ ...await original<object>(), loadVoiceSettings: vi.fn().mockResolvedValue({ voice_input_mode: 'toggle' }) }));
vi.mock('$lib/services/sttStream', () => ({
	fetchSttCapability: vi.fn().mockResolvedValue({ supported: true, partials: true }), startSttStream: mocks.start,
	SttUnsupportedError: class extends Error {}
}));
vi.mock('$lib/utils/earcon', () => ({ playEarcon: vi.fn(), primeEarcons: vi.fn(), setEarconsEnabled: vi.fn() }));

import ChatInput from './ChatInput.svelte';
import PermissionQueue from '../PermissionQueue.svelte';
import { activeSession } from '$lib/stores/active-session';
import { auth } from '$lib/stores/auth.svelte';
import { writeDraft } from '$lib/stores/session/draft-persistence';
import { cancelVoiceInput, dropUndelivered, globalSttState, triggerToggle } from '$lib/services/globalStt';

const bash = { request_id: 'req-1', tool_name: 'Bash', tool_input: { command: 'ls' } };
const plan = { request_id: 'plan-1', tool_name: 'ExitPlanMode', tool_input: { plan: '1. Do it' } };
const onRespond = vi.fn();
let handlers: SttStreamHandlers;
let sends: MockInstance;
let finish: (text: string) => void;
vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('fine'), addEventListener() {}, removeEventListener() {} }));
/** Longer than the prompt waits between looks at the message box. */
const looksAgain = () => new Promise((resolve) => setTimeout(resolve, 450));

beforeEach(async () => {
	localStorage.clear();
	onRespond.mockReset();
	const spoken = new Promise<string>((resolve) => { finish = resolve; });
	mocks.start.mockImplementation(async (callbacks: SttStreamHandlers) => {
		handlers = callbacks;
		callbacks.onCapture?.();
		return { stop: () => spoken, abort: vi.fn(), getText: vi.fn() };
	});
	activeSession.newChat();
	Object.assign(activeSession.current, { sessionId: 'chat-a', mode: 'chat', profile: 'coding', isStreaming: false, error: null, worktreeError: null });
	activeSession.setDraft('');
	for (const chat of ['chat-a', 'chat-b']) { writeDraft(chat, ''); activeSession.saveDraftForSession(chat, ''); }
	sends = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	await auth.checkAuth();
});
afterEach(() => {
	cancelVoiceInput();
	dropUndelivered();
	cleanup();
	activeSession.newChat();
	document.body.innerHTML = '';
	sends.mockRestore();
});

async function dictate(hotkey = false) {
	const { container } = render(ChatInput);
	const box = container.querySelector<HTMLElement & { editor: Editor }>('.tiptap')!;
	await waitFor(() => expect(box.editor).toBeTruthy());
	box.focus();
	if (hotkey) triggerToggle();
	else await fireEvent.click(screen.getByRole('button', { name: 'Start voice input' }));
	await waitFor(() => expect(get(globalSttState).isRecording).toBe(true));
	expect(box.textContent).toBe('');
	return box;
}
const ask = (request: object = bash) => render(PermissionQueue, { props: { requests: [request as typeof bash], onRespond } });

describe.each([['an approval', bash], ['a plan', plan]])('%s that arrives while the person dictates', (_, request) => {
	it.each([['the microphone', false], ['the hotkey', true]])('leaves the focus in the message box, started with %s', async (_, hotkey) => {
		const box = await dictate(hotkey);
		ask(request);
		expect(document.activeElement).toBe(box);
		await looksAgain();
		expect(document.activeElement).toBe(box);

		// Stopped, the words still on their way: the box is as empty as before.
		triggerToggle();
		expect(get(globalSttState)).toMatchObject({ isRecording: false, isTranscribing: true });
		await looksAgain();
		expect(document.activeElement).toBe(box);

		finish('please also check the tests');
		await waitFor(() => expect(box.textContent).toBe('please also check the tests'));
		await looksAgain();
		expect(document.activeElement).toBe(box);
		await fireEvent.keyDown(document.activeElement!, { key: 'Enter' });
		expect(onRespond).not.toHaveBeenCalled();
		await waitFor(() => expect(sends).toHaveBeenCalledWith('please also check the tests', expect.anything()));
	});
});

it('takes the focus once a dictation ended with nothing heard', async () => {
	const box = await dictate();
	ask();
	cancelVoiceInput();
	expect(box.textContent).toBe('');
	await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('dialog')));
});

it('takes the focus in this chat while another chat is being dictated into', async () => {
	const box = await dictate();
	handlers.onTranscript?.('for the first chat');
	await waitFor(() => expect(box.textContent).toBe('for the first chat'));
	Object.assign(activeSession.current, { sessionId: 'chat-b' });
	activeSession.setDraft('');
	await waitFor(() => expect(box.textContent).toBe(''));
	expect(get(globalSttState).isRecording).toBe(true);
	ask();
	await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('dialog')));
});
