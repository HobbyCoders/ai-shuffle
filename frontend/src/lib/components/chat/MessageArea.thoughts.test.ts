/**
 * The whole transcript with a thinking turn in it, folded by the real reducer:
 * what the pill says and opens belongs to the turn and to each thought, not to
 * the component or the row that happens to draw them.
 */
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get, writable } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { activeSession, type ActiveSessionState } from '$lib/stores/active-session';
import { chatPreferences } from '$lib/stores/chatPreferences.svelte';
import { initialState, reduce, type V2SessionState, type WireEvent } from '$lib/stores/session/v2/reducer';
import { thoughtChoices } from '$lib/stores/session/thought-choices';
import type { PendingPeerMessage } from '$lib/stores/types';
import MessageArea from './MessageArea.svelte';
import { TRANSCRIPT_PRESENTATION } from './TranscriptHydrationBoundary.svelte';

/** Longer than the pill waits before it changes its word. */
const SETTLED = 700;

/** One chat's event log, folded as the feed folds it. */
function chat(id: string) {
	let seq = 0;
	let state: V2SessionState = initialState();
	let peers: PendingPeerMessage[] = [];
	const log = {
		add(type: string, fields: Record<string, unknown> = {}) {
			seq += 1;
			state = reduce(state, {
				type, id: `${id}-${seq}`, seq, session_id: id, created_at: new Date().toISOString(), ...fields
			} as WireEvent);
			return log;
		},
		start: (turn = 't1') => log.add('turn.started', { turn_id: turn }).add('message.user', { content: `Ask ${turn}`, turn_id: turn }),
		think: (text: string) => log.add('assistant.thinking_delta', { text }),
		call: (tool: string) => log.add('tool.use', { tool_use_id: `${id}-${tool}`, name: 'Bash', input: { command: tool } }),
		answered: (tool: string) => log.add('tool.result', { tool_use_id: `${id}-${tool}`, name: 'Bash', content: 'ok', is_error: false }),
		end: () => log.add('assistant.text_delta', { text: 'The answer.' }).add('turn.completed', { turn_id: 't1' }),
		peer(message: string) {
			peers = [...peers, { id: `${id}-peer-${peers.length}`, content: message, senderLabel: 'Peer', senderSessionId: 'peer', queuedAt: Date.now() }];
			return log;
		},
		view: (): ActiveSessionState => ({
			...get(activeSession), sessionId: id, isLoadingSession: false, isRestoringSession: false,
			messages: [...state.messages], isStreaming: state.isStreaming, liveTurnId: state.liveTurnId,
			liveThoughtId: state.openThinkingId, liveCompaction: state.compaction ?? null, turnParked: state.parked,
			pendingPeerMessages: peers
		})
	};
	return log;
}

let presented: ReturnType<typeof writable<ActiveSessionState>>;
let root: HTMLElement;
/** Shows a chat as it is now, and lets the commit finish. */
async function show(log: ReturnType<typeof chat>) {
	presented.set(log.view());
	await tick();
	await tick();
}
function open(log: ReturnType<typeof chat>, first: Partial<ActiveSessionState> = {}) {
	presented = writable({ ...log.view(), ...first });
	root = render(MessageArea, { context: new Map([[TRANSCRIPT_PRESENTATION, { subscribe: presented.subscribe }]]) }).container;
}
const pass = async (ms: number) => { await vi.advanceTimersByTimeAsync(ms); await tick(); };

const pills = () => [...root.querySelectorAll<HTMLElement>('[data-testid="turn-activity"]')];
const word = () => /Thinking|Working|Compact\w+/.exec(pills()[0]?.textContent ?? '')?.[0];
const pillButton = () => root.querySelector<HTMLButtonElement>('.open-thought');
const shown = (el: Element) => !el.closest('[hidden]');
/** The text of every thought that is open on screen. */
const openTexts = () => [...root.querySelectorAll('.thinking-content')].filter(shown).map((el) => el.textContent!.trim());
/** The rows of thoughts on screen: none while the pill speaks for one. */
const headers = () => [...root.querySelectorAll<HTMLElement>('.thinking-header')].filter(shown);
const following = () => root.querySelector<HTMLElement>('.msg-scroll')!.style.getPropertyValue('overflow-anchor') === 'none';

beforeEach(() => {
	vi.useFakeTimers();
	class Observer { observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } }
	vi.stubGlobal('ResizeObserver', Observer);
	vi.stubGlobal('IntersectionObserver', Observer);
	vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response('{}'))));
	// Reduced motion hands each delta through whole.
	vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('reduce'), addEventListener() {}, removeEventListener() {} }));
	// jsdom has no layout: everything is in view.
	vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue({ top: 100, bottom: 200, left: 0, right: 300, width: 300, height: 100, x: 0, y: 100 } as DOMRect);
});
afterEach(() => {
	cleanup();
	thoughtChoices.clear();
	activeSession.setScrollTop(0);
	chatPreferences.updatePreference('thinkingStartExpanded', false);
	chatPreferences.updatePreference('groupToolCalls', true);
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
	vi.useRealTimers();
});

