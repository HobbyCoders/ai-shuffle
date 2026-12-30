import { Editor } from '@tiptap/core';
import { get, writable } from 'svelte/store';
import { addBlocks, draftDocument } from '$lib/components/chat/tiptap/add-blocks';
import { createLiveDictation } from '$lib/components/chat/tiptap/liveDictation';
import { activeSession } from '$lib/stores/active-session';
import { hasComposerDraft } from '$lib/stores/session/composer-suggestion';
import { onDraftWritten, writeDraft } from '$lib/stores/session/draft-persistence';
import { getInitGeneration } from '$lib/stores/session/session-init';
import { sessionOwnerEpoch, sessionOwnerBoundary } from '$lib/stores/session-owner';
import { cancelVoiceInput, dropUndelivered, globalSttState, keepUndelivered, LEFT_CHAT_ERROR, toggleVoiceInput } from './globalStt';

// Capture belongs to a draft, not to the mounted composer. A detached editor
// retains file chips, user edits and dictation character positions during navigation.
export const composerDictation = writable<{ sessionId: string | null; attached: boolean } | null>(null);
let run: ReturnType<typeof createRun> | null = null;
/** The navigation the last run's new chat was last open in. A new chat gets its id without one. */
let generation = 0;
let ownerEpoch = sessionOwnerEpoch();
sessionOwnerBoundary.subscribe(() => {
	const next = sessionOwnerEpoch();
	if (next !== ownerEpoch) {
		ownerEpoch = next;
		cancelVoiceInput({ discard: false });
		dropUndelivered();
	}
});

// A run that ends with an error keeps its owner until the error is cleared. Its
// own composer shows it, or the voice island while that composer is out of sight
// (also under the phone's home), never the composer of whatever chat is open.
globalSttState.subscribe((stt) => {
	if (!run && (!stt.error || stt.isPreparing || stt.isRecording || stt.isTranscribing)) composerDictation.set(null);
});

function createRun(editor: Editor, startedIn: string | null) {
	let sessionId = startedIn;
	const epoch = sessionOwnerEpoch();
	const dictation = createLiveDictation(editor);
	let detached = false;
	let settled = false;
	/** The new chat was sent and left before it had an id: no draft is this run's any more. */
	let left = false;
	let sent = false;
	let heard = '';
	const current = () => !settled && epoch === sessionOwnerEpoch();
	function persist(updateStore = detached, preserveNewChat = true) {
		if (!current() || editor.isDestroyed) return;
		const draft = JSON.stringify(editor.getJSON());
		activeSession.saveDraftForSession(sessionId, draft);
		writeDraft(sessionId, draft, { preserveNewChat });
		if (updateStore && get(activeSession).sessionId === sessionId) activeSession.setDraft(draft);
	}
	function finish(discard = false) {
		if (settled) return;
		const lost = left && !discard && current() ? heard : '';
		if (!left) {
			if (discard && current()) dictation.discard();
			persist();
		}
		settled = true;
		stopFollowing();
		stopListening();
		dictation.destroy();
		if (detached) editor.destroy();
		// The draft stays named until its outcome is known (above).
		if (run === controller) run = null;
		if (lost) keepUndelivered(lost, null, LEFT_CHAT_ERROR);
	}
	/** The new chat took its id where it is: its words and their draft go with it. */
	function adopt(id: string) {
		sessionId = id;
		// Called from the store's own notification: never write to it here.
		// The New Chat slot is this draft's until now, and another draft's after.
		persist(false, false);
		composerDictation.set({ sessionId, attached: !detached });
	}
	/** The next new chat gets none of these words. They wait in the voice island. */
	function leave() {
		dictation.discard();
		persist(false);
		left = true;
		composerDictation.set({ sessionId, attached: false });
	}
	const stopFollowing = activeSession.subscribe((state) => {
		if (sessionId !== null || left || !current()) return;
		const navigation = getInitGeneration();
		if (sent && navigation !== generation) leave();
		else if (state.sessionId) {
			if (state.createdFromComposer && navigation === generation) adopt(state.sessionId);
		} else {
			// Not sent yet, New chat keeps one draft however often it is opened.
			generation = navigation;
			sent = !!state.createdFromComposer && (state.isCreatingWorktree || state.messages.length > 0);
		}
	});
	// Its composer is gone: what is added to its chat's draft meanwhile (a refused
	// message, a finished upload) goes into the copy too, or the next save loses it.
	const stopListening = onDraftWritten((chat, draft) => {
		if (detached && !left && chat === sessionId && hasComposerDraft(draft)) addBlocks(editor, draftDocument(draft), true);
	});
	const controller = {
		get sessionId() { return sessionId; },
		write(text: string) {
			if (!current()) return;
			heard = text;
			if (left) return;
			dictation.write(text);
			persist();
		},
		finish,
		detach(leaving: Editor) {
			if (settled || left || detached || editor !== leaving || editor.isDestroyed) return;
			const copy = new Editor({ extensions: editor.options.extensions, content: editor.getJSON() });
			copy.commands.setTextSelection(editor.state.selection.from);
			dictation.moveTo(copy);
			editor = copy;
			detached = true;
			persist();
			composerDictation.set({ sessionId, attached: false });
		},
		attach(next: Editor) {
			if (!current() || !detached || next.isDestroyed) return;
			next.commands.setContent(editor.getJSON());
			dictation.moveTo(next);
			editor.destroy();
			editor = next;
			detached = false;
			if (left) return;
			composerDictation.set({ sessionId, attached: true });
		}
	};
	return controller;
}

/** Words are being spoken into the composer on screen, or are on their way to it.
 *  The hotkey's go where the cursor is, so they count wherever it was pressed. */
export function dictatingIntoComposer(): boolean {
	const stt = get(globalSttState);
	return (stt.isPreparing || stt.isRecording || stt.isTranscribing)
		&& (stt.source === 'global' || get(composerDictation)?.attached !== false);
}

export function startComposerDictation(editor: Editor, sessionId: string | null) {
	const state = get(globalSttState);
	if (editor.isDestroyed || state.isPreparing || state.isRecording || state.isTranscribing) return;
	run?.finish();
	generation = getInitGeneration();
	const owner = createRun(editor, sessionId);
	run = owner;
	composerDictation.set({ sessionId, attached: true });
	toggleVoiceInput(owner.write, {
		onText: owner.write,
		onCommit: () => owner.finish(),
		onDiscard: () => owner.finish(true)
	});
}

export function detachComposerDictation(editor: Editor | null | undefined) {
	if (!editor) return;
	if (run) run.detach(editor);
	else composerDictation.update((failed) => failed && { ...failed, attached: false });
}

export function attachComposerDictation(editor: Editor | null | undefined, sessionId: string | null) {
	if (!editor) return;
	if (run) {
		if (run.sessionId === sessionId) run.attach(editor);
		return;
	}
	const failed = get(composerDictation);
	if (!failed) return;
	const mine = failed.sessionId === null ? getInitGeneration() === generation : failed.sessionId === sessionId;
	const next = mine ? { sessionId, attached: true } : { ...failed, attached: false };
	if (next.sessionId !== failed.sessionId || next.attached !== failed.attached) composerDictation.set(next);
}
