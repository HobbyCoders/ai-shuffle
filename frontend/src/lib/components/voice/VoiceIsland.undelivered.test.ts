/**
 * Words nobody may lose: the island next to a composer's recorder, a failure
 * under the phone's home, and hotkey words that cannot go where they belong.
 * The real services run; only the microphone, the model and the stores are stand-ins.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { Editor } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import { get, writable } from 'svelte/store';
import { tick } from 'svelte';
import type { SttStreamHandlers } from '$lib/services/sttStream';

const mocks = vi.hoisted(() => ({ start: vi.fn(), generation: 0, home: { open: false }, stores: {} as Record<string, any> }));
vi.mock('$lib/api/voice', () => ({ loadVoiceSettings: vi.fn().mockResolvedValue({ voice_input_mode: 'toggle' }) }));
vi.mock('$lib/services/sttStream', () => ({
	fetchSttCapability: vi.fn().mockResolvedValue({ supported: true, partials: true }), startSttStream: mocks.start,
	SttUnsupportedError: class extends Error {}
}));
vi.mock('$lib/utils/earcon', () => ({ playEarcon: vi.fn(), primeEarcons: vi.fn(), setEarconsEnabled: vi.fn() }));
vi.mock('$lib/navigation/phone-home.svelte', () => ({ phoneHome: mocks.home }));
vi.mock('$lib/stores/session/session-init', () => ({ getInitGeneration: () => mocks.generation }));
vi.mock('$lib/stores/session/draft-persistence', () => ({ writeDraft: vi.fn(), onDraftWritten: () => () => {} }));
vi.mock('$lib/stores/app-data.svelte', () => ({ sessions: mocks.stores.sessions }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: { ...mocks.stores.active, saveDraftForSession: vi.fn(), setDraft: vi.fn() } }));
vi.mock('$lib/stores/layout.svelte', () => ({ layout: mocks.stores.layout }));
vi.mock('$lib/services/voiceCall', () => ({
	voiceCallState: mocks.stores.call, MIC_PROBLEM_LABEL: '', hangup: vi.fn(), toggleMic: vi.fn(), toggleAgent: vi.fn(),
	reconcileVoiceCall: vi.fn(), showCallNotice: vi.fn(), isCallSurfaceActive: (s: any, id: string) => !!id && s.status === 'live'
}));
const { active, layout, call } = Object.assign(mocks.stores, {
	sessions: writable([{ id: 'a', title: 'Release plan' }, { id: 'b', title: 'Bug hunt' }]),
	active: writable<{ sessionId: string | null }>({ sessionId: 'a' }),
	layout: writable<any>({ activeView: { type: 'session' } }),
	call: writable<any>({ status: 'idle', sessionId: null })
});
const { cancelVoiceInput, globalSttState, triggerToggle } = await import('$lib/services/globalStt');
const { reloadBlockers } = await import('$lib/services/app-update');
const { attachComposerDictation, detachComposerDictation, startComposerDictation } = await import('$lib/services/composerDictation');
const { default: VoiceRecorder } = await import('$lib/components/chat/VoiceRecorder.svelte');
const { default: VoiceIsland } = await import('./VoiceIsland.svelte');

let editor: Editor;
let handlers: SttStreamHandlers;
let stop: ReturnType<typeof vi.fn>;
let writeText: ReturnType<typeof vi.fn>;
const execCommand = vi.fn();
const flush = () => vi.advanceTimersByTimeAsync(0);
const pill = () => document.querySelector<HTMLElement>('[data-testid=voice-island] .main')!;
const isOpen = () => pill().getAttribute('aria-expanded') === 'true';
const button = (name: string) => screen.getByRole('button', { name });
const island = () => screen.queryByTestId('voice-island');
const escape = (repeat = false) => fireEvent.keyDown(document.body, { key: 'Escape', repeat });

/** One composer serves every chat, as in the app: opening a chat swaps its text. */
async function open(sessionId: string, draft: string) {
	mocks.generation++;
	active.set({ sessionId });
	detachComposerDictation(editor);
	editor.commands.setContent(`<p>${draft}</p>`);
	editor.commands.setTextSelection(draft.length + 1);
	attachComposerDictation(editor, sessionId);
	await tick();
}
const type = () => editor.view.dom.focus();
const showIsland = () => render(VoiceIsland, { onReturn: vi.fn() });