describe('the word on the pill', () => {
	it('ignores a first thought that is over at once, though it moves the pill into the work log', async () => {
		const log = chat('a').start();
		open(log);
		await pass(1000);
		expect(root.querySelector('.worklog')).toBeNull();
		expect(word()).toBe('Working');

		await show(log.think('Hm.'));
		expect(root.querySelector('.worklog .turn-activity')).not.toBeNull();
		expect(word()).toBe('Working');
		await pass(200);
		expect(word()).toBe('Working');
		await show(log.call('ls'));
		await pass(SETTLED);
		expect(word()).toBe('Working');
	});

	it('goes on through a message from another agent, with no row of its own for the thought', async () => {
		const log = chat('a').start().think('First half');
		open(log);
		await pass(SETTLED);
		await show(log.peer('One more thing').think(' and second half'));
		await pass(SETTLED);
		expect(word()).toBe('Thinking');
		expect(headers()).toEqual([]);
		await fireEvent.click(pillButton()!);
		expect(openTexts()).toEqual(['First half and second half']);
	});

	it('starts every turn from Working, and is right at once for a chat opened mid-thought', async () => {
		const other = chat('b').start().think('Elsewhere');
		const log = chat('a').start();
		open(log);
		await pass(SETTLED);
		await show(other);
		expect(word()).toBe('Thinking');
		await show(log);
		expect(word()).toBe('Working');
	});

	it('is right at once for a chat whose transcript arrives in the middle of a thought', async () => {
		const log = chat('a').start().think('Under way');
		open(log, { messages: [], isStreaming: false, isRestoringSession: true, liveTurnId: null, liveThoughtId: null });
		await pass(300);
		expect(pills()).toHaveLength(0);
		await show(log);
		expect(word()).toBe('Thinking');
		expect(pillButton()).not.toBeNull();
	});

	it('says Thinking again, and opens the thought, once a failed compaction has been shown', async () => {
		const log = chat('a').start().think('Before it');
		open(log);
		await pass(SETTLED);
		await show(log.add('system.compaction_status', { state: 'failed', trigger: 'auto', error: 'Too long' }));
		expect(word()).toBe('Compaction');
		await pass(9500);
		expect(pills()).toHaveLength(1);
		expect(word()).toBe('Thinking');
		expect(headers()).toEqual([]);
		expect(pillButton()).not.toBeNull();
	});

	it('leaves no timer behind', async () => {
		const log = chat('a').start().think('Now');
		open(log);
		await show(log.end());
		await pass(5000);
		cleanup();
		await pass(5000);
		expect(vi.getTimerCount()).toBe(0);
	});
});

