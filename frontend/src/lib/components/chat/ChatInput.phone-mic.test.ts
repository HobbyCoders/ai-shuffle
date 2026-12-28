/** The phone composer's mic: there whatever is typed and while work runs, and
 *  what it hears goes in at the caret. Stop and Send stay in reach around it.
 *  The composer and the store are real; the speech service is not. */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Editor } from '@tiptap/core';
import type { SttStreamHandlers } from '$lib/services/sttStream';
import '$lib/test-stubs/composer-fetch';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';

const mocks = vi.hoisted(() => {
	// A narrow desktop window, before the layout store reads it: the phone composer, with a mouse and Enter to send.
	vi.stubGlobal('matchMedia', (query: string) => ({
		matches: query.includes('480px') || query.includes('fine'), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}
	}));
	return { start: vi.fn(), final: '', fail: false, calls: false, setUp: vi.fn(), needsSetup: false };
});
vi.mock('$lib/api/voice', async (original) => ({
	...await original<object>(), isVoiceEnabled: vi.fn(async () => mocks.calls), loadVoiceSettings: vi.fn().mockResolvedValue({ voice_input_mode: 'toggle' })
}));
vi.mock('$lib/services/sttStream', () => ({
	fetchSttCapability: vi.fn().mockResolvedValue({ supported: true, partials: true }), startSttStream: mocks.start,
	SttUnsupportedError: class extends Error {}
}));
vi.mock('$lib/stores/project-setup', async (original) => {
	const real = await original<typeof import('$lib/stores/project-setup')>();
	const need = { projectName: 'Storefront', workerName: 'Worker B' };
	return {
		...real,
		newChatSetupNeed: { subscribe: (run: (value: unknown) => void) => { run(mocks.needsSetup ? need : null); return () => {}; } },
		newChatSetup: { subscribe: real.newChatSetup.subscribe, run: mocks.setUp }
	};
});
vi.mock('$lib/utils/earcon', () => ({ playEarcon: vi.fn(), primeEarcons: vi.fn(), setEarconsEnabled: vi.fn() }));

import ChatInput from './ChatInput.svelte';
import { ARRIVAL_GUARD_MS } from './composer-wrap';
import { LARGE_PASTE_BYTES } from './tiptap/large-paste';
import { activeSession } from '$lib/stores/active-session';
import { auth } from '$lib/stores/auth.svelte';
import { writeDraft } from '$lib/stores/session/draft-persistence';
import { cancelVoiceInput, dropUndelivered } from '$lib/services/globalStt';

let handlers: SttStreamHandlers;
const backend = globalThis.fetch;
const noLayout = globalThis.ResizeObserver;
const css = document.createElement('style');
css.textContent = readFileSync(resolve('src/lib/components/chat/phone/phone-composer.css'), 'utf8');

beforeEach(async () => {
	document.head.append(css);
	sessionStorage.clear();
	Object.assign(mocks, { final: '', fail: false, calls: false, needsSetup: false });
	mocks.start.mockImplementation(async (callbacks: SttStreamHandlers) => {
		handlers = callbacks;
		callbacks.onCapture?.();
		return { stop: vi.fn(async () => { if (mocks.fail) throw new Error('No speech service'); return mocks.final; }), abort: vi.fn(), getText: vi.fn() };
	});
	activeSession.newChat();
	Object.assign(activeSession.current, { sessionId: 'phone-chat', mode: 'chat', profile: 'coding', isStreaming: false, liveTurnId: null, error: null, activeTasks: [] });
	activeSession.setDraft('');
	await auth.checkAuth();
});
afterEach(() => {
	cancelVoiceInput();
	dropUndelivered();
	cleanup();
	css.remove();
	globalThis.fetch = backend;
	globalThis.ResizeObserver = noLayout;
	vi.restoreAllMocks();
});

const work = () => {
	Object.assign(activeSession.current, { isStreaming: true, liveTurnId: 'live-turn' });
	activeSession.setDraft('');
};
function open(props: Record<string, boolean> = { compact: true }) {
	const { container } = render(ChatInput, { props });
	const box = container.querySelector<HTMLElement & { editor: Editor }>('.tiptap')!;
	const kinds = [['voice-btn', 'mic'], ['send-btn', 'send'], ['stop-btn', 'stop'], ['call-circle', 'talk']];
	/** The buttons a person sees at the row's end, left to right. */
	const row = () => [...container.querySelectorAll<HTMLElement>('.send-cluster button')]
		.filter((b) => { for (let at: HTMLElement | null = b; at; at = at.parentElement) if (at.hidden || getComputedStyle(at).display === 'none') return false; return true; })
		.sort((a, b) => Number(getComputedStyle(a).order || 0) - Number(getComputedStyle(b).order || 0))
		.flatMap((b) => kinds.filter(([name]) => b.classList.contains(name)).map(([, kind]) => kind));
	return { box, row };
}
const mic = () => screen.getByRole<HTMLButtonElement>('button', { name: 'Start voice input' });
const typed = (box: { editor: Editor }, text: string) => {
	(box as unknown as HTMLElement).dispatchEvent(new InputEvent('beforeinput', { bubbles: true, inputType: 'insertText' }));
	box.editor.commands.insertContent(text);
};
const tap = (button: HTMLElement) => fireEvent.click(button, { detail: 1 });