beforeEach(async () => {
	vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date', 'performance'] });
	stop = vi.fn().mockResolvedValue('spoken words');
	mocks.start.mockImplementation(async (callbacks: SttStreamHandlers) => {
		handlers = callbacks;
		callbacks.onCapture?.();
		return { stop, abort: vi.fn(), getText: vi.fn() };
	});
	writeText = vi.fn().mockResolvedValue(undefined);
	Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
	// jsdom has no editing commands. Every refusal here is the browser's own path.
	execCommand.mockReturnValue(false);
	Object.defineProperty(document, 'execCommand', { configurable: true, value: execCommand });
	const box = document.body.appendChild(document.createElement('div'));
	// jsdom has no layout to scroll by.
	editor = new Editor({ element: box, extensions: [StarterKit], content: '', editorProps: { handleScrollToSelection: () => true } });
	editor.view.dom.tabIndex = 0;
	await open('a', 'Draft A');
});
afterEach(() => {
	cancelVoiceInput();
	globalSttState.update((s) => ({ ...s, undelivered: null }));
	cleanup();
	editor.destroy();
	document.body.replaceChildren();
	mocks.home.open = false;
	layout.set({ activeView: { type: 'session' } });
	call.set({ status: 'idle', sessionId: null });
	Reflect.deleteProperty(navigator, 'clipboard');
	vi.useRealTimers();
	vi.clearAllMocks();
});

describe('a call island open over the chat being dictated into (S18)', () => {
	it.each(['island first', 'recorder first'])('Escape closes the island and keeps the dictation: %s', async (order) => {
		await open('b', 'Draft B');
		call.set({ status: 'live', sessionId: 'a', startedAt: Date.now() });
		const recorder = () => render(VoiceRecorder, { sessionId: 'b', onTranscription: vi.fn(), onStart: () => startComposerDictation(editor, 'b') });
		showIsland();
		recorder();
		if (order === 'island first') await fireEvent.click(pill());
		await fireEvent.click(button('Start voice input'));
		await flush();
		if (order === 'recorder first') await fireEvent.click(pill());
		handlers.onTranscript?.('private words');
		await tick();
		expect(isOpen()).toBe(true);

		await escape();
		expect(isOpen()).toBe(false);
		// The same press held down, or doubled.
		await escape(true);
		await vi.advanceTimersByTimeAsync(300);
		await escape();
		expect(get(globalSttState).isRecording).toBe(true);
		expect(editor.getText()).toBe('Draft B private words');

		// With the island closed Escape is the composer's again.
		await vi.advanceTimersByTimeAsync(1000);
		await escape();
		expect(get(globalSttState).isRecording).toBe(false);
		expect(editor.getText()).toBe('Draft B');
		expect(island()).toBeTruthy();
	});
});

describe('a dictation that fails under the phone home (S17)', () => {
	it('opens the island with its chat and error, and no other composer shows it', async () => {
		stop.mockRejectedValue(new Error('Lost the connection'));
		startComposerDictation(editor, 'a');
		await flush();
		mocks.home.open = true;
		showIsland();
		triggerToggle();
		await flush();
		expect(isOpen()).toBe(true);
		expect(pill().textContent).toContain('Release plan');
		expect(screen.getByRole('alert').textContent).toBe('Lost the connection');

		mocks.home.open = false;
		const shown = { error: null as string | null };
		render(VoiceRecorder, { sessionId: 'b', onTranscription: vi.fn(), get error() { return shown.error; }, set error(value) { shown.error = value; } });
		await open('b', 'Draft B');
		expect(shown.error).toBeNull();
		expect(pill().textContent).toContain('Release plan');
		await fireEvent.click(button('Dismiss voice input error'));
		expect(island()).toBeNull();
	});
});