describe('open thoughts', () => {
	it('keeps every thought the reader left open, through the turn and after it', async () => {
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		await show(log.call('ls').answered('ls').think('Thought two'));
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		expect(openTexts()).toEqual(['Thought one', 'Thought two']);
		await show(log.call('pwd').answered('pwd'));
		expect(openTexts()).toEqual(['Thought one', 'Thought two']);
		await show(log.end());
		await pass(3000);
		expect(openTexts()).toEqual(['Thought one', 'Thought two']);
	});

	it('folds a finished thought back into its run as the reader closes it, and focus with it', async () => {
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		await show(log.call('ls'));
		expect(headers()).toHaveLength(1);
		headers()[0].focus();
		await fireEvent.click(headers()[0]);
		await pass(0);
		expect(headers()).toEqual([]);
		const fold = root.querySelector<HTMLElement>('[data-run-fold]');
		expect(fold).not.toBeNull();
		expect(document.activeElement).toBe(fold);
	});

	it('offers no fold over a finished turn whose only work is a thought left open', async () => {
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		await show(log.end());
		await pass(3000);
		expect(openTexts()).toEqual(['Thought one']);
		expect(root.querySelector('.wlrow.fold')).toBeNull();
		await fireEvent.click(headers()[0]);
		await pass(0);
		expect(openTexts()).toEqual([]);
		expect(document.activeElement).toBe(root.querySelector('.wlrow.fold'));
	});

	it('expanding by default stops for the turn once the reader closes a thought, also if they reopen it', async () => {
		chatPreferences.updatePreference('thinkingStartExpanded', true);
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		expect(openTexts()).toEqual(['Thought one']);
		await fireEvent.click(pillButton()!);
		await fireEvent.click(pillButton()!);
		await show(log.call('ls').answered('ls').think('Thought two'));
		await pass(SETTLED);
		expect(openTexts()).toEqual(['Thought one']);

		await show(log.end());
		await pass(3000);
		await show(log.start('t2').think('Thought three'));
		await pass(SETTLED);
		expect(openTexts()).toContain('Thought three');
	});

	it('expanding by default stops for the turn, also when this page never saw the closed thought live', async () => {
		chatPreferences.updatePreference('thinkingStartExpanded', true);
		chatPreferences.updatePreference('groupToolCalls', false);
		const log = chat('a').start().think('Thought one').call('ls');
		open(log);
		await pass(SETTLED);
		expect(openTexts()).toEqual(['Thought one']);
		await fireEvent.click(headers()[0]);
		await show(log.answered('ls').think('Thought two'));
		await pass(SETTLED);
		expect(word()).toBe('Thinking');
		expect(openTexts()).toEqual([]);
	});

	it('outlive the transcript: New chat takes it off the page', async () => {
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		cleanup();
		open(log);
		await pass(SETTLED);
		expect(openTexts()).toEqual(['Thought one']);

		chatPreferences.updatePreference('thinkingStartExpanded', true);
		await fireEvent.click(pillButton()!);
		cleanup();
		open(log.call('ls').answered('ls').think('Thought two'));
		await pass(SETTLED);
		expect(openTexts()).toEqual([]);

		cleanup();
		thoughtChoices.forget('a');
		open(log);
		await pass(SETTLED);
		expect(openTexts()).toEqual(['Thought two']);
	});

	it('expanding by default goes on when the reader closes a thought of an earlier turn', async () => {
		chatPreferences.updatePreference('thinkingStartExpanded', true);
		chatPreferences.updatePreference('groupToolCalls', false);
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		await show(log.end());
		await show(log.start('t2'));
		await fireEvent.click(headers()[0]);
		await show(log.think('Thought two'));
		await pass(SETTLED);
		expect(openTexts()).toEqual(['Thought two']);
	});

	it('expanding by default does not reopen a thought closed while it was live, with calls not grouped', async () => {
		chatPreferences.updatePreference('thinkingStartExpanded', true);
		chatPreferences.updatePreference('groupToolCalls', false);
		const log = chat('a').start().think('Thought one');
		open(log);
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		await show(log.call('ls'));
		await pass(SETTLED);
		expect(headers()).toHaveLength(1);
		expect(openTexts()).toEqual([]);
	});

	it('renders no text for a thought nobody has open', async () => {
		chatPreferences.updatePreference('groupToolCalls', false);
		const log = chat('a').start().think('Quiet');
		open(log);
		await pass(SETTLED);
		expect(word()).toBe('Thinking');
		expect(root.querySelector('.thinking-content')).toBeNull();
	});
});

