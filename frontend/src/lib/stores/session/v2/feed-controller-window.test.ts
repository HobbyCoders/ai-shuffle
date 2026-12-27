/**
 * Newest turns first, and the full history in its place when it is needed.
 *
 * Runs the real SSE client against a fake server that holds one event log and
 * answers like `/events`, joined replay frames included (replay-server.ts), so
 * a drop, a resume and the background load take the paths they take in the
 * browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('$lib/services/error-reporter', () => ({ reportClientError: vi.fn() }));

import { feedController, OLDER_AUTO_RETRY_MS } from './feed-controller';
import { OLDER_RETRY_MS, OLDER_SILENCE_MS } from './older-page';
import { reduceAll, withLogEpoch, type WireEvent } from './reducer';
import type { ActiveSessionState } from '../../active-session';
import { replayFrames, windowStarts, type StoredEvent as Ev } from './__fixtures__/replay-server';
import recorded from './__fixtures__/replay-frames.json';

const SESSION = 'long-chat';

let log: Ev[] = [];
let epoch = 'epoch-1';
/** Where a `tail=1` load starts; null: the server sends everything. */
let tailFrom: number | null = null;
/** The off switch: `tail=1` means nothing, and a compacted chat leaves its
 *  early part out of a load that does not ask for all of it. */
let switchedOff = false;
/** First seq such a load of a compacted chat sends. */
let keptFrom: number | null = null;
/** Where the page in front of `before` starts; null: it holds all there is. */
let pageStart: (before: number) => number | null = () => null;
/** Answer nothing to a page of older turns (a worker that hangs). */
let hangs = false;
/** How many page requests to refuse, and with what. */
let refuse: { times: number; status: number } = { times: 0, status: 500 };
/** The page requests made, and what holds their answers back. */
let pages: URL[] = [];
let heldAnswer: Promise<void> | null = null;
/** What the server says it has stored, and how often it was asked. */
let storedTotal = 5000;
let totalReads = 0;
/** What the window's own frame says about the part it leaves out. */
let launches: Ev[] = [];

interface Connection {
	url: URL;
	from: number;
	send: (chunk: string) => void;
	drop: () => void;
	closed: boolean;
	/** Last stored row it was sent. */
	at: number;
}
let connections: Connection[] = [];
/** Per connection (in order): stop after this many events, before caught_up. */
let cutAfter: Array<number | undefined> = [];

const frame = (e: Ev) => `id: ${e.seq}\nevent: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`;
const control = (type: string, data: unknown) => `event: ${type}\ndata: ${JSON.stringify(data)}\n\n`;
const lastSeq = () => log[log.length - 1]?.seq ?? 0;

async function olderPage(url: URL, signal: AbortSignal): Promise<Response> {
	pages.push(url);
	if (refuse.times > 0) { refuse.times--; return new Response('no', { status: refuse.status }); }
	if (hangs) return new Response(new ReadableStream({}), { status: 200 });
	const before = Number(url.searchParams.get('before'));
	const start = pageStart(before), of = epoch;
	const events = replayFrames(log.filter(e => e.seq < before), (start ?? 1) - 1);
	await heldAnswer;
	if (signal.aborted) throw new Error('aborted');
	return new Response(JSON.stringify({ start, epoch: of, launches: [], events }), { status: 200 });
}

function fakeFetch(input: string, init: RequestInit): Promise<Response> {
	const url = new URL(input, 'http://x');
	if (url.pathname.endsWith('/earlier')) return olderPage(url, init.signal!);
	let from = Number(url.searchParams.get('from_seq'));
	let out!: ReadableStreamDefaultController<Uint8Array>;
	const encoder = new TextEncoder();
	const body = new ReadableStream<Uint8Array>({ start: (c) => { out = c; } });
	const connection: Connection = {
		url, from, closed: false, at: lastSeq(),
		send: (chunk) => { if (!connection.closed) out.enqueue(encoder.encode(chunk)); },
		drop: () => { if (!connection.closed) { connection.closed = true; out.close(); } },
	};
	init.signal?.addEventListener('abort', () => { connection.closed = true; });
	const cut = cutAfter[connections.length];
	connections.push(connection);
	const sent = url.searchParams.get('epoch');
	if (from > 0 && sent && sent !== epoch) { connection.send(control('reset', { reason: 'epoch', epoch })); from = 0; }
	const whole = from > 0 || url.searchParams.get('full') === '1';
	if (!whole && url.searchParams.get('tail') === '1' && !switchedOff) {
		if (tailFrom !== null) {
			connection.send(control('window_start', { seq: tailFrom, launches }));
			from = tailFrom - 1;
		}
	} else if (!whole && keptFrom !== null) {
		connection.send(control('system.compaction_boundary', { id: `elided-${SESSION}-${keptFrom}`, session_id: SESSION,
			type: 'system.compaction_boundary', subtype: 'compact_boundary', data: { trigger: 'compacted' }, seq: keptFrom - 1, created_at: null }));
		from = keptFrom - 1;
	}
	const rows = replayFrames(log, from);
	for (const e of rows.slice(0, cut)) connection.send(frame(e));
	if (cut === undefined) connection.send(control('caught_up', { seq: Math.max(from, lastSeq()), epoch }));
	else connection.drop();
	return Promise.resolve(new Response(body, { status: 200, headers: { 'x-log-epoch': epoch } }));
}

