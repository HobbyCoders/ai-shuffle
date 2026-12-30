import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Editor } from '@tiptap/core';
import { createChatEditor } from '$lib/components/chat/tiptap/editorConfig';
import { get } from 'svelte/store';
import type { SttStreamHandlers } from './sttStream';

const mocks = vi.hoisted(() => ({ start: vi.fn(), capability: vi.fn(), settings: vi.fn(), save: vi.fn(), mirror: vi.fn() }));
vi.mock('$app/env', () => ({ browser: true }));
vi.mock('$lib/api/voice', () => ({ loadVoiceSettings: mocks.settings }));
vi.mock('./keyboard', () => ({ registerShortcut: vi.fn() }));
vi.mock('$lib/stores/hotkeyPreferences.svelte', () => ({ hotkeyPreferences: {} }));
vi.mock('$lib/utils/earcon', () => ({ playEarcon: vi.fn(), primeEarcons: vi.fn(), setEarconsEnabled: vi.fn() }));
vi.mock('./sttStream', () => ({ fetchSttCapability: mocks.capability, startSttStream: mocks.start, SttUnsupportedError: class extends Error {} }));
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: { ...writable({sessionId:'a'}), saveDraftForSession: mocks.save, setDraft: vi.fn() } };
});
vi.mock('$lib/stores/session/draft-persistence', () => ({ writeDraft: mocks.mirror, onDraftWritten: () => () => {} }));
import { activeSession } from '$lib/stores/active-session';
import { bumpInitGeneration } from '$lib/stores/session/session-init';
import { bindSessionOwner } from '$lib/stores/session-owner';
import { cancelVoiceInput, clearError, dropUndelivered, globalSttState, triggerToggle } from './globalStt';
import { startComposerDictation, detachComposerDictation, attachComposerDictation, composerDictation } from './composerDictation';

