/**
 * The chat that hotkey dictation was started in. One composer serves every
 * chat, so the field alone does not say whose words it takes by the time a
 * transcription arrives.
 */
import type { Editor } from '@tiptap/core';
import { get } from 'svelte/store';
import { createLiveDictation } from '$lib/components/chat/tiptap/liveDictation';
import { phoneHome } from '$lib/navigation/phone-home.svelte';
import { activeSession } from '$lib/stores/active-session';
import { layout } from '$lib/stores/layout.svelte';
import { getInitGeneration } from '$lib/stores/session/session-init';

const COMPOSER = '[data-composer-editor], .ProseMirror';

export interface HotkeyTarget {
	sessionId: string | null;
	/** The cursor was in the message box: the words go there and nowhere else. */
	composer: boolean;
	/** The composer still holds this chat. */
	isOpen: () => boolean;
}

export const cursorInComposer = (): boolean => !!document.activeElement?.closest(COMPOSER);

/** The chat on screen now, or null away from every chat. */
export function captureHotkeyTarget(): HotkeyTarget | null {
	const composer = cursorInComposer();
	if (!composer && (phoneHome.open || get(layout).activeView?.type !== 'session')) return null;
	const { sessionId } = get(activeSession);
	const generation = getInitGeneration();
	return {
		sessionId,
		composer,
		// A new chat has no id until it is sent, and the next new chat has none
		// either. Taking the id is no navigation; leaving it is.
		isOpen: () => sessionId === null ? getInitGeneration() === generation : get(activeSession).sessionId === sessionId
	};
}

/** Insert at the composer's own caret, wherever the keyboard is now. */
export function insertIntoComposer(text: string): boolean {
	const editor = document.querySelector<HTMLElement & { editor?: Editor }>(COMPOSER)?.editor;
	if (!editor || editor.isDestroyed || !editor.isEditable) return false;
	const dictation = createLiveDictation(editor);
	dictation.write(text);
	dictation.destroy();
	return true;
}