function append(...events: Array<Record<string, unknown>>): Ev[] {
	return events.map((e) => {
		const seq = lastSeq() + 1;
		const row = { id: `e${seq}`, session_id: SESSION, seq, created_at: new Date(1.7e12 + seq * 1000).toISOString(), ...e } as unknown as Ev;
		log.push(row);
		return row;
	});
}
function turn(id: string, prompt = 'continue', extra: Record<string, unknown> = {}): Ev[] {
	return append(
		{ type: 'turn.started', turn_id: id },
		{ type: 'message.user', turn_id: id, content: prompt, ...extra },
		{ type: 'assistant.text_delta', turn_id: id, text: `reply ${id}` },
		{ type: 'turn.completed', turn_id: id, usage: { tokens_out: 10 } },
	);
}
/** Append on the server and deliver to the session's live connection. */
function live(...rows: Ev[]): void { for (const e of rows) connections[0].send(frame(e)); }

let state: ActiveSessionState;
const texts = () => state.messages.map(m => m.content);
const full = () => reduceAll(log as unknown as WireEvent[]).messages.map(m => m.content);
async function settle(ms = 0): Promise<void> { await vi.advanceTimersByTimeAsync(ms); }

async function openLongChat(): Promise<void> {
	for (let i = 0; i < 6; i++) turn(`t${i}`);
	tailFrom = log.find(e => e.turn_id === 't4')!.seq;
	feedController.start(SESSION);
	await settle(300);
}