describe('session-owned dictation through the capture producer', () => {
	let editors: Editor[];
	let handlers: SttStreamHandlers;
	let stop: ReturnType<typeof vi.fn>;
	function editor(text: string) {
		const result = createChatEditor({element:document.createElement('div'), initialContent:text});
		result.commands.setTextSelection(text.length + 1);
		editors.push(result);
		return result;
	}
	beforeEach(() => {
		vi.useFakeTimers(); editors = [];
		mocks.settings.mockResolvedValue({voice_input_mode:'toggle'});
		mocks.capability.mockResolvedValue({supported:true, partials:true});
		stop = vi.fn().mockResolvedValue('private final');
		mocks.start.mockImplementation(async (callbacks: SttStreamHandlers) => {
			handlers = callbacks; callbacks.onCapture?.();
			return {stop, abort:vi.fn(), getText:vi.fn()};
		});
	});
	afterEach(() => { cancelVoiceInput(); editors.forEach(e => e.destroy()); vi.useRealTimers(); vi.clearAllMocks(); });
	async function start(e: Editor) { startComposerDictation(e, 'a'); await vi.advanceTimersByTimeAsync(0); }
	it('keeps recording through navigation, then delivers the final text only to the original draft', async () => {
		const a = editor('Draft A'); await start(a);
		handlers.onTranscript?.('private');
		a.commands.insertContentAt(1, 'My ');
		detachComposerDictation(a);
		a.commands.setContent('<p>Draft B</p>');
		handlers.onTranscript?.('private continued');
		expect(a.getText()).toBe('Draft B');
		expect(get(globalSttState).isRecording).toBe(true);
		expect(get(composerDictation)).toEqual({sessionId:'a', attached:false});
		triggerToggle(); await vi.advanceTimersByTimeAsync(0);
		expect(mocks.save).toHaveBeenLastCalledWith('a', expect.stringContaining('My Draft A private final'));
		expect(a.getText()).toBe('Draft B');
		expect(get(composerDictation)).toBeNull();
		expect(get(globalSttState).isTranscribing).toBe(false);
	});
	it('survives editor destruction during preparation and reattaches without duplicating speech', async () => {
		let ready!: () => void;
		mocks.start.mockImplementation(callbacks => new Promise(resolve => {
			handlers = callbacks;
			ready = () => { callbacks.onCapture?.(); resolve({stop, abort:vi.fn(), getText:vi.fn()}); };
		}));
		const a = editor('Draft A'); await start(a);
		detachComposerDictation(a); a.destroy();
		ready(); await vi.advanceTimersByTimeAsync(0);
		handlers.onTranscript?.('private');
		const back = editor('stale'); attachComposerDictation(back, 'a');
		expect(back.getText()).toBe('Draft A private');
		back.commands.insertContentAt(1, 'My ');
		handlers.onTranscript?.('private continued');
		expect(back.getText()).toBe('My Draft A private continued');
		cancelVoiceInput();
		expect(back.getText()).toBe('My Draft A');
	});
	it('finishes safely after the source editor is destroyed during transcription', async () => {
		let finish!: (text:string) => void;
		stop.mockImplementation(() => new Promise(resolve => {finish=resolve;}));
		const a = editor('Draft A'); await start(a);
		triggerToggle(); await vi.advanceTimersByTimeAsync(0);
		expect(get(globalSttState).isTranscribing).toBe(true);
		detachComposerDictation(a); a.destroy(); finish('final words');
		await vi.advanceTimersByTimeAsync(0);
		expect(mocks.save).toHaveBeenLastCalledWith('a', expect.stringContaining('Draft A final words'));
		expect(get(globalSttState).isTranscribing).toBe(false);
	});
	it('releases the draft controller on a preparation failure', async () => {
		mocks.settings.mockRejectedValueOnce(new Error('offline'));
		const a = editor('Draft A'); await start(a);
		expect(get(globalSttState).isPreparing).toBe(false);
		clearError();
		expect(get(composerDictation)).toBeNull();
		await start(a);
		expect(get(globalSttState).isRecording).toBe(true);
	});
	it('names a finished draft for as long as its error shows, in its own composer or away from it', async () => {
		stop.mockRejectedValue(new Error('Lost the connection'));
		for (const leaveBefore of [true, false]) {
			const a = editor('Draft A'); await start(a);
			if (leaveBefore) detachComposerDictation(a);
			triggerToggle(); await vi.advanceTimersByTimeAsync(0);
			expect(get(globalSttState)).toMatchObject({ error: 'Lost the connection', isTranscribing: false });
			// Under the phone's home the composer is still mounted, so nothing detached it.
			expect(get(composerDictation)).toEqual({sessionId:'a', attached:!leaveBefore});
			detachComposerDictation(a);
			attachComposerDictation(editor('Draft B'), 'b');
			expect(get(composerDictation)).toEqual({sessionId:'a', attached:false});
			attachComposerDictation(editor('Draft A'), 'a');
			expect(get(composerDictation)).toEqual({sessionId:'a', attached:true});
			clearError();
			expect(get(composerDictation)).toBeNull();
		}
	});
	it('forgets the draft on success', async () => {
		await start(editor('Draft A'));
		triggerToggle(); await vi.advanceTimersByTimeAsync(0);
		expect(get(globalSttState).error).toBeNull();
		expect(get(composerDictation)).toBeNull();
	});
	it('keeps an error with a new chat that is sent and takes its id', async () => {
		stop.mockRejectedValue(new Error('Lost the connection'));
		const a = editor('Draft'); startComposerDictation(a, null); await vi.advanceTimersByTimeAsync(0);
		triggerToggle(); await vi.advanceTimersByTimeAsync(0);
		detachComposerDictation(a); attachComposerDictation(a, 'sent');
		expect(get(composerDictation)).toEqual({sessionId:'sent', attached:true});
	});
	describe('started in a new chat', () => {
		const show = (state: object) => (activeSession as unknown as { set(state: object): void }).set({ messages: [], ...state });
		const creating = { sessionId: null, createdFromComposer: true, isCreatingWorktree: true };
		async function startNew() { const a = editor('Draft'); startComposerDictation(a, null); await vi.advanceTimersByTimeAsync(0); return a; }
		afterEach(() => show({ sessionId: 'a' }));
		it('takes the id the chat gets while its composer is out of sight', async () => {
			show(creating);
			const a = await startNew();
			handlers.onTranscript?.('words');
			detachComposerDictation(a); mocks.mirror.mockClear();
			show({ sessionId: 'made', createdFromComposer: true });
			expect(mocks.mirror).toHaveBeenLastCalledWith('made', expect.stringContaining('Draft words'), { preserveNewChat: false });
			handlers.onTranscript?.('words more');
			expect(mocks.mirror.mock.calls.every(([id]) => id === 'made')).toBe(true);
			const back = editor(''); attachComposerDictation(back, 'made');
			expect(back.getText()).toBe('Draft words more');
		});
		it('leaves the next new chat only what was typed when it was left from another page', async () => {
			show(creating);
			const a = await startNew();
			handlers.onTranscript?.('words');
			detachComposerDictation(a);
			bumpInitGeneration(); show({ sessionId: null });
			const next = editor('Draft words'); attachComposerDictation(next, null);
			handlers.onTranscript?.('words more');
			expect(next.getText()).toBe('Draft');
			triggerToggle(); await vi.advanceTimersByTimeAsync(0);
			expect(next.isDestroyed).toBe(false);
			expect(get(globalSttState).undelivered).toMatchObject({ text: 'private final', sessionId: null });
			dropUndelivered();
		});
		it('is still there when an unsent new chat is opened again', async () => {
			show({ sessionId: null });
			const a = await startNew();
			handlers.onTranscript?.('words');
			bumpInitGeneration(); show({ sessionId: 'b' });
			detachComposerDictation(a); a.commands.setContent('<p>Draft B</p>');
			bumpInitGeneration(); show({ sessionId: null });
			attachComposerDictation(a, null);
			handlers.onTranscript?.('words more');
			expect(a.getText()).toBe('Draft words more');
			expect(get(composerDictation)).toEqual({ sessionId: null, attached: true });
		});
	});
	it('stops on account changes without restoring private text into the next account', async () => {
		const a = editor('private draft'); await start(a);
		detachComposerDictation(a); mocks.save.mockClear(); mocks.mirror.mockClear();
		globalSttState.update(s => ({...s, undelivered: {text:'kept secret', error:''}}));
		bindSessionOwner('first', 'second');
		expect(get(globalSttState).undelivered).toBeNull();
		handlers.onTranscript?.('late secret');
		expect(mocks.save).not.toHaveBeenCalled();
		expect(mocks.mirror).not.toHaveBeenCalled();
		expect(get(composerDictation)).toBeNull();
		expect(get(globalSttState).isRecording).toBe(false);
	});
});
