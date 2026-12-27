import { beforeEach, describe, expect, it } from 'vitest';
import { bumpInitGeneration } from '$lib/stores/session/session-init';
import { readDraft, writeDraft } from '$lib/stores/session/draft-persistence';
import {
	captureDestination, keepRefusedSend, movedAwayFrom, stillAtDestination
} from './send-destination';

const doc = (text: string) => JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'text', text }] }] });
const EMPTY = JSON.stringify({ type: 'doc', content: [{ type: 'paragraph' }] });
const texts = (draft: string | null) =>
	JSON.parse(draft ?? '{"content":[]}').content.map((p: { content?: { text: string }[] }) => p.content?.[0]?.text ?? '');

beforeEach(() => {
	sessionStorage.clear();
});

describe('send destination (#1077)', () => {
	it('holds until a navigation or another chat', () => {
		const at = captureDestination({ sessionId: 'a', editorOwner: 'a' });
		expect(stillAtDestination(at, { sessionId: 'a', editorOwner: 'a' })).toBe(true);
		expect(stillAtDestination(at, { sessionId: 'b', editorOwner: 'b' })).toBe(false);
		bumpInitGeneration();
		expect(stillAtDestination(at, { sessionId: 'a', editorOwner: 'a' })).toBe(false);
		// Reopened the same chat: not moved away, though the send is off.
		expect(movedAwayFrom(at, { sessionId: 'a', editorOwner: 'a' })).toBe(false);
		expect(movedAwayFrom(at, { sessionId: null, editorOwner: null })).toBe(true);
	});

	it('during a reload\'s restore the chat is the one the editor holds', () => {
		const at = captureDestination({ sessionId: null, editorOwner: 'a' });
		expect(at.chat).toBe('a');
		// The restore lands: the store adopts the same chat.
		expect(stillAtDestination(at, { sessionId: 'a', editorOwner: 'a' })).toBe(true);
		// New chat instead.
		bumpInitGeneration();
		expect(stillAtDestination(at, { sessionId: null, editorOwner: null })).toBe(false);
		expect(movedAwayFrom(at, { sessionId: null, editorOwner: null })).toBe(true);
	});

	it('a New chat that adopted the session its own send created has not moved (#1636)', () => {
		const at = captureDestination({ sessionId: null, editorOwner: null });
		expect(stillAtDestination(at, { sessionId: 'x', editorOwner: 'x' })).toBe(false);
		expect(movedAwayFrom(at, { sessionId: 'x', editorOwner: 'x' })).toBe(false);
		bumpInitGeneration();
		expect(movedAwayFrom(at, { sessionId: 'x', editorOwner: 'x' })).toBe(true);
		// Another New chat is not the one it was typed in.
		expect(movedAwayFrom(at, { sessionId: null, editorOwner: null })).toBe(true);
	});

	// Review S4: two called-off sends for one chat share the text typed after them.
	it('keeps every called-off message for a chat, in send order, whichever recovers first', () => {
		for (const order of [[0, 1], [1, 0]]) {
			sessionStorage.clear();
			const sent = [captureDestination({ sessionId: 'a', editorOwner: 'a' }), captureDestination({ sessionId: 'a', editorOwner: 'a' })];
			writeDraft('a', doc('third draft'));
			for (const i of order) keepRefusedSend(sent[i], 'a', doc(i === 0 ? 'first' : 'second'));
			expect(texts(readDraft('a'))).toEqual(['first', 'second', 'third draft']);
		}
	});

	it('a later called-off send does not bring back messages already recovered', () => {
		const first = captureDestination({ sessionId: 'a', editorOwner: 'a' });
		keepRefusedSend(first, 'a', doc('first'));
		// Back in chat A, the recovered text was sent; a new message is called off.
		writeDraft('a', EMPTY);
		const next = captureDestination({ sessionId: 'a', editorOwner: 'a' });
		keepRefusedSend(next, 'a', doc('next'));
		expect(texts(readDraft('a'))).toEqual(['next']);
	});

	// #1444: a refused send reads the chat's draft at that moment, never what a
	// composer held when it left the chat.
	it('puts a refused send in front of its chat\'s draft as it is now, and leaves New chat\'s alone', () => {
		writeDraft(null, doc('new chat words'));
		const at = captureDestination({ sessionId: 'a', editorOwner: 'a' });
		writeDraft('a', doc('newer'), { preserveNewChat: true });
		keepRefusedSend(at, 'a', doc('sent'));
		expect(texts(readDraft('a'))).toEqual(['sent', 'newer']);
		expect(readDraft(null)).toBe(doc('new chat words'));
	});
});
