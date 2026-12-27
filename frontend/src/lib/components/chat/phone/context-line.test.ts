import { describe, expect, it } from 'vitest';
import { newChatNotes, projectSwipe, writtenLarge } from './context-line';

describe('a new chat on the phone', () => {
	it('says nothing about where it runs until that differs from the usual', () => {
		expect(newChatNotes({})).toEqual([]);
		expect(newChatNotes({ pickedWorkerName: 'Worker B' })).toEqual([{ about: 'worker', text: 'Runs on Worker B' }]);
	});

	it('leads with why Send waits', () => {
		const [first] = newChatNotes({ agentNeeded: 'Choose an agent to send', pickedWorkerName: 'Worker B' });
		expect(first).toEqual({ about: 'agent', text: 'Choose an agent to send', tone: 'warning' });
	});

	it('warns about the plan only when it runs low, and harder when it is used up', () => {
		expect(newChatNotes({ plan: { text: 'Plan 6% left', over: false } })).toEqual([{ about: 'usage', text: 'Plan 6% left', tone: 'warning' }]);
		expect(newChatNotes({ plan: { text: 'Plan used up', over: true } })[0].tone).toBe('danger');
	});

	it('takes a clear sideways swipe for a project, and nothing else', () => {
		expect([projectSwipe(-60, 10), projectSwipe(60, 10)]).toEqual([1, -1]);
		expect([projectSwipe(-43, 0), projectSwipe(-60, 50), projectSwipe(0, 90)]).toEqual([0, 0, 0]);
	});

	it('does not flip its size back and forth around the limit', () => {
		expect(writtenLarge(89, true)).toBe(true);
		expect(writtenLarge(90, true)).toBe(false);
		expect(writtenLarge(80, false)).toBe(false);
		expect(writtenLarge(69, false)).toBe(true);
	});
});
