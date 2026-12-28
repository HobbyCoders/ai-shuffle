/** What is written after a send is the chat's draft when the composer goes away; what was sent is not. */
import { afterEach, beforeEach, expect, it, vi, type MockInstance } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import type { Editor } from '@tiptap/core';
import '$lib/test-stubs/composer-fetch';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';
import ChatInput from './ChatInput.svelte';
import { activeSession } from '$lib/stores/active-session';
import { auth } from '$lib/stores/auth.svelte';
import { hasComposerDraft } from '$lib/stores/session/composer-suggestion';
import { readDraft, writeDraft } from '$lib/stores/session/draft-persistence';

let sends: MockInstance;
const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function openChat(sessionId: string | null) {
	activeSession.newChat();
	Object.assign(activeSession.current, { sessionId, mode: 'chat', profile: 'coding', isStreaming: false, error: null, worktreeError: null });
	activeSession.setDraft('');
}
beforeEach(async () => {
	localStorage.clear();
	for (const chat of [null, 'chat-a', 'chat-b']) { writeDraft(chat, ''); activeSession.saveDraftForSession(chat, ''); }
	openChat('chat-a');
	sends = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	await auth.checkAuth();
});
afterEach(() => {
	cleanup();
	activeSession.setDraft('');
	sends.mockRestore();
});

function mount() {
	const view = render(ChatInput);
	return { view, box: view.container.querySelector<HTMLElement & { editor: Editor }>('.tiptap')! };
}
async function send(text: string) {
	const { view, box } = mount();
	await waitFor(() => expect(box.editor).toBeTruthy());
	box.editor.commands.insertContent(text);
	await fireEvent.submit(view.container.querySelector('form')!);
	await waitFor(() => expect(sends).toHaveBeenCalledOnce());
	expect(box.textContent).toBe('');
	return { view, box };
}

it('keeps a follow-up typed after a send when the composer goes away at once', async () => {
	const { view, box } = await send('first');
	box.editor.commands.insertContent('and then this');
	view.unmount();
	expect(readDraft('chat-a')).toContain('and then this');
	const next = mount();
	await waitFor(() => expect(next.box.textContent).toBe('and then this'));
});

it('never brings back a message that was sent', async () => {
	const { view } = await send('first');
	view.unmount();
	expect(hasComposerDraft(readDraft('chat-a') ?? '')).toBe(false);
	const next = mount();
	await pause(150);
	expect(next.box.textContent).toBe('');
});

it('saves on time while the reply streams', async () => {
	const { box } = await send('first');
	activeSession.setDraft('');
	box.editor.commands.insertContent('and then this');
	// The store changes far more often than the save waits.
	for (let i = 0; i < 12; i++) {
		await pause(20);
		activeSession.setScrollTop(i + 1);
	}
	expect(readDraft('chat-a')).toContain('and then this');
});

it('gives a follow-up to the chat its message made, though the composer goes away as it is made', async () => {
	openChat(null);
	const { view, box } = await send('first');
	box.editor.commands.insertContent('and then this');
	Object.assign(activeSession.current, { sessionId: 'chat-b' });
	view.unmount();
	expect(readDraft('chat-b')).toContain('and then this');
	expect(readDraft(null)).toBeNull();
});

it('gives a follow-up to the chat its message made after the composer went away', async () => {
	openChat(null);
	let made!: () => void;
	sends.mockImplementation(() => new Promise<boolean>((resolve) => { made = () => resolve(true); }));
	const { view, box } = await send('first');
	box.editor.commands.insertContent('and then this');
	view.unmount();
	expect(readDraft(null)).toContain('and then this');
	Object.assign(activeSession.current, { sessionId: 'chat-b' });
	activeSession.setScrollTop(1);
	made();
	await pause(0);
	expect(readDraft('chat-b')).toContain('and then this');
	expect(readDraft(null)).toBeNull();
});

it('gives a follow-up to the chat its message made, though the send was over long before', async () => {
	openChat(null);
	const { view, box } = await send('first');
	box.editor.commands.insertContent('and then this');
	view.unmount();
	// The frame is out and the send has returned; the server has not answered yet.
	await pause(20);
	activeSession.setScrollTop(1);
	expect(readDraft(null)).toContain('and then this');
	Object.assign(activeSession.current, { sessionId: 'chat-b' });
	activeSession.setScrollTop(2);
	expect(readDraft('chat-b')).toContain('and then this');
	expect(readDraft(null)).toBeNull();
	const made = mount();
	await waitFor(() => expect(made.box.textContent).toBe('and then this'));
	made.view.unmount();
	activeSession.newChat();
	const fresh = mount();
	await pause(150);
	expect(fresh.box.textContent).toBe('');
});

it('never gives a New chat follow-up to a chat opened before its own was made', async () => {
	openChat(null);
	const { view, box } = await send('first');
	box.editor.commands.insertContent('and then this');
	view.unmount();
	await pause(20);
	openChat('chat-b');
	activeSession.setScrollTop(1);
	expect(readDraft('chat-b')).toBeNull();
});

it('leaves a follow-up with its own chat when another chat opens as the composer goes away', async () => {
	const { view, box } = await send('first');
	box.editor.commands.insertContent('and then this');
	Object.assign(activeSession.current, { sessionId: 'chat-b' });
	view.unmount();
	expect(readDraft('chat-a')).toContain('and then this');
	expect(readDraft('chat-b')).toBeNull();
});