it('keeps a usable mic beside Send when something is typed, idle and while work runs', async () => {
	const { box, row } = open();
	await waitFor(() => expect(row()).toEqual(['mic', 'send']));
	typed(box, 'Also');
	await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Send' }).disabled).toBe(false));
	expect(row()).toEqual(['mic', 'send']);

	box.editor.commands.clearContent(true);
	work();
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
	typed(box, 'Also');
	await waitFor(() => expect(row()).toEqual(['stop', 'mic', 'send']));
	expect(mic().disabled).toBe(false);
	box.editor.commands.clearContent(true);
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
});

it('puts what it hears at the caret of a draft while work runs, with Stop in reach all along', async () => {
	const stop = vi.spyOn(activeSession, 'stopGeneration').mockImplementation(() => {});
	const { box, row } = open();
	work();
	typed(box, 'Check the tests');
	await waitFor(() => expect(row()).toEqual(['stop', 'mic', 'send']));
	box.editor.commands.setTextSelection(1 + 'Check'.length);
	await fireEvent.click(mic());
	const end = await screen.findByRole('button', { name: 'Stop voice input' });
	handlers.onTranscript?.('all of');
	await waitFor(() => expect(box.textContent).toBe('Check all of the tests'));
	expect(row()).toEqual(['stop', 'mic', 'send']);
	expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Send' }).disabled).toBe(true);
	await fireEvent.click(screen.getByRole('button', { name: 'Stop generating' }));
	expect(stop).toHaveBeenCalledOnce();

	mocks.final = 'all of this and';
	await fireEvent.click(end);
	await waitFor(() => expect(box.textContent).toBe('Check all of this and the tests'));
	// Ready for the next words at once.
	await waitFor(() => expect(mic().disabled).toBe(false));
	expect(row()).toEqual(['stop', 'mic', 'send']);
});

it('does not send on a tap that was aimed at Stop when the heard words bring Send into its place', async () => {
	const send = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	const { box, row } = open();
	work();
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
	await fireEvent.click(mic());
	mocks.final = 'Look at the log too';
	await fireEvent.click(await screen.findByRole('button', { name: 'Stop voice input' }));
	await waitFor(() => expect(box.textContent).toBe('Look at the log too'));
	const button = await screen.findByRole<HTMLButtonElement>('button', { name: 'Send' });
	await waitFor(() => expect(button.disabled).toBe(false));
	await tap(button);
	expect(send).not.toHaveBeenCalled();
	const now = performance.now() + ARRIVAL_GUARD_MS;
	vi.spyOn(performance, 'now').mockReturnValue(now);
	await tap(button);
	await waitFor(() => expect(send).toHaveBeenCalledOnce());
});

it('sends at once for someone who typed the words', async () => {
	const send = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	const { box, row } = open();
	work();
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
	typed(box, 'Yes');
	await tap(await screen.findByRole('button', { name: 'Send' }));
	await waitFor(() => expect(send).toHaveBeenCalledOnce());
});

const sendButton = () => screen.findByRole<HTMLButtonElement>('button', { name: 'Send' });
/** Holds every file upload until `finish`. */
function heldUpload() {
	let finish!: () => void;
	const gate = new Promise<void>((done) => { finish = done; });
	const uploads: string[] = [];
	globalThis.fetch = async (input, init) => {
		if (!String(input).includes('/upload')) return backend(input, init);
		uploads.push(String(input));
		await gate;
		return Response.json({ path: 'chat-uploads/pasted-text.txt', filename: 'pasted-text.txt', full_path: '/w/chat-uploads/pasted-text.txt', size: 40000 });
	};
	return { finish, uploads };
}
function pasteLarge(box: HTMLElement) {
	const event = new Event('paste', { bubbles: true, cancelable: true });
	Object.assign(event, { clipboardData: { getData: (type: string) => (type === 'text/plain' ? 'x'.repeat(LARGE_PASTE_BYTES) : ''), types: ['text/plain'], files: [], items: [] } });
	box.dispatchEvent(event);
}

it('does not send a large paste on a tap aimed at Stop: the file came by itself', async () => {
	const send = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	const upload = heldUpload();
	const { box, row } = open();
	work();
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
	pasteLarge(box);
	await waitFor(() => expect(upload.uploads).toHaveLength(1));
	upload.finish();
	const button = await sendButton();
	await waitFor(() => expect(button.disabled).toBe(false));
	await tap(button);
	expect(send).not.toHaveBeenCalled();
});