describe('hotkey words and the chat they were started in (S19)', () => {
	async function speak() { triggerToggle(); await flush(); }
	/** Start and finish, with the transcription still on its way. */
	async function pending() {
		let arrive!: (text: string) => void;
		stop.mockImplementation(() => new Promise((resolve) => { arrive = resolve; }));
		await speak();
		await speak();
		return async (text = 'spoken words') => { arrive(text); await flush(); };
	}

	it('never go into another chat, and wait in the island under the name of theirs', async () => {
		showIsland();
		type();
		const arrive = await pending();
		await open('b', 'Draft B');
		type();
		await arrive();
		expect(editor.getText()).toBe('Draft B');
		expect(execCommand).not.toHaveBeenCalledWith('insertText', expect.anything(), expect.anything());
		expect(isOpen()).toBe(true);
		expect(pill().textContent).toContain('Release plan');
		expect(screen.getByRole('alert').textContent).toContain('you left the chat');
		expect(screen.getByText('spoken words')).toBeTruthy();
		expect(button('Open chat')).toBeTruthy();
	});
	it('stay out of another chat too when the cursor was nowhere at the start', async () => {
		showIsland();
		const arrive = await pending();
		await open('b', 'Draft B');
		type();
		await arrive();
		expect(editor.getText()).toBe('Draft B');
		expect(get(globalSttState).undelivered).toMatchObject({ text: 'spoken words', sessionId: 'a' });
	});
	it('go to their message box although the cursor has moved on, also after a visit elsewhere', async () => {
		showIsland();
		type();
		const arrive = await pending();
		await open('b', 'Draft B');
		await open('a', 'Draft A');
		const search = document.body.appendChild(document.createElement('input'));
		search.focus();
		await arrive();
		expect(editor.getText()).toBe('Draft A spoken words');
		expect(search.value).toBe('');
		expect(island()).toBeNull();
	});
	it('follow a new chat that is sent, but not into the next new chat', async () => {
		mocks.generation++;
		active.set({ sessionId: null });
		type();
		let arrive = await pending();
		active.set({ sessionId: 'sent' });
		await arrive();
		expect(editor.getText()).toBe('Draft A spoken words');

		mocks.generation++;
		active.set({ sessionId: null });
		arrive = await pending();
		mocks.generation++;
		await arrive('more words');
		expect(editor.getText()).toBe('Draft A spoken words');
		expect(get(globalSttState).undelivered?.text).toBe('more words');
	});
	it('stay out of the answer field of another chat', async () => {
		showIsland();
		const answer = () => {
			const field = document.createElement('textarea');
			document.body.append(field);
			field.focus();
			return field;
		};
		answer();
		const arrive = await pending();
		await open('b', 'Draft B');
		const other = answer();
		await arrive();
		expect(other.value).toBe('');
		expect(execCommand).not.toHaveBeenCalledWith('insertText', expect.anything(), expect.anything());
		expect(pill().textContent).toContain('Release plan');
		expect(screen.getByText('spoken words')).toBeTruthy();
	});
	it('go to the cursor as before when they were started outside a chat', async () => {
		layout.set({ activeView: { type: 'settings' } });
		showIsland();
		const arrive = await pending();
		const field = document.body.appendChild(document.createElement('textarea'));
		field.value = 'Say: ';
		field.focus();
		field.setSelectionRange(5, 5);
		await arrive();
		expect(field.value).toBe('Say: spoken words');
		expect(writeText).toHaveBeenCalledWith('spoken words');
		expect(island()).toBeNull();
	});
});

describe('hotkey words with no field and no clipboard (S20)', () => {
	const denied = () => writeText.mockRejectedValue(new Error('denied'));
	async function dictate(text = 'spoken words') {
		stop.mockResolvedValue(text);
		triggerToggle(); await flush();
		triggerToggle(); await flush();
	}

	it('stay in the island until they are copied', async () => {
		denied();
		showIsland();
		await dictate();
		expect(isOpen()).toBe(true);
		expect(pill().textContent).toContain('Failed');
		expect(screen.getByRole('alert').textContent).toContain('clipboard');
		expect(screen.getByText('spoken words')).toBeTruthy();
		expect(reloadBlockers()).toContain('dictation');

		await fireEvent.click(button('Copy'));
		await flush();
		expect(screen.getByRole('alert').textContent).toContain('Could not copy');
		expect(screen.getByText('spoken words')).toBeTruthy();

		writeText.mockResolvedValue(undefined);
		await fireEvent.click(button('Copy'));
		await flush();
		expect(writeText).toHaveBeenLastCalledWith('spoken words');
		expect(island()).toBeNull();
		expect(reloadBlockers()).not.toContain('dictation');
	});
	it('a checkbox is no place for words', async () => {
		denied();
		const box = document.body.appendChild(document.createElement('input'));
		box.type = 'checkbox';
		box.focus();
		await dictate();
		expect(box.value).toBe('on');
		expect(get(globalSttState).undelivered?.text).toBe('spoken words');
	});
	it('Escape never discards them, and is the page\'s own once the island is closed', async () => {
		denied();
		showIsland();
		await dictate();
		await escape();
		expect(isOpen()).toBe(false);
		await vi.advanceTimersByTimeAsync(1000);
		expect(await escape()).toBe(true);
		expect(get(globalSttState).undelivered?.text).toBe('spoken words');
		await fireEvent.click(pill());
		await fireEvent.click(button('Discard voice input'));
		expect(island()).toBeNull();
	});
	it('survive the next dictation, finished or discarded', async () => {
		denied();
		showIsland();
		await dictate('first');
		triggerToggle(); await flush();
		expect(pill().textContent).toContain('Listening');
		expect(screen.queryByText('first')).toBeNull();
		await fireEvent.click(button('Discard voice input'));
		expect(screen.getByText('first')).toBeTruthy();
		await dictate('second');
		expect(get(globalSttState).undelivered?.text).toBe('first\nsecond');
	});
	it('do not take over a dictation in the composer in sight', async () => {
		denied();
		showIsland();
		await dictate();
		startComposerDictation(editor, 'a');
		await flush();
		expect(pill().textContent).toContain('Failed');
		await fireEvent.click(button('Discard voice input'));
		expect(island()).toBeNull();
		expect(get(globalSttState).isRecording).toBe(true);
	});
});