describe('following the end of the chat', () => {
	/** The open thought's box, scrolled down as it is while it follows its newest line. */
	async function longThought(log: ReturnType<typeof chat>) {
		open(log);
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		const box = root.querySelector<HTMLElement>('.thinking-content')!;
		box.scrollTop = 300;
		return box;
	}
	const finger = (y: number) => ({ touches: [{ clientY: y }], bubbles: true });

	it('goes on while the reader scrolls inside the thought, and stops once that moves the chat', async () => {
		const box = await longThought(chat('scrolled-up').start().think('A long thought'));
		const log = root.querySelector<HTMLElement>('.msg-scroll')!;
		Object.defineProperties(log, { scrollHeight: { value: 2000 }, clientHeight: { value: 600 } });
		log.scrollTop = 1400;
		await fireEvent.scroll(log);
		await pass(100);
		await fireEvent.touchStart(box, finger(300));
		await fireEvent.touchMove(box, finger(400));
		await fireEvent.wheel(box, { deltaY: -120 });
		await pass(100);
		expect(following()).toBe(true);

		// The box is at its top, and the browser scrolls the chat instead.
		await fireEvent.wheel(box, { deltaY: -120 });
		log.scrollTop = 1280;
		await fireEvent.scroll(log);
		await pass(100);
		expect(following()).toBe(false);
	});

	it('ends when an open thought does, also after a look at another chat', async () => {
		const other = chat('b').start();
		const log = chat('a').start().think('A long thought');
		await longThought(log);
		await show(other);
		await pass(1000);
		await show(log);
		await pass(1000);
		expect(word()).toBe('Thinking');
		expect(openTexts()).toEqual(['A long thought']);
		expect(following()).toBe(true);
		await show(log.call('ls'));
		expect(openTexts()).toEqual(['A long thought']);
		expect(following()).toBe(false);
	});

	/** 2600 of transcript in a view of 600, at its end: the thought's text ran at `text`, and the pill is at
	 *  `pill` while that is open, 200 higher once it closes.
	 *  Reading positions outlive a test, so each has its own chat. */
	async function postBehind(id: string, text = 1100, pill = 2500) {
		open(chat(id).start().think('A long thought').peer('A long post'));
		await pass(SETTLED);
		const log = root.querySelector<HTMLElement>('.msg-scroll')!;
		Object.defineProperties(log, { scrollHeight: { value: 2600 }, clientHeight: { value: 600 } });
		log.scrollTop = 2000;
		vi.mocked(Element.prototype.getBoundingClientRect).mockImplementation(function (this: Element) {
			const [at, height] = this === log ? [log.scrollTop, 600] : this.matches('.thinking-content') ? [text, 200] : this.matches('.open-thought') ? [openTexts().length ? pill : pill - 200, 30] : [0, 2600];
			const top = at - log.scrollTop;
			return { top, bottom: top + height, left: 0, right: 300, width: 300, height, x: 0, y: top } as DOMRect;
		});
		await fireEvent.click(pillButton()!);
		await pass(50);
		return log;
	}

	it.each([['off the screen', 1100, 2500], ['partly in view', 1700, 2269]])('gives way to a thought that later rows have pushed off the screen, and comes back with the pill that is %s', async (_, text, pill) => {
		const log = await postBehind(`pill-${pill}`, text, pill);
		expect(log.scrollTop).toBe(text - 16);
		expect(following()).toBe(false);

		// The keyboard is still on the pill.
		await fireEvent.click(pillButton()!);
		await pass(50);
		expect(openTexts()).toEqual([]);
		expect(following()).toBe(true);
		expect(log.scrollTop).toBeGreaterThanOrEqual(1930);
	});

	it('comes back from another chat to the thought the pill went to', async () => {
		const log = await postBehind('left');
		await show(chat('b').start('b1'));
		await pass(50);
		await show(chat('left').start().think('A long thought').peer('A long post'));
		await pass(50);
		expect(openTexts()).toEqual(['A long thought']);
		expect(log.scrollTop).toBe(1100 - 16);
	});

	it('shows the thought also in a long run the reader has paged', async () => {
		// A run opens only in the chat that is live, not one just left.
		const log = chat(get(activeSession).sessionId!).start();
		for (let i = 0; i < 70; i++) log.call(`call-${i}`).answered(`call-${i}`);
		open(log);
		await pass(SETTLED);
		const page = async (which: string) => {
			const button = [...root.querySelectorAll('button')].find((el) => el.textContent === `Show ${which} log entries`);
			if (button) { await fireEvent.click(button); await pass(50); }
			return !!button;
		};
		await fireEvent.click(root.querySelector('[data-run-fold]')!);
		await pass(50);
		expect(await page('earlier')).toBe(true);
		while (await page('newer'));
		await show(log.think('A long thought'));
		await pass(SETTLED);
		await fireEvent.click(pillButton()!);
		await pass(50);
		expect(openTexts()).toEqual(['A long thought']);
		await fireEvent.click(pillButton()!);
		await pass(50);
		expect(openTexts()).toEqual([]);
	});

	it.each([
		['below the view, which stays', 400, 400],
		['just below the view, which stays', 500, 500],
		['in the view, by the rows after it', 1000, 800],
		['above the view, by the rows in it', 1400, 1200]
	])('holds the place of a reader who scrolled by hand as the pill closes a thought %s', async (_, at, held) => {
		// Only the chat that is live notes what the reader closes.
		const log = await postBehind(get(activeSession).sessionId!);
		log.scrollTop = at;
		await fireEvent.scroll(log);
		await pass(50);
		await fireEvent.click(pillButton()!);
		await pass(50);
		expect(openTexts()).toEqual([]);
		expect(following()).toBe(false);
		expect(log.scrollTop).toBe(held);
	});

	it('goes on through a compaction in the middle of an open thought', async () => {
		const log = chat('a').start().think('A long thought');
		await longThought(log);
		await show(log.add('system.compaction_status', { state: 'started', trigger: 'auto' }));
		expect(following()).toBe(true);
		await show(log.add('system.compaction_status', { state: 'ended' }));
		expect(following()).toBe(true);
		expect(openTexts()).toEqual(['A long thought']);
	});

	it.each([['live', true], ['ended', false]])('goes on when a dropped connection takes back an open thought that is %s', async (_, live) => {
		const log = chat('a').start().think('A long thought');
		await longThought(log);
		if (!live) {
			await show(log.add('assistant.text_delta', { text: 'The ans' }));
			expect(following()).toBe(false);
		}
		await show(log.add('system.note', { subtype: 'provider_retry', data: { cause: 'connection_dropped', attempt: 1, max_attempts: 3 } }));
		expect(openTexts()).toEqual([]);
		expect(following()).toBe(true);
	});
});