it('does not stop the work on the second tap of a double tap on Send', async () => {
	vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	const stop = vi.spyOn(activeSession, 'stopGeneration').mockImplementation(() => {});
	const now = vi.spyOn(performance, 'now');
	const { box, row } = open();
	work();
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
	// Stop has long been there.
	const later = performance.now() + 5000;
	now.mockImplementation(() => later);
	typed(box, 'Y');
	await tap(await sendButton());
	await waitFor(() => expect(row()).toEqual(['mic', 'stop']));
	await tap(screen.getByRole('button', { name: 'Stop generating' }));
	expect(stop).not.toHaveBeenCalled();
	now.mockImplementation(() => later + ARRIVAL_GUARD_MS);
	await tap(screen.getByRole('button', { name: 'Stop generating' }));
	expect(stop).toHaveBeenCalledOnce();
});

it('ends a dictation with the check while a file uploads, and starts none', async () => {
	const upload = heldUpload();
	const { box } = open();
	work();
	typed(box, 'Check');
	await waitFor(() => expect(mic().disabled).toBe(false));
	await fireEvent.click(mic());
	const end = await screen.findByRole<HTMLButtonElement>('button', { name: 'Stop voice input' });
	pasteLarge(box);
	await waitFor(() => expect(upload.uploads).toHaveLength(1));
	expect(end.disabled).toBe(false);
	mocks.final = 'the tests';
	await fireEvent.click(end);
	await waitFor(() => expect(box.textContent).toContain('the tests'));
	await waitFor(() => expect(mic().disabled).toBe(true));
	upload.finish();
	await waitFor(() => expect(mic().disabled).toBe(false));
});

it('keeps a part-dictated draft on Enter, and sends it once the dictation ended, failed or was cancelled', async () => {
	const send = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	const { box } = open();
	work();
	for (const how of ['ended', 'failed', 'cancelled']) {
		send.mockClear();
		typed(box, 'Check');
		await waitFor(() => expect(mic().disabled).toBe(false));
		await fireEvent.click(mic());
		const end = await screen.findByRole('button', { name: 'Stop voice input' });
		handlers.onTranscript?.('the');
		await waitFor(() => expect(box.textContent).toBe('Check the'));
		await fireEvent.keyDown(box, { key: 'Enter' });
		await new Promise((done) => setTimeout(done, 20));
		expect(send, how).not.toHaveBeenCalled();
		expect(box.textContent, how).toBe('Check the');

		Object.assign(mocks, { final: 'the tests', fail: how === 'failed' });
		if (how === 'cancelled') cancelVoiceInput();
		else await fireEvent.click(end);
		await waitFor(() => expect(mic().disabled).toBe(false));
		await waitFor(async () => expect((await sendButton()).disabled).toBe(false));
		await fireEvent.keyDown(box, { key: 'Enter' });
		await waitFor(() => expect(send, how).toHaveBeenCalledOnce());
		await waitFor(() => expect(box.textContent).toBe(''));
	}
});

it('starts no project setup on Enter while dictating, so nothing is sent when the dictation is cancelled', async () => {
	const send = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	mocks.needsSetup = true;
	mocks.setUp.mockReset().mockResolvedValue(true);
	Object.assign(activeSession.current, { sessionId: null, mode: 'code', project: 'storefront' });
	const { box } = open({ newSession: true });
	typed(box, 'Check');
	await waitFor(() => expect(mic().disabled).toBe(false));
	await fireEvent.click(mic());
	await screen.findByRole('button', { name: 'Stop voice input' });
	await fireEvent.keyDown(box, { key: 'Enter' });
	await new Promise((done) => setTimeout(done, 20));
	cancelVoiceInput();
	await waitFor(() => expect(mic().disabled).toBe(false));
	await new Promise((done) => setTimeout(done, 20));
	expect(mocks.setUp).not.toHaveBeenCalled();
	expect(send).not.toHaveBeenCalled();
	expect(box.textContent).toBe('Check');

	await fireEvent.keyDown(box, { key: 'Enter' });
	await waitFor(() => expect(mocks.setUp).toHaveBeenCalledOnce());
});

it("does not send on a new chat's page on a tap aimed at Call when an upload brings Send into its place", async () => {
	const send = vi.spyOn(activeSession, 'sendMessage').mockResolvedValue(true);
	mocks.calls = true;
	const upload = heldUpload();
	Object.assign(activeSession.current, { sessionId: null });
	const { box, row } = open({ newSession: true });
	await waitFor(() => expect(row()).toEqual(['mic', 'talk']));
	pasteLarge(box);
	await waitFor(() => expect(upload.uploads).toHaveLength(1));
	upload.finish();
	const button = await sendButton();
	await waitFor(() => expect(button.disabled).toBe(false));
	await tap(button);
	expect(send).not.toHaveBeenCalled();
	const now = performance.now() + ARRIVAL_GUARD_MS;
	vi.spyOn(performance, 'now').mockReturnValue(now);
	await tap(button);
	await waitFor(() => expect(send).toHaveBeenCalledOnce());
});

