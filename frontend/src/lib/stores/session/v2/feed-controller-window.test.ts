/**
 * Newest turns first, and the full history in its place when it is needed.
 *
 * Runs the real SSE client against a fake server that holds one event log and
 * answers like `/events`, so a drop, a resume and the background load take the
 * paths they take in the browser.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('$lib/services/error-reporter', () => ({ reportClientError: vi.fn() }));

import { feedController } from './feed-controller';
import { reduceAll, type WireEvent } from './reducer';
import type { ActiveSessionState } from '../../active-session';

type Ev = Record<string, unknown> & { seq: number };
const SESSION = 'long-chat';

let log: Ev[] = [];
let epoch = 'epoch-1';
/** Where a `tail=1` load starts; null: the server sends everything. */
let tailFrom: number | null = null;

interface Connection {
	url: URL;
	from: number;
	send: (chunk: string) => void;
	drop: () => void;
	closed: boolean;
}
let connections: Connection[] = [];
/** Per connection (in order): stop after this many events, before caught_up. */
let cutAfter: Array<number | undefined> = [];

const frame = (e: Ev) => `id: ${e.seq}\nevent: ${e.type}\ndata: ${JSON.stringify(e)}\n\n`;
const control = (type: string, data: unknown) => `event: ${type}\ndata: ${JSON.stringify(data)}\n\n`;
const lastSeq = () => log[log.length - 1]?.seq ?? 0;

function fakeFetch(input: string, init: RequestInit): Promise<Response> {
	const url = new URL(input, 'http://x');
	let from = Number(url.searchParams.get('from_seq'));
	let out!: ReadableStreamDefaultController<Uint8Array>;
	const encoder = new TextEncoder();
	const body = new ReadableStream<Uint8Array>({ start: (c) => { out = c; } });
	const connection: Connection = {
		url, from, closed: false,
		send: (chunk) => { if (!connection.closed) out.enqueue(encoder.encode(chunk)); },
		drop: () => { if (!connection.closed) { connection.closed = true; out.close(); } },
	};
	init.signal?.addEventListener('abort', () => { connection.closed = true; });
	const cut = cutAfter[connections.length];
	connections.push(connection);
	const sent = url.searchParams.get('epoch');
	if (from > 0 && sent && sent !== epoch) { connection.send(control('reset', { reason: 'epoch', epoch })); from = 0; }
	if (from === 0 && url.searchParams.get('tail') === '1' && tailFrom !== null) {
		connection.send(control('window_start', { seq: tailFrom }));
		from = tailFrom - 1;
	}
	const rows = log.filter(e => e.seq > from);
	for (const e of rows.slice(0, cut)) connection.send(frame(e));
	if (cut === undefined) connection.send(control('caught_up', { seq: Math.max(from, lastSeq()), epoch }));
	else connection.drop();
	return Promise.resolve(new Response(body, { status: 200, headers: { 'x-log-epoch': epoch } }));
}

