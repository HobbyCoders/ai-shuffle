/** Dictating a follow-up while the first message's chat is still being created (S21),
 *  also when that is refused (S23, S24, S28, S30), and the drafts beside it (S25, S27, S31).
 *  The composer, the store and its send are real; the create answers when a test says so. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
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
vi.mock('$lib/stores/session/v2/feed-controller', async (original) => {
	const real = await original<{ feedController: object }>();
	return { ...real, feedController: { ...real.feedController, start: vi.fn(), stop: vi.fn(), isFeeding: () => false } };
});

import ChatInput from './ChatInput.svelte';
import { activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { auth } from '$lib/stores/auth.svelte';
import { readDraft, writeDraft } from '$lib/stores/session/draft-persistence';
import { cancelVoiceInput, dropUndelivered, globalSttState, triggerToggle } from '$lib/services/globalStt';
import { composerDictation } from '$lib/services/composerDictation';
import { get } from 'svelte/store';

let handlers: SttStreamHandlers;
let create: () => void;
let refuse: () => void;
let final: string;
const backend = globalThis.fetch;
const settled = () => new Promise((resolve) => setTimeout(resolve, 150));

beforeEach(async () => {
	localStorage.clear();
	// Not all of sessionStorage: it counts the navigations that tell new chats apart.
	writeDraft(null, '');
	const created = new Promise<Response>((resolve) => {
		const answer = (body: object, status: number) => resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }));
		refuse = () => answer({ detail: 'No such branch' }, 400);
		create = () => answer({
			session_id: 'created-chat', branch_name: 'feat/first', base_branch: null, worktree_path: '/w', status: 'active', query_started: true
		}, 200);
	});
	vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) =>
		String(input).includes('/sessions/with-worktree') ? created : backend(input, init)));
	final = 'and then test it';
	mocks.start.mockImplementation(async (callbacks: SttStreamHandlers) => {
		handlers = callbacks;
		callbacks.onCapture?.();
		return { stop: vi.fn().mockImplementation(async () => final), abort: vi.fn(), getText: vi.fn() };
	});
	activeSession.newChat();
	Object.assign(activeSession.current, {
		mode: 'code', profile: 'coding', project: 'p1', worktreeIntent: 'worktree', worktreeBranch: '', error: null, worktreeError: null
	});
	appData.current.profiles = [{ id: 'coding', name: 'Coding' }] as never;
	activeSession.setDraft('first message');
	await auth.checkAuth();
});
afterEach(() => {
	cancelVoiceInput();
	dropUndelivered();
	cleanup();
	appData.current.profiles = [];
	activeSession.newChat();
	activeSession.setDraft('');
	vi.unstubAllGlobals();
});

const paragraphs = (at: Element) => [...at.querySelectorAll('.tiptap p')].map((p) => p.textContent);
const words = (draft: string | null) => (JSON.parse(draft ?? '{}').content ?? []).map((p: { content?: { text: string }[] }) => p.content?.map((t) => t.text).join('') ?? '');

/** Send the first message, type a follow-up and start dictating the rest of it. */
async function dictateWhileCreating() {
	const { container, unmount } = render(ChatInput);
	const box = container.querySelector<HTMLElement & { editor: Editor }>('.tiptap')!;
	await waitFor(() => expect(box.textContent).toBe('first message'));
	await fireEvent.submit(container.querySelector('form')!);
	await waitFor(() => expect(activeSession.current.isCreatingWorktree).toBe(true));
	expect(box.textContent).toBe('');
	box.editor.commands.insertContent('Follow up');
	await fireEvent.click(screen.getByRole('button', { name: 'Start voice input' }));
	await waitFor(() => expect(get(globalSttState).isRecording).toBe(true));
	handlers.onTranscript?.('and then');
	await waitFor(() => expect(box.textContent).toBe('Follow up and then'));
	return Object.assign(box, { leavePage: unmount });
}

it('goes with the new chat when it gets its id, still in the same editor', async () => {
	const box = await dictateWhileCreating();
	create();
	await waitFor(() => expect(activeSession.current.sessionId).toBe('created-chat'));
	await settled();
	expect(get(composerDictation)).toEqual({ sessionId: 'created-chat', attached: true });
	expect(screen.getByRole('button', { name: 'Stop voice input' })).toBeTruthy();

	handlers.onTranscript?.('and then test');
	expect(box.textContent).toBe('Follow up and then test');
	triggerToggle();
	await settled();
	expect(box.textContent).toBe('Follow up and then test it');
	expect(readDraft('created-chat')).toContain('and then test it');
	expect(readDraft(null)).toBeNull();

	activeSession.newChat();
	await settled();
	expect(box.textContent).toBe('');
});

it('never goes into the next new chat, opened before the first has its id', async () => {
	const box = await dictateWhileCreating();
	activeSession.newChat();
	await settled();
	expect(get(composerDictation)).toEqual({ sessionId: null, attached: false });
	create();
	handlers.onTranscript?.('and then test');
	triggerToggle();
	await settled();
	// What was typed stays with New chat, as without a dictation.
	expect(box.textContent).toBe('Follow up');
	expect(readDraft(null)).not.toContain('and then');
	expect(get(globalSttState).undelivered).toMatchObject({ text: 'and then test it', sessionId: null });
});

