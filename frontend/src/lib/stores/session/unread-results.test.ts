import { beforeEach, describe, expect, it } from 'vitest';
import type { SessionCardStatus } from '$lib/components/layout/session-card-data';
import { observeResults, resetUnreadResultsForTest, seeResult, showResult, stopObservingResults, unreadResults } from './unread-results';

const KEY = 'aihub_sidebarUnreadResults';
const row = (id: string, status: SessionCardStatus, active = true) => ({ id, status, active });
const marked = () => [...unreadResults.current.keys()];

beforeEach(() => {
	localStorage.clear();
	resetUnreadResultsForTest();
});

describe('unread results', () => {
	it('marks a chat seen running and then seen to finish while not on screen', () => {
		observeResults([row('a', 'working')], null, 1);
		expect(marked()).toEqual([]);
		observeResults([row('a', 'done')], null, 2);
		expect(unreadResults.current.get('a')).toBe(2);
		expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual({ a: 2 });
	});

	it.each(['working', 'queued', 'parked', 'needs_permission', 'has_question'] as const)(
		'counts %s as running, and every normal ending as a result',
		(running) => {
			for (const [i, ended] of (['done', 'pr', 'pr_merged'] as const).entries()) {
				const id = `${running}-${i}`;
				observeResults([row(id, running)], null, 1);
				observeResults([row(id, ended)], null, 2);
				expect(unreadResults.current.has(id)).toBe(true);
			}
		}
	);

	it('never marks a chat it did not watch finish', () => {
		// First sight of a finished chat: it may have finished days ago.
		observeResults([row('a', 'done')], null, 1);
		// A chat at rest that only changes how it rests.
		observeResults([row('b', 'idle')], null, 1);
		observeResults([row('b', 'done')], null, 2);
		expect(marked()).toEqual([]);
	});

	it('does not mark a stopped, failed or asking ending', () => {
		for (const ended of ['stopped', 'failed', 'await', 'idle'] as const) {
			observeResults([row(ended, 'working')], null, 1);
			observeResults([row(ended, ended)], null, 2);
		}
		expect(marked()).toEqual([]);
		// And a normal ending after one of those is not a result of a watched run.
		observeResults([row('stopped', 'done')], null, 3);
		expect(marked()).toEqual([]);
	});

	it('never marks the chat on screen, and clears a mark when its chat is opened', () => {
		observeResults([row('a', 'working'), row('b', 'working')], 'a', 1);
		observeResults([row('a', 'done'), row('b', 'done')], 'a', 2);
		expect(marked()).toEqual(['b']);
		observeResults([row('a', 'done'), row('b', 'done')], 'b', 3);
		expect(marked()).toEqual([]);
		expect(localStorage.getItem(KEY)).toBeNull();
		// Looking away again does not bring it back.
		observeResults([row('a', 'done'), row('b', 'done')], null, 4);
		expect(marked()).toEqual([]);
	});

	it('clears a mark when a new turn starts or the chat is settled', () => {
		observeResults([row('a', 'working'), row('b', 'working')], null, 1);
		observeResults([row('a', 'done'), row('b', 'done')], null, 2);
		observeResults([row('a', 'working'), row('b', 'done', false)], null, 3);
		expect(marked()).toEqual([]);
		// The new turn's own result is marked in its turn.
		observeResults([row('a', 'pr')], null, 4);
		expect(unreadResults.current.get('a')).toBe(4);
	});

	it('does not mark a chat that finished while settled', () => {
		observeResults([row('a', 'working', false)], null, 1);
		observeResults([row('a', 'done', false)], null, 2);
		expect(marked()).toEqual([]);
	});

	it('lets the last state stand while a worker is offline or unknown', () => {
		observeResults([row('a', 'working')], null, 1);
		observeResults([row('a', 'offline')], null, 2);
		observeResults([row('a', 'unknown')], null, 3);
		observeResults([row('a', 'done')], null, 4);
		expect(unreadResults.current.get('a')).toBe(4);
		// A mark survives its worker dropping off.
		observeResults([row('a', 'offline')], null, 5);
		expect(marked()).toEqual(['a']);
	});

	it('keeps the mark of a row the list no longer shows', () => {
		observeResults([row('a', 'working')], null, 1);
		observeResults([row('a', 'done')], null, 2);
		observeResults([row('b', 'idle')], null, 3);
		observeResults([], null, 4);
		expect(marked()).toEqual(['a']);
	});

	it('keeps the time a result arrived, not the time it was last looked over', () => {
		observeResults([row('a', 'working')], null, 1);
		observeResults([row('a', 'done')], null, 2);
		const before = unreadResults.current;
		observeResults([row('a', 'done')], null, 9);
		expect(unreadResults.current.get('a')).toBe(2);
		// Nothing changed, so nobody is told.
		expect(unreadResults.current).toBe(before);
	});

	it('reads its marks back after a reload, and ignores storage it cannot read', () => {
		localStorage.setItem(KEY, JSON.stringify({ a: 5, b: 'soon', c: null }));
		resetUnreadResultsForTest();
		expect([...unreadResults.current]).toEqual([['a', 5]]);
		for (const bad of ['not json', '[1,2]', '"text"', 'null']) {
			localStorage.setItem(KEY, bad);
			resetUnreadResultsForTest();
			expect(marked()).toEqual([]);
		}
	});

	it('keeps the newest two hundred marks', () => {
		const ids = Array.from({ length: 205 }, (_, i) => `s${i}`);
		observeResults(ids.map((id) => row(id, 'working')), null, 0);
		ids.forEach((id, i) => observeResults([row(id, 'done')], null, i + 1));
		expect(unreadResults.current.size).toBe(200);
		expect(unreadResults.current.has('s0')).toBe(false);
		expect(unreadResults.current.has('s4')).toBe(false);
		expect(unreadResults.current.has('s5')).toBe(true);
		expect(unreadResults.current.has('s204')).toBe(true);
	});

	// Another tab's write arrives as a storage event; this page's own do not.
	const fromOtherTab = (marks: Record<string, number>) => {
		if (Object.keys(marks).length) localStorage.setItem(KEY, JSON.stringify(marks));
		else localStorage.removeItem(KEY);
		window.dispatchEvent(new StorageEvent('storage', { key: KEY }));
	};

	it('drops a mark another tab read, and never writes it back', () => {
		observeResults([row('a', 'working'), row('b', 'working')], null, 1);
		observeResults([row('a', 'done'), row('b', 'working')], null, 2);
		expect(marked()).toEqual(['a']);

		fromOtherTab({});
		expect(marked()).toEqual([]);

		// A later result here is saved without the one read over there.
		observeResults([row('a', 'done'), row('b', 'done')], null, 3);
		expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual({ b: 3 });
	});

	it('takes a mark another tab set, and clears it for the chat on screen here', () => {
		observeResults([row('a', 'done')], 'a', 1);
		fromOtherTab({ a: 2 });
		expect(marked()).toEqual(['a']);

		observeResults([row('a', 'done')], 'a', 3);
		expect(marked()).toEqual([]);
		expect(localStorage.getItem(KEY)).toBeNull();
	});

	it('reads a result the moment its chat is opened, whatever the list holds', () => {
		observeResults([row('a', 'working')], null, 1);
		observeResults([row('a', 'done')], null, 2);
		seeResult('a');
		expect(marked()).toEqual([]);
		expect(localStorage.getItem(KEY)).toBeNull();
		// Nothing to read is nothing to save.
		const before = unreadResults.current;
		seeResult('a');
		expect(unreadResults.current).toBe(before);
	});

	it('forgets what was running when the list stops watching, and keeps its marks', () => {
		observeResults([row('a', 'working'), row('b', 'working')], null, 1);
		observeResults([row('a', 'done'), row('b', 'working')], null, 2);
		stopObservingResults();
		// b finished unwatched, perhaps in front of the user: no mark for it.
		observeResults([row('a', 'done'), row('b', 'done')], null, 3);
		expect(marked()).toEqual(['a']);
	});

	it('drops a mark another tab sets for the chat on screen, with no list mounted to notice', () => {
		// The layout shows chat a; nothing calls observeResults (a narrow window).
		showResult('a');
		fromOtherTab({ a: 2, b: 3 });
		expect(marked()).toEqual(['b']);
		expect(JSON.parse(localStorage.getItem(KEY)!)).toEqual({ b: 3 });

		// Off screen again, another tab's mark for it stands.
		showResult(null);
		fromOtherTab({ a: 4, b: 3 });
		expect(marked()).toEqual(['a', 'b']);
	});

	it('reads the result of a chat as it comes on screen', () => {
		observeResults([row('a', 'working')], null, 1);
		observeResults([row('a', 'done')], null, 2);
		showResult('a');
		expect(marked()).toEqual([]);
	});
});