function append(...events: Array<Record<string, unknown>>): Ev[] {
	return events.map((e) => {
		const seq = lastSeq() + 1;
		const row = { id: `e${seq}`, session_id: SESSION, seq, created_at: new Date(1.7e12 + seq * 1000).toISOString(), ...e } as Ev;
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
	log = []; epoch = 'epoch-1'; tailFrom = null; connections = []; cutAfter = [];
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
	});
});
afterEach(() => {
	feedController.stop();
	feedController.invalidate();
	vi.useRealTimers();
	vi.unstubAllGlobals();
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

	it('keeps the stored output total and only adds what is answered from here on', async () => {
		await openLongChat();
		expect(state.totalTokensOut).toBe(5000);
		live(...turn('t6'));
		await settle(300);
		expect(state.totalTokensOut).toBe(5010);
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

	it('resumes a window from its cache as a window', async () => {
		await openLongChat();
		feedController.stop();
		expect(feedController.cachedPatch(SESSION)).toMatchObject({ olderHistory: 'available' });
		feedController.start(SESSION);
		await settle(300);
		expect(connections[1].from).toBe(lastSeq());
		expect(state.olderHistory).toBe('available');
		await feedController.loadFullHistory(SESSION);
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

describe('the full history', () => {
	it('takes the window\'s place in one step', async () => {
		await openLongChat();
		const lengths = new Set<number>();
		feedController.attach({
			update: (fn) => { state = fn(state); lengths.add(state.messages.length); }, getState: () => state,
			requestPendingQuestions: () => {}, requestPendingPermissions: () => {}, resolveInteractionByRequestId: () => {},
		});
		const shown = state.messages.map(m => m.id);
		const loading = feedController.loadFullHistory(SESSION);
		expect(state.olderHistory).toBe('loading');
		expect(feedController.loadFullHistory(SESSION)).toBe(loading);
		await expect(loading).resolves.toBe(true);
		expect(texts()).toEqual(full());
		expect([...lengths]).toEqual([4, 12]);
		// The rows on screen are the same rows.
		expect(state.messages.slice(-4).map(m => m.id)).toEqual(shown);
		expect(state.olderHistory).toBeNull();
		expect(state.totalTokensOut).toBe(60);
		expect(connections[1].closed).toBe(true);
		expect(connections[0].closed).toBe(false);
	});

	it('neither misses nor doubles what arrives while it loads', async () => {
		await openLongChat();
		cutAfter = [undefined, 5];
		const loading = feedController.loadFullHistory(SESSION); // drops after 5 events
		await settle();
		// A turn starts streaming on the live feed meanwhile.
		live(...append({ type: 'turn.started', turn_id: 't6' }, { type: 'message.user', turn_id: 't6', content: 'new' },
			{ type: 'assistant.text_delta', turn_id: 't6', text: 'one ' }));
		await settle(300);
		expect(state.messages.at(-1)?.content).toBe('one ');
		await settle(2_000); // the background load reconnects at its own cursor
		await expect(loading).resolves.toBe(true);
		expect(connections[2].from).toBe(5);
		expect(connections[2].url.searchParams.get('epoch')).toBe(epoch);
		live(...append({ type: 'assistant.text_delta', turn_id: 't6', text: 'two' }));
		await settle(300);
		expect(texts()).toEqual(full());
		expect(state.isStreaming).toBe(true);
	});

	it('waits for the live feed when it read further than that has shown', async () => {
		await openLongChat();
		const rows = turn('t6');
		let loaded = false;
		void feedController.loadFullHistory(SESSION).then(() => { loaded = true; });
		await settle(300);
		expect(loaded).toBe(false);
		live(...rows);
		await settle(300);
		expect(loaded).toBe(true);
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
		await feedController.loadFullHistory(SESSION);
		expect(state.messages.map(m => m.id)).toContain('local-1');
		expect(texts()).toEqual([...full(), 'waiting']);
	});

	it('is given up when the chat is left', async () => {
		await openLongChat();
		cutAfter = [undefined, 2];
		const loading = feedController.loadFullHistory(SESSION);
		await settle();
		feedController.stop();
		await expect(loading).resolves.toBe(false);
		await settle(5_000);
		expect(connections).toHaveLength(2);
	});

	it('starts the chat over when the log was replaced meanwhile', async () => {
		await openLongChat();
		log = []; tailFrom = null; epoch = 'epoch-2';
		turn('fresh', 'after the clear');
		await expect(feedController.loadFullHistory(SESSION)).resolves.toBe(false);
		await settle(2_000);
		expect(texts()).toEqual(['after the clear', 'reply fresh']);
		expect(state.olderHistory).toBeNull();
	});

	it('comes back whole after a reset, for a reader who already had it', async () => {
		await openLongChat();
		await feedController.loadFullHistory(SESSION);
		epoch = 'epoch-2';
		connections[0].send(control('reset', { reason: 'epoch', epoch }));
		await settle(300);
		expect(connections.at(-1)!.url.searchParams.get('tail')).toBeNull();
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
});