// Another place gives the box another height. In a size report that is a ResizeObserver loop error.
it('moves the words at once when they change, and in the next frame when the buttons do', async () => {
	const reports = new Map<Element, () => void>();
	globalThis.ResizeObserver = class {
		constructor(private report: () => void) {}
		observe(part: Element) { reports.set(part, this.report); }
		unobserve() {}
		disconnect() { for (const [part, report] of reports) if (report === this.report) reports.delete(part); }
	} as unknown as typeof ResizeObserver;
	let words = 60;
	let buttons = 88;
	vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(370);
	vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) { return this.classList.contains('send-cluster') ? buttons : words; });
	const { box } = open();
	const beside = () => !!box.closest('.one-line');
	typed(box, 'Also');
	await waitFor(() => expect(box.textContent).toBe('Also'));
	expect(beside()).toBe(true);

	buttons = 162;
	const cluster = document.querySelector('.send-cluster')!;
	const frames: FrameRequestCallback[] = [];
	vi.spyOn(globalThis, 'requestAnimationFrame').mockImplementation((frame) => frames.push(frame));
	words = 120;
	reports.get(cluster)!();
	await tick();
	expect(beside(), 'still there while sizes are reported').toBe(true);
	frames.forEach((frame) => frame(0));
	await tick();
	expect(beside(), 'moved in the next frame').toBe(false);

	box.editor.commands.clearContent(true);
	buttons = 88; words = 60;
	await waitFor(() => expect(box.textContent).toBe(''));
	await tick();
	expect(beside(), 'moved as the words changed, with nothing reported').toBe(true);
});

it('puts a short draft beside the buttons when its chat opens from one with a long draft', async () => {
	globalThis.ResizeObserver = class {
		constructor(private report: () => void) {}
		observe() { queueMicrotask(() => this.report()); }
		unobserve() {}
		disconnect() { this.report = () => {}; }
	} as unknown as typeof ResizeObserver;
	vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(370);
	vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
		return this.classList.contains('send-cluster') ? 88 : 8 * (this.textContent ?? '').length;
	});
	writeDraft('short-chat', 'Hi');
	const { box } = open();
	const beside = () => !!box.closest('.one-line');
	typed(box, 'Look at the log first, then at the tests that failed');
	await waitFor(() => expect(beside()).toBe(false));
	Object.assign(activeSession.current, { sessionId: 'short-chat', draft: '' });
	activeSession.setScrollTop(1);
	await waitFor(() => expect(box.textContent).toBe('Hi'));
	await new Promise((done) => setTimeout(done, 40));
	expect(beside()).toBe(true);
});

it('leaves a draft above the buttons once a new line or a file put it there, until it is cleared or another chat opens', async () => {
	// jsdom lays nothing out: a wide box, narrow words, an observer that reports at once.
	globalThis.ResizeObserver = class {
		constructor(private report: () => void) {}
		observe() { queueMicrotask(() => this.report()); }
		unobserve() {}
		disconnect() { this.report = () => {}; }
	} as unknown as typeof ResizeObserver;
	vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(370);
	vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(88);
	const { box } = open();
	const beside = () => !!box.closest('.one-line');
	const settle = () => new Promise((done) => setTimeout(done, 20));
	for (const block of ['<p>Also</p><p>this</p>', '<p>Also <span data-file-chip data-path="notes.txt" data-filename="notes.txt"></span></p>']) {
		box.editor.commands.setContent('<p>Also</p>', { emitUpdate: true });
		await settle();
		expect(beside()).toBe(true);
		box.editor.commands.setContent(block, { emitUpdate: true });
		await settle();
		expect(beside(), block).toBe(false);
		box.editor.commands.setContent('<p>Also</p>', { emitUpdate: true });
		await settle();
		expect(beside(), block).toBe(false);
		box.editor.commands.clearContent(true);
		await settle();
		expect(beside(), block).toBe(true);
	}
	box.editor.commands.setContent('<p>Also</p><p>this</p>', { emitUpdate: true });
	await settle();
	box.editor.commands.setContent('<p>Also</p>', { emitUpdate: true });
	await settle();
	expect(beside()).toBe(false);
	Object.assign(activeSession.current, { sessionId: 'other-chat', draft: 'Hi' });
	activeSession.setDraft('Hi');
	await waitFor(() => expect(box.textContent).toBe('Hi'));
	await waitFor(() => expect(beside()).toBe(true));
});