it.each([
	['finished', () => triggerToggle(), 'Follow up and then test it'],
	['thrown away', () => cancelVoiceInput(), 'Follow up']
])('keeps a refused first message in front of it when it is %s after its page was left (S23)', async (_, end, left) => {
	const { leavePage } = await dictateWhileCreating();
	leavePage();
	handlers.onTranscript?.('and then test');
	refuse();
	await waitFor(() => expect(activeSession.current.isCreatingWorktree).toBe(false));
	await settled();
	await end();
	await settled();
	expect(words(readDraft(null))).toEqual(['first message', left]);

	const { container } = render(ChatInput);
	await settled();
	expect(paragraphs(container)).toEqual(['first message', left]);
});

it.each([
	['Escape takes out', () => fireEvent.keyDown(window, { key: 'Escape' }), 'Follow up'],
	['a correction replaces', () => { final = 'or rather review it'; triggerToggle(); }, 'Follow up or rather review it']
])('%s only the spoken words after a refused first message came back (S24)', async (_, end, left) => {
	const box = await dictateWhileCreating();
	refuse();
	await waitFor(() => expect(box.textContent).toContain('first message'));
	await end();
	await settled();
	expect(paragraphs(box)).toEqual(['first message', left]);
	expect(get(globalSttState).isRecording).toBe(false);
});

it('leaves the draft of the next new chat for a reload (S25)', async () => {
	const box = await dictateWhileCreating();
	create();
	await waitFor(() => expect(activeSession.current.sessionId).toBe('created-chat'));
	await settled();
	activeSession.newChat();
	await settled();
	box.editor.commands.insertContent('Something else');
	await waitFor(() => expect(words(readDraft(null))).toEqual(['Something else']));
	// The composer's delayed save runs twice. One still to come would hide a loss.
	await settled();
	await settled();
	triggerToggle();
	await settled();
	expect(words(readDraft('created-chat'))).toEqual(['Follow up and then test it']);
	expect(words(readDraft(null))).toEqual(['Something else']);
});

it('keeps it too when dictation ends back in the chat it started in (S27)', async () => {
	const box = await dictateWhileCreating();
	create();
	await waitFor(() => expect(activeSession.current.sessionId).toBe('created-chat'));
	await settled();
	activeSession.newChat();
	await settled();
	box.editor.commands.insertContent('Something else');
	await waitFor(() => expect(words(readDraft(null))).toEqual(['Something else']));
	await settled();
	void activeSession.switchSession('created-chat');
	await waitFor(() => expect(box.textContent).toContain('Follow up'));
	triggerToggle();
	await waitFor(() => expect(words(readDraft('created-chat'))).toEqual(['Follow up and then test it']));
	await settled();
	expect(words(readDraft(null))).toEqual(['Something else']);
});

it.each([['in its composer', false], ['with its page left', true]])(
	'puts a refused first message before the same words being dictated, %s (S28)', async (_, leave) => {
		final = 'first message on the phone too';
		const box = await dictateWhileCreating();
		box.editor.commands.setTextSelection({ from: 1, to: 1 + 'Follow up '.length });
		box.editor.commands.deleteSelection();
		handlers.onTranscript?.('first message');
		await waitFor(() => expect(box.textContent).toBe('first message'));
		if (leave) box.leavePage();
		refuse();
		await waitFor(() => expect(activeSession.current.isCreatingWorktree).toBe(false));
		await settled();
		triggerToggle();
		await settled();
		expect(words(readDraft(null))).toEqual(['first message', 'first message on the phone too']);
	}
);

it.each([
	['Escape takes out', () => fireEvent.keyDown(window, { key: 'Escape' }), 'Follow up'],
	['a correction replaces', () => { final = 'or rather review it'; triggerToggle(); }, 'Follow up or rather review it']
])('%s only the spoken words when the message came back to a reopened page (S30)', async (_, end, left) => {
	const { leavePage } = await dictateWhileCreating();
	leavePage();
	const { container } = render(ChatInput);
	await waitFor(() => expect(paragraphs(container)).toEqual(['Follow up and then']));
	refuse();
	await waitFor(() => expect(paragraphs(container)[0]).toBe('first message'));
	await end();
	await settled();
	expect(paragraphs(container)).toEqual(['first message', left]);
	expect(words(readDraft(null))).toEqual(['first message', left]);
});

it('takes the follow-up typed on a reopened page along to the created chat (S31)', async () => {
	const first = render(ChatInput);
	await waitFor(() => expect(first.container.querySelector('.tiptap')!.textContent).toBe('first message'));
	await fireEvent.submit(first.container.querySelector('form')!);
	await waitFor(() => expect(activeSession.current.isCreatingWorktree).toBe(true));
	first.unmount();
	const { container } = render(ChatInput);
	const box = container.querySelector<HTMLElement & { editor: Editor }>('.tiptap')!;
	await waitFor(() => expect(box.editor).toBeTruthy());
	box.editor.commands.insertContent('Follow up');
	await waitFor(() => expect(words(readDraft(null))).toEqual(['Follow up']));
	box.editor.commands.insertContent(' typed later');
	create();
	await waitFor(() => expect(activeSession.current.sessionId).toBe('created-chat'));
	await settled();
	expect(box.textContent).toBe('Follow up typed later');
	expect(words(readDraft('created-chat'))).toEqual(['Follow up typed later']);
	expect(readDraft(null)).toBeNull();
});
