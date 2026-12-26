import { describe, expect, it } from 'vitest';
import { newChatNotes, newChatQuestion, writtenLarge } from './context-line';

describe('a new chat on the phone', () => {
	it('says nothing about where it runs until that differs from the usual', () => {
		expect(newChatNotes({})).toEqual([]);
		expect(newChatNotes({ pickedWorkerName: 'Worker B', pickedBranch: 'feature/second' }).map((note) => [note.row, note.text]))
			.toEqual([['worker', 'Runs on Worker B'], ['branch', 'On feature/second']]);
	});

	it('leads with why Send waits', () => {
		const [first] = newChatNotes({ agentNeeded: 'Choose an agent to send', pickedWorkerName: 'Worker B' });
		expect(first).toEqual({ row: 'agent', text: 'Choose an agent to send', needed: true });
	});

	it('asks about the picked project', () => {
		expect(newChatQuestion('Storefront')).toBe('What should change in Storefront?');
		expect(newChatQuestion(null)).toBe('What should we work on?');
	});

	it('does not flip its size back and forth around the limit', () => {
		expect(writtenLarge(89, true)).toBe(true);
		expect(writtenLarge(90, true)).toBe(false);
		expect(writtenLarge(80, false)).toBe(false);
		expect(writtenLarge(69, false)).toBe(true);
	});
});