beforeEach(() => {
	vi.useFakeTimers();
	log = []; epoch = 'epoch-1'; tailFrom = keptFrom = null; launches = []; switchedOff = hangs = false; pageStart = () => null; refuse = { times: 0, status: 500 }; pages = []; heldAnswer = null; storedTotal = 5000; totalReads = 0; connections = []; cutAfter = [];
	vi.stubGlobal('fetch', vi.fn(fakeFetch));
	state = {
		sessionId: SESSION, messages: [], isStreaming: false, activeTasks: [], queuedMessages: [],
		pendingPeerMessages: [], pendingPermissions: [], deferredPermissions: [], pendingQuestions: [],
		totalTokensOut: 5000, isLoadingSession: true,
	} as unknown as ActiveSessionState;
	feedController.attach({
		update: (fn) => { state = fn(state); },
		getState: () => state,
		requestPendingQuestions: () => {}, requestPendingPermissions: () => {},
		resolveInteractionByRequestId: () => {},
		refreshOutputTotal: () => { totalReads++; state = { ...state, totalTokensOut: storedTotal }; },
	});
});
afterEach(() => {
	feedController.stop();
	feedController.invalidate();
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

it('replays in the tests exactly as the server does', () => {
	const rows = recorded.rows as unknown as Ev[];
	for (const [from, frames] of Object.entries(recorded.replays)) {
		expect(replayFrames(rows, Number(from))).toEqual(frames.map(f => (typeof f === 'number' ? rows[f - 1] : f)));
	}
});

describe('opening a long chat', () => {
	it('shows the newest turns and says that older ones exist', async () => {
		await openLongChat();
		expect(connections[0].url.searchParams.get('tail')).toBe('1');
		expect(texts()).toEqual(['continue', 'reply t4', 'continue', 'reply t5']);
		expect(state.olderHistory).toBe('available');
		expect(state.isLoadingSession).toBe(false);
		expect(feedController.isWindowed?.(SESSION)).toBe(true);
	});

	it('is opening only until its history has arrived, and only for that chat', async () => {
		for (let i = 0; i < 6; i++) turn(`t${i}`);
		tailFrom = log.find(e => e.turn_id === 't4')!.seq;
		feedController.start(SESSION);
		expect(feedController.isOpening?.(SESSION)).toBe(true);
		expect(feedController.isOpening?.('another-chat')).toBe(false);
		await settle(300);
		expect(feedController.isOpening?.(SESSION)).toBe(false);
	});

	it('takes the output total from the server, never from the turns it holds', async () => {
		await openLongChat();
		expect(state.totalTokensOut).toBe(5000);
		expect(totalReads).toBe(1);
		storedTotal = 5010;
		live(...turn('t6'));
		await settle(300);
		expect(state.totalTokensOut).toBe(5010);
		expect(totalReads).toBe(2);
	});

	it('is not raised by old answers a joining worker still copies in', async () => {
		// The chat list, and the total with it, arrived before the transcript.
		await openLongChat();
		live(...turn('copied-1'), ...turn('copied-2'));
		await settle(300);
		expect(state.totalTokensOut).toBe(5000);
	});

	it('is an ordinary load when the server sends everything', async () => {
		turn('only');
		feedController.start(SESSION);
		await settle(300);
		expect(state.olderHistory).toBeNull();
		await expect(feedController.loadFullHistory(SESSION)).resolves.toBe(true);
		expect(connections).toHaveLength(1);
		expect(state.totalTokensOut).toBe(10);
	});

	it.each(['epoch-1', 'epoch-2'])('asks for the output total again after a drop (log %s)', async (next) => {
		await openLongChat();
		connections[0].drop();
		epoch = next; // a repaired mirror starts over on another window
		turn('t6'); // its end and the sentinel arrive together
		storedTotal = 5010;
		await settle(2_000);
		expect(state.totalTokensOut).toBe(5010);
	});

	it('names the chats and agents started before the window, and keeps them in its cache', async () => {
		launches = [
			{ id: 'l1', session_id: SESSION, seq: 2, turn_id: 't0', type: 'tool.use', tool_use_id: 'u1', name: 'mcp__builtins__StartSession', input: { title: 'Child' } },
			{ id: 'l1-result', session_id: SESSION, seq: 2, turn_id: 't0', type: 'tool.result', tool_use_id: 'u1', is_error: false, content_preview: '{"session_id": "child-1"}' },
			{ id: 'l2', session_id: SESSION, seq: 3, turn_id: 't0', type: 'subagent.started', task_id: 'w1', worker_session_id: 'w1', description: 'Look' },
		];
		await openLongChat();
		const named = [
			{ type: 'tool_use', toolName: 'mcp__builtins__StartSession', toolInput: { title: 'Child' }, toolResult: '{"session_id": "child-1"}' },
			{ type: 'subagent', agentSessionId: 'w1', agentDescription: 'Look' },
		];
		expect(state.earlierLaunches).toMatchObject(named);
		expect(state.messages).toHaveLength(4);
		feedController.stop();
		expect(feedController.cachedPatch(SESSION)?.earlierLaunches).toMatchObject(named);
		feedController.start(SESSION);
		await settle(300);
		await ends(feedController.loadFullHistory(SESSION));
		expect(state.earlierLaunches).toEqual([]);
	});

	it('resumes a window from its cache as a window', async () => {
		await openLongChat();
		feedController.stop();
		expect(feedController.cachedPatch(SESSION)).toMatchObject({ olderHistory: 'available' });
		feedController.start(SESSION);
		await settle(300);
		expect(connections[1].from).toBe(lastSeq());
		expect(state.olderHistory).toBe('available');
		await ends(feedController.loadFullHistory(SESSION));
		expect(texts()).toEqual(full());
	});

	it('resumes a first load that dropped half way without losing its start', async () => {
		cutAfter = [3];
		await openLongChat();
		await settle(2_000);
		expect(connections[1].from).toBe(tailFrom! + 2);
		expect(texts()).toEqual(['continue', 'reply t4', 'continue', 'reply t5']);
		expect(state.olderHistory).toBe('available');
	});
});

const startOf = (id: string) => log.find(e => e.turn_id === id)!.seq;
/** Hold every page's answer until the returned function is called. */
function holdPages(): () => void {
	let release!: () => void;
	heldAnswer = new Promise((resolve) => (release = resolve));
	return () => { heldAnswer = null; release(); };
}
/** Start a load, let its timers run, and say how it ended. */
async function ends(load: Promise<boolean>, ms = 300): Promise<boolean> {
	const [ended] = await Promise.all([load, settle(ms)]);
	return ended;
}

describe('a page of older turns', () => {
	it('takes its place in front in one step, and only it is read', async () => {
		await openLongChat();
		pageStart = () => startOf('t2');
		const lengths = new Set<number>();
		feedController.attach({
			update: (fn) => { state = fn(state); lengths.add(state.messages.length); }, getState: () => state,
			requestPendingQuestions: () => {}, requestPendingPermissions: () => {}, resolveInteractionByRequestId: () => {},
		});
		const shown = state.messages.map(m => m.id);
		const loading = feedController.loadOlderPage(SESSION);
		expect(state.olderHistory).toBe('loading');
		expect(feedController.loadOlderPage(SESSION)).toBe(loading);
		expect(await ends(loading)).toBe(true);
		expect(texts()).toEqual(full().slice(4));
		expect([...lengths]).toEqual([4, 8]);
		// The rows on screen are the same rows.
		expect(state.messages.slice(-4).map(m => m.id)).toEqual(shown);
		expect(state).toMatchObject({ olderHistory: 'available', historyStart: startOf('t2'), historyPartial: true });
		expect(pages.map(url => url.searchParams.get('before'))).toEqual([String(startOf('t4'))]);
		// The chat's own feed was left alone, and the next page goes on from there.
		expect(connections).toHaveLength(1);
		pageStart = () => null;
		expect(await ends(feedController.loadOlderPage(SESSION))).toBe(true);
		expect(pages[1].searchParams.get('before')).toBe(String(startOf('t2')));
		expect(texts()).toEqual(full());
		expect(state).toMatchObject({ olderHistory: null, historyStart: null, historyPartial: false });
		expect(state.totalTokensOut).toBe(60);
	});

	it('neither misses nor doubles what arrives while it loads', async () => {
		await openLongChat();
		const answer = holdPages();
		const loading = feedController.loadOlderPage(SESSION);
		// A turn starts streaming on the live feed meanwhile.
		live(...append({ type: 'turn.started', turn_id: 't6' }, { type: 'message.user', turn_id: 't6', content: 'new' },
			{ type: 'assistant.text_delta', turn_id: 't6', text: 'one ' }));
		await settle(300);
		expect(state.messages.at(-1)?.content).toBe('one ');
		live(...append({ type: 'assistant.text_delta', turn_id: 't6', text: 'two ' }));
		answer();
		expect(await ends(loading)).toBe(true);
		live(...append({ type: 'assistant.text_delta', turn_id: 't6', text: 'three' }));
		await settle(300);
		expect(texts()).toEqual(full());
		expect(state.isStreaming).toBe(true);
	});

	it('tries again by itself before the reader hears of a failure', async () => {
		await openLongChat();
		refuse = { times: OLDER_RETRY_MS.length, status: 502 };
		const loading = feedController.loadOlderPage(SESSION);
		await settle(500);
		expect(state.olderHistory).toBe('loading');
		expect(await ends(loading, 10_000)).toBe(true);
		expect(pages).toHaveLength(OLDER_RETRY_MS.length + 1);
		expect(texts()).toEqual(full());
	});

	it('says so when it cannot be read, and scrolling asks again only later', async () => {
		await openLongChat();
		refuse = { times: 1, status: 404 };
		expect(await ends(feedController.loadOlderPage(SESSION))).toBe(false);
		expect(pages).toHaveLength(1); // no retry changes a 404
		expect(state).toMatchObject({ olderHistory: 'failed', historyPartial: true });
		expect(texts()).toEqual(['continue', 'reply t4', 'continue', 'reply t5']);
		expect(await ends(feedController.loadOlderPage(SESSION, { automatic: true }))).toBe(false);
		expect(pages).toHaveLength(1);
		await settle(OLDER_AUTO_RETRY_MS);
		expect(await ends(feedController.loadOlderPage(SESSION, { automatic: true }))).toBe(true);
		expect(texts()).toEqual(full());
	});

	it('leaves thinking that streamed in as it was shown', async () => {
		await openLongChat();
		const say = (type: string, more: object) => live(...append({ type, turn_id: 't6', ...more }));
		say('turn.started', {});
		say('message.user', { content: 'think' });
		for (const [text, subtype] of [['**One**', 'reasoning_summary'], ['**Two**', 'reasoning_summary'], ['raw ', 'reasoning'], ['words', 'reasoning']]) {
			say('assistant.thinking_delta', { text, subtype });
		}
		await settle(300);
		const thinking = () => state.messages.filter(m => m.type === 'thinking').map(m => [m.thinkingSubtype, m.content]);
		const shown = thinking();
		expect(shown).toEqual([['reasoning_summary', '**One**\n\n**Two**'], ['reasoning', 'raw words']]);
		expect(await ends(feedController.loadOlderPage(SESSION))).toBe(true);
		expect(thinking()).toEqual(shown);
	});

	it.each(['before its request', 'with its page read'])('does not wait for ever on a silent live feed, %s', async (when) => {
		await openLongChat();
		let loading: Promise<boolean>;
		const real = globalThis.fetch;
		const silence = () => vi.stubGlobal('fetch', vi.fn((input: string, init: RequestInit) => (input.includes('/earlier')
			? real(input, init) : Promise.resolve(new Response(new ReadableStream({}), { status: 200 })))));
		if (when === 'before its request') {
			feedController.stop();
			silence();
			feedController.start(SESSION); // from the cache
			loading = feedController.loadOlderPage(SESSION);
		} else {
			const answer = holdPages();
			loading = feedController.loadOlderPage(SESSION);
			await settle(300);
			connections[0].send(control('catching_up', {}));
			await settle(100);
			answer();
		}
		await settle(OLDER_SILENCE_MS - 3_000);
		expect(state.olderHistory).toBe('loading');
		expect(await ends(loading, 5_000)).toBe(false);
		expect(state.olderHistory).toBe('failed');
	});

	it('waits for a phone that sleeps in the middle of it', async () => {
		await openLongChat();
		refuse = { times: 1, status: 502 };
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
		const loading = feedController.loadOlderPage(SESSION);
		await settle(120_000);
		expect(state.olderHistory).toBe('loading');
		expect(pages).toHaveLength(1);
		hidden.mockReturnValue(false);
		document.dispatchEvent(new Event('visibilitychange'));
		expect(await ends(loading)).toBe(true);
		expect(texts()).toEqual(full());
		hidden.mockRestore();
	});

	it('comes back from the cache with what it held, and pages on from there', async () => {
		await openLongChat();
		pageStart = () => startOf('t2');
		await ends(feedController.loadOlderPage(SESSION));
		live(...turn('t6'));
		await settle(300);
		feedController.stop();
		turn('t7');
		feedController.start(SESSION);
		await settle(300);
		pageStart = () => null;
		expect(await ends(feedController.loadOlderPage(SESSION))).toBe(true);
		expect(texts()).toEqual(full());
	});
});

describe('the full history', () => {
	it('is read page by page until it is whole', async () => {
		await openLongChat();
		pageStart = (before) => (before > startOf('t1') ? log.findLast(e => e.type === 'turn.started' && e.seq < before)!.seq : null);
		expect(await ends(feedController.loadFullHistory(SESSION))).toBe(true);
		expect(pages).toHaveLength(4);
		expect(texts()).toEqual(full());
		expect(state).toMatchObject({ olderHistory: null, historyPartial: false });
	});

	it('keeps the pages it got when a later one fails', async () => {
		await openLongChat();
		pageStart = () => { refuse = { times: 9, status: 500 }; return startOf('t2'); };
		expect(await ends(feedController.loadFullHistory(SESSION), 20_000)).toBe(false);
		expect(texts()).toEqual(full().slice(4));
		expect(state).toMatchObject({ olderHistory: 'failed', historyPartial: true });
	});

	/** A live reader that stopped inside a word, and the replay frame that joins it. */
	const splitDelta: Record<string, Array<Record<string, unknown>>> = {
		'an answer': ['he', 'llo'].map(text => ({ type: 'assistant.text_delta', text })),
		'a thought': ['he', 'llo'].map(text => ({ type: 'assistant.thinking_delta', text })),
		'a subagent': ['he', 'llo'].map(text => ({ type: 'subagent.progress', task_id: 'a6', kind: 'chunk', payload: { text } })),
	};
	for (const [what, [first, second]] of Object.entries(splitDelta)) {
		it(`never repeats part of ${what} that both readers saw in different pieces`, async () => {
			await openLongChat();
			live(...append({ type: 'turn.started', turn_id: 't6' }, { type: 'message.user', turn_id: 't6', content: 'new' },
				{ type: 'subagent.started', turn_id: 't6', task_id: 'a6', description: 'job' }));
			await settle(300);
			// The live feed drops inside a word and comes back to one frame holding both pieces.
			live(...append({ turn_id: 't6', ...first }));
			const answer = holdPages();
			const loading = feedController.loadFullHistory(SESSION);
			await settle(300);
			connections[0].drop();
			append({ turn_id: 't6', ...second });
			answer();
			expect(await ends(loading, 2_000)).toBe(true);
			expect(JSON.stringify(state.messages)).not.toContain('hehello');
			expect(texts()).toEqual(full());
			expect(state.messages.find(m => m.type === 'subagent')?.agentChildren?.map(c => c.content))
				.toEqual(what === 'a subagent' ? ['hello'] : []);
		});
	}

	it('ends where the live feed is, not where it read to itself', async () => {
		await openLongChat();
		const before = full();
		const rows = turn('t6'); // stored, but not delivered live yet
		expect(await ends(feedController.loadFullHistory(SESSION))).toBe(true);
		expect(texts()).toEqual(before);
		live(...rows);
		await settle(300);
		expect(texts()).toEqual(full());
	});

	it('completes a chat that opened without its compacted part', async () => {
		switchedOff = true;
		for (let i = 0; i < 6; i++) turn(`t${i}`);
		keptFrom = log.find(e => e.turn_id === 't4')!.seq + 1;
		feedController.start(SESSION);
		await settle(300);
		expect(state).toMatchObject({ olderHistory: null, historyPartial: true });
		expect(state.messages.filter(m => m.role === 'user')).toHaveLength(2);
		expect(await ends(feedController.loadFullHistory(SESSION))).toBe(true);
		expect(texts()).toEqual(full());
		expect(state).toMatchObject({ olderHistory: null, historyPartial: false });
	});

	it('is read once the chat has opened, and only if something is missing', async () => {
		for (let i = 0; i < 6; i++) turn(`t${i}`);
		feedController.start(SESSION);
		const whole = feedController.loadFullHistory(SESSION);
		await settle(300);
		await expect(whole).resolves.toBe(true);
		expect(state.olderHistory).toBeNull();
		expect(connections).toHaveLength(1);
		feedController.stop();
		feedController.invalidate();
		tailFrom = log.find(e => e.turn_id === 't4')!.seq;
		state = { ...state, messages: [] };
		feedController.start(SESSION);
		const rest = feedController.loadFullHistory(SESSION);
		await settle(300);
		await expect(rest).resolves.toBe(true);
		expect(texts()).toEqual(full());
	});

	it('keeps the row of a prompt sent from this page, and one not confirmed yet', async () => {
		await openLongChat();
		const mine = { id: 'local-1', role: 'user', content: 'sent here', commandId: 'c1' };
		state = { ...state, messages: [...state.messages, mine as never] };
		live(...turn('t6', 'sent here', { command_id: 'c1' }));
		await settle(300);
		expect(state.messages.some(m => m.id === 'local-1')).toBe(true);
		state = { ...state, messages: [...state.messages, { ...mine, id: 'local-2', commandId: 'c2', content: 'waiting' } as never] };
		await ends(feedController.loadFullHistory(SESSION));
		expect(state.messages.map(m => m.id)).toContain('local-1');
		expect(texts()).toEqual([...full(), 'waiting']);
	});

	it('is given up when the chat is left', async () => {
		await openLongChat();
		holdPages();
		const loading = feedController.loadFullHistory(SESSION);
		await settle();
		feedController.stop();
		expect(await ends(loading)).toBe(false);
		await settle(5_000);
		expect(pages).toHaveLength(1);
	});

	it.each([true, false])('goes on when the same chat is opened again (from the cache: %s)', async (cached) => {
		// Start-up opens a linked chat a second time once its own data is in.
		await openLongChat();
		const answer = holdPages();
		const loading = feedController.loadOlderPage(SESSION);
		await settle();
		feedController.stop();
		if (!cached) feedController.invalidate(SESSION);
		state = { ...state, messages: [], olderHistory: null };
		feedController.start(SESSION);
		expect(state.olderHistory).toBe('loading');
		expect(feedController.loadOlderPage(SESSION)).toBe(loading);
		answer();
		expect(await ends(loading)).toBe(true);
		expect(texts()).toEqual(full());
		expect(state.olderHistory).toBeNull();
	});

	it('is given up when another chat is opened instead', async () => {
		await openLongChat();
		holdPages();
		const loading = feedController.loadFullHistory(SESSION);
		await settle();
		feedController.stop();
		feedController.start('another-chat');
		expect(await ends(loading)).toBe(false);
	});

	it('starts the chat over when the log was replaced meanwhile', async () => {
		await openLongChat();
		log = []; tailFrom = null; epoch = 'epoch-2';
		turn('fresh', 'after the clear');
		expect(await ends(feedController.loadFullHistory(SESSION))).toBe(true); // all of the new log
		expect(texts()).toEqual(['after the clear', 'reply fresh']);
		expect(state.olderHistory).toBeNull();
	});

	it('comes back whole after a reset, for a reader who already had it', async () => {
		await openLongChat();
		await ends(feedController.loadFullHistory(SESSION));
		epoch = 'epoch-2';
		connections[0].send(control('reset', { reason: 'epoch', epoch }));
		await settle(300);
		expect(connections.at(-1)!.url.searchParams.get('tail')).toBeNull();
		expect(texts()).toEqual(full());
	});

	it('gives up on a worker that stays silent, says so, and works when asked again', async () => {
		await openLongChat();
		hangs = true;
		const loading = feedController.loadFullHistory(SESSION);
		await settle(OLDER_SILENCE_MS + 500);
		expect(state.olderHistory).toBe('loading');
		expect(await ends(loading, 3 * OLDER_SILENCE_MS)).toBe(false);
		expect(state).toMatchObject({ olderHistory: 'failed', historyPartial: true });
		expect(texts()).toEqual(['continue', 'reply t4', 'continue', 'reply t5']);
		const rows = turn('t6'); // the chat itself goes on, on the connection it has by now
		for (const e of rows) connections.at(-1)!.send(frame(e));
		await settle(300);
		expect(texts().at(-1)).toBe('reply t6');
		hangs = false;
		expect(await ends(feedController.loadFullHistory(SESSION))).toBe(true);
		expect(state.olderHistory).toBeNull();
		expect(texts()).toEqual(full());
	});
});

describe('a rewind while only the newest turns are shown', () => {
	it('inside the window just removes rows', async () => {
		await openLongChat();
		live(...append({ type: 'transcript.rewound', from_seq: log.find(e => e.turn_id === 't5')!.seq + 1 }));
		await settle(300);
		expect(texts()).toEqual(['continue', 'reply t4']);
		expect(connections).toHaveLength(1);
	});

	it('to before the window opens the chat at its new end, never empty', async () => {
		await openLongChat();
		const start = tailFrom!;
		tailFrom = log.find(e => e.turn_id === 't0')!.seq;
		live(...append({ type: 'transcript.rewound', from_seq: log.find(e => e.turn_id === 't2')!.seq + 1 }));
		await settle(300);
		expect(start).toBeGreaterThan(tailFrom);
		expect(texts()).toEqual(['continue', 'reply t0', 'continue', 'reply t1']);
	});

	it('from another device while the chat was away does not bring it back empty', async () => {
		await openLongChat();
		feedController.stop();
		tailFrom = log.find(e => e.turn_id === 't0')!.seq;
		append({ type: 'transcript.rewound', from_seq: log.find(e => e.turn_id === 't2')!.seq + 1 });
		const shown = new Set<string>();
		feedController.attach({
			update: (fn) => { state = fn(state); if (!state.isLoadingSession) shown.add(texts().join('|')); }, getState: () => state,
			requestPendingQuestions: () => {}, requestPendingPermissions: () => {}, resolveInteractionByRequestId: () => {},
		});
		feedController.start(SESSION);
		await settle(300);
		expect(texts()).toEqual(['continue', 'reply t0', 'continue', 'reply t1']);
		// The hero for a cleared chat needs an empty transcript that is loaded.
		expect([...shown]).not.toContain('');
		feedController.stop();
		expect(feedController.cachedPatch(SESSION)?.messages).toHaveLength(4);
	});
});

/**
 * Anything, in any order: turns with tools, background agents that end later,
 * crash retries, rewinds and compactions on the server; drops, uneven delivery,
 * leaving and coming back, and history loads on the page. Whatever happened,
 * the screen must be the end of the full fold of the log.
 */
describe('any order of events, drops, visits and history loads', () => {
	function random(seed: number) {
		let a = seed * 0x9e3779b1;
		const next = () => {
			a = (a + 0x6d2b79f5) | 0;
			let t = Math.imul(a ^ (a >>> 15), 1 | a);
			t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
			return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
		};
		const below = (n: number) => Math.floor(next() * n);
		return { below, chance: (p: number) => next() < p, pick: <T>(list: readonly T[]): T => list[below(list.length)] };
	}

	/** Grows one log the way a worker does. */
	function worker({ below, chance, pick }: ReturnType<typeof random>) {
		let turns = 0;
		let live: string | null = null;
		let agents: string[] = [];
		const words = ['a', 'bc ', 'def', ' g'];
		const start = () => {
			live = `t${turns++}`;
			append({ type: 'turn.started', turn_id: live },
				{ type: 'message.user', turn_id: live, content: chance(0.6) ? 'continue' : `ask ${live}` });
		};
		const rewind = () => {
			const first = windowStarts(log);
			if (live || first.length < 3) return;
			const from = first[1 + below(first.length - 1)] + 1;
			agents = agents.filter(id => log.some(e => e.type === 'subagent.started' && e.task_id === id && e.seq < from));
			append({ type: 'transcript.rewound', from_seq: from });
			if (keptFrom !== null && keptFrom >= from) keptFrom = null;
		};
		const steps: Array<() => void> = [
			() => { for (let n = 1 + below(4); n--;) append({ type: 'assistant.text_delta', turn_id: live, text: pick(words) }); },
			() => { for (let n = 1 + below(3); n--;) append({ type: 'assistant.thinking_delta', turn_id: live, text: pick(words) }); },
			() => {
				const id = `u${lastSeq()}`;
				append({ type: 'tool.input_delta', turn_id: live, tool_use_id: id, partial_json: '{"a"' },
					{ type: 'tool.input_delta', turn_id: live, tool_use_id: id, partial_json: ':1}' },
					{ type: 'tool.use', turn_id: live, tool_use_id: id, name: 'Bash', input: { a: 1 } });
				if (chance(0.8)) append({ type: 'tool.result', turn_id: live, tool_use_id: id, content_preview: 'out' });
			},
			() => {
				const id = `a${lastSeq()}`;
				agents.push(id);
				append({ type: 'subagent.started', turn_id: live, task_id: id, description: 'job' },
					{ type: 'task.updated', turn_id: live, task_id: id, state: 'running', description: 'job' });
			},
			() => {
				const id = agents.length ? pick(agents) : null;
				for (let n = id ? 1 + below(3) : 0; n--;) {
					append({ type: 'subagent.progress', turn_id: live, task_id: id, kind: 'chunk', payload: { text: pick(words) } });
				}
			},
			() => {
				const id = agents.shift();
				if (id) append({ type: 'subagent.completed', turn_id: live, task_id: id, status: 'completed', result: 'done' },
					{ type: 'task.updated', turn_id: live, task_id: id, state: 'completed' });
			},
			() => {
				append({ type: 'turn.started', turn_id: live });
				if (chance(0.5)) append({ type: 'message.user', turn_id: live, content: log.find(e => e.turn_id === live && e.type === 'message.user')!.content });
			},
			() => { append({ type: 'turn.completed', turn_id: live, usage: { tokens_out: 1 + below(9) } }); live = null; },
			() => { append({ type: 'turn.completed', turn_id: live, usage: { tokens_out: 1 + below(9) } }); live = null; },
		];
		return {
			rewind,
			step() {
				if (live) return pick(steps)();
				const first = windowStarts(log);
				if (chance(0.25)) {
					rewind();
				} else if (first.length > 2 && chance(0.15)) {
					// Any turn, also one that crashed and ran again: a window is
					// never moved by it. The old load (switch off) begins at the
					// prompt, so there a crashed turn would show its repeat too.
					const ran = (seq: number) => log.filter(e => e.type === 'turn.started' && e.turn_id === log[seq - 1].turn_id).length;
					const cuts = switchedOff ? first.filter(seq => ran(seq) === 1) : first;
					if (cuts.length) keptFrom = pick(cuts) + 1;
				} else {
					start();
				}
			},
			/** As the server: any turn may be the start, but none after a turn that still owns running work. */
			pickWindow() {
				const open = Math.min(...agents.map(id => log.find(e => e.type === 'subagent.started' && e.task_id === id)!.seq));
				const allowed = windowStarts(log).filter(seq => seq <= open);
				tailFrom = allowed.length && chance(0.8) ? pick(allowed) : null;
				pageStart = (before) => {
					const earlier = windowStarts(log).filter(seq => seq < before && seq > 1);
					return earlier.length && chance(0.7) ? pick(earlier) : null;
				};
			},
		};
	}

	async function run(seed: number): Promise<{ loads: number; windowed: boolean }> {
		const dice = random(seed);
		const { below, chance } = dice;
		const server = worker(dice);
		let loads = 0;
		for (let i = 0; i < 40; i++) server.step();
		server.pickWindow();
		feedController.start(SESSION);
		const deliver = (c: Connection, most: number) => {
			for (const e of log.filter(row => row.seq > c.at).slice(0, most)) { c.send(frame(e)); c.at = e.seq; }
		};
		for (let i = 0; i < 40; i++) {
			const open = connections.filter(c => !c.closed);
			const what = below(10);
			if (what < 4) for (let n = 1 + below(5); n--;) server.step();
			else if (what < 6) for (const c of open) deliver(c, 1 + below(6));
			else if (what === 6 && open.length) dice.pick(open).drop();
			else if (what === 7 && (seed % 2 || chance(0.15))) {
				loads++;
				if (chance(0.2)) refuse = { times: 1 + below(3), status: 500 };
				void (chance(0.5) ? feedController.loadFullHistory(SESSION) : feedController.loadOlderPage(SESSION));
			}
			else if (what === 8 && chance(0.4)) {
				feedController.stop();
				for (let n = below(12); n--;) server.step();
				if (chance(0.4)) server.rewind();
				if (chance(0.3)) feedController.invalidate();
				state = { ...state, messages: [], isLoadingSession: true };
				feedController.start(SESSION);
			}
			server.pickWindow();
			await settle(below(3) * 200);
			if (!state.isLoadingSession) expect(state.messages.length, `seed ${seed}: shown empty`).toBeGreaterThan(0);
		}
		for (let i = 0; i < 4; i++) {
			await settle(20_000); // every reconnect has happened
			for (const c of connections.filter(c => !c.closed)) deliver(c, Infinity);
		}
		await settle(300);

		// A replay leaves out the pieces of a tool's input that its `tool.use`
		// repeats, so what they alone carry depends on when the reader was there.
		const settled = (messages: ActiveSessionState['messages']) => messages.map((m) => {
			const { timestamp: _at, partialToolInput: _pieces, ...rest } = m;
			return rest;
		});
		const whole = withLogEpoch(reduceAll(log as unknown as WireEvent[]), epoch);
		const shown = state.messages;
		expect(new Set(shown.map(m => m.id)).size, `seed ${seed}: a row twice`).toBe(shown.length);
		expect(shown.length, `seed ${seed}: empty`).toBeGreaterThan(0);
		expect(settled(shown), `seed ${seed}`).toEqual(settled(whole.messages.slice(-shown.length)));
		if (!state.historyPartial) expect(shown, `seed ${seed}: not whole`).toHaveLength(whole.messages.length);
		expect(state.isStreaming, `seed ${seed}`).toBe(whole.isStreaming);
		expect(state.activeTasks.map(t => t.id), `seed ${seed}`).toEqual(whole.activeTaskSummaries.filter(t => t.status === 'running').map(t => t.id));
		return { loads, windowed: state.olderHistory === 'available' };
	}

	it('ends on the end of the full fold, with no row missing, doubled or out of order', async () => {
		const seen = { loads: 0, windowed: 0, whole: 0 };
		const runs = Number(process.env.WINDOW_FUZZ_RUNS ?? 150);
		const first = Number(process.env.WINDOW_FUZZ_SEED ?? 1);
		for (let seed = first; seed < first + runs; seed++) {
			log = []; tailFrom = keptFrom = null; connections = []; refuse = { times: 0, status: 500 };
			switchedOff = seed % 5 === 0;
			state = { ...state, messages: [], isLoadingSession: true, isStreaming: false, activeTasks: [], olderHistory: null };
			const { loads, windowed } = await run(seed);
			seen.loads += loads;
			seen[windowed ? 'windowed' : 'whole']++;
			feedController.stop();
			feedController.invalidate();
		}
		if (runs < 100) return;
		// The dice reached both kinds of ending.
		expect(seen.loads).toBeGreaterThan(50);
		expect(seen.windowed).toBeGreaterThan(10);
		expect(seen.whole).toBeGreaterThan(10);
	}, 60_000);
});
