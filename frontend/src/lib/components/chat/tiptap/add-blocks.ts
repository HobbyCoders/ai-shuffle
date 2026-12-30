import type { Editor, JSONContent } from '@tiptap/core';
import { restoreMessageDocument } from './serialization';

/** A saved draft as a document: Tiptap JSON, or plain text from before that. */
export function draftDocument(draft: string): JSONContent {
	try {
		const doc = JSON.parse(draft);
		if (doc?.type === 'doc') return doc;
	} catch { /* plain text */ }
	return restoreMessageDocument(draft);
}

/**
 * Bring `editor` to `draft` by inserting the blocks it lacks. What the editor
 * holds is never replaced, so the caret and a live dictation's place in it hold.
 * False, with nothing changed, when `draft` drops or changes a block the editor
 * holds; with `keepAll` that block stays, after the new ones.
 */
export function addBlocks(editor: Editor, draft: JSONContent, keepAll = false): boolean {
	const held = editor.state.doc;
	let wanted: typeof held;
	try {
		wanted = editor.schema.nodeFromJSON(draft);
	} catch {
		return false; // A draft this editor cannot read block by block.
	}
	const most = Math.min(held.childCount, wanted.childCount);
	let before = 0, after = 0, at = 0;
	// From the end first: a refused message goes in front, also of the same words.
	while (after < most && held.child(held.childCount - 1 - after).eq(wanted.child(wanted.childCount - 1 - after))) after++;
	while (before < most - after && held.child(before).eq(wanted.child(before))) at += held.child(before++).nodeSize;
	if (before + after < held.childCount && !keepAll) return false;
	const missing = Array.from({ length: wanted.childCount - before - after }, (_, i) => wanted.child(before + i));
	if (missing.length) editor.view.dispatch(editor.state.tr.insert(at, missing));
	return true;
}
