/** Execute MessageArea's actual pre-render transaction with controlled ticks.
 * jsdom has no scroll layout; geometry alone is supplied by the probe. */
import { describe, expect, it, vi } from 'vitest';
import { createMessageSender, type MessageSenderDeps } from '$lib/stores/session/message-sender';
import type { ActiveSessionState } from '$lib/stores/active-session';
import { pendingQueue } from '$lib/stores/session/pending-queue';
import { isUserScrollUpGesture, nextStickToBottom } from '$lib/stores/session/auto-scroll';
import { createTranscriptWindow, pagingLead } from './transcript-window';
import { landedFromQueue } from '$lib/utils/queue-handoff';
import { visibleTurnError } from '$lib/stores/session/turn-error-banner';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// Only transport/voice edges are stubbed: admission and all four echo branches
// execute createMessageSender itself, then feed its emitted store snapshots into
// the production pre-render transaction and rendered tail style binding below.
vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { current: { sessions: [] } } }));
vi.mock('$lib/services/voiceCall', () => ({ isCallActiveFor: () => false, sendVoiceText: vi.fn() }));
vi.mock('$lib/services/voiceExecutionContext', () => ({ persistVoiceContext: vi.fn(), voiceContextFor: () => ({}) }));
vi.mock('$lib/api/git', () => ({ reopenWorktree: vi.fn(), generateBranchNameLocal: () => 'auto/test' }));
vi.mock('$lib/api/client', () => ({ api: { post: vi.fn(), get: vi.fn(), put: vi.fn(), delete: vi.fn() } }));

const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/MessageArea.svelte'), 'utf8');
const slotStyle = source.match(/style:min-height=\{(`[^`]+`)\}/)?.[1];
if (!slotStyle) throw new Error('Missing rendered tail slot binding');
const renderSlotStyle = new Function('tailQueueSlotPx', `return ${slotStyle}`);
function between(start: string, end: string) {
	const from = source.indexOf(start), to = source.indexOf(end, from);
	if (from < 0 || to <= from) throw new Error(`Missing floor transaction: ${start}`);
	return source.slice(from, to);
}
const transaction = between("let layoutBoundary = '';", '// Rendered geometry has one lifecycle').replace(': QueueHandoffMark | null', '');
const reserve = between('function readingFloorReserve()', 'async function maintainCurrentTurnAnchor').replaceAll('(): number', '()');
const beginShift = between('windowShifting = true;', 'mountedRange = next;');
const beginTurn = between('function startCurrentTurnAnchor(', '/**\n\t * Where a stopped turn').replace('messageId: string', 'messageId');
const freeFloor = between('/** Stop reserving px the followed floor captured', '/** The highest banner offset').replace('px: number', 'px');
const handoffRelease = between("\t// Give a queue handoff's held slot back", '\t// Keep a freshly-sent pending bubble in view')
	.replace(': number | null', '');

type Session = Pick<ActiveSessionState, 'sessionId' | 'messages' | 'isStreaming' | 'liveTurnId' | 'error' | 'queuedMessages' | 'localSendIntent'>;
const session = (id: string, count = 2): Session => ({ sessionId: id, messages: Array(count).fill({}), isStreaming: false, liveTurnId: null, error: null, queuedMessages: [] });

function probe() {
	// Render the real style binding into an actual slot element. jsdom supplies
	// no layout, so its measured queue height remains explicitly controlled.
	const slot = document.createElement('div');
	slot.innerHTML = '<div class="tail-controls"></div>';
	const tail = slot.firstElementChild as HTMLElement;
	const env = {
		session: session('long'), scrollTop: 5000, proseEnd: 200, taskExtent: 0,
		follows: true, pendingHeight: 0, gap: 18, calls: [] as string[], ticks: [] as (() => void)[],
		frames: [] as (() => void)[], restingRows: false,
		landedFromQueue, visibleTurnError
	};
	const create = new Function('env', `
		let $activeSession = env.session, lastKnownScrollTop = env.scrollTop, transcriptRevision = 0, clampToRestore = null;
		let followedViewportEnd = 0, followedProseEnd = 0, followedFloorContext = null;
		let presentedTailError = null, tailErrorOffsetPx = 0, tailQueueSlotPx = 0, handoffSlotPx = 0;
		let handoffPainted = false, heldBlankPx = 0, handoffHold = 0;
		let windowShifting = false, windowShiftVersion = 0, pendingReadingRestore = null;
		let isMounted = true, shouldAutoScroll = true, programmaticScrollDepth = 0;
		let currentTurnAnchorId = 'anchor', cleanup, showJumpToLatest = false;
		const clearJumpRevealTimer = () => {};
		// One painted layout: the live scrollTop, and the prose end (scroll coordinates) under it.
		const containerRef = { clientHeight: 600, get scrollTop() { return env.scrollTop; }, getBoundingClientRect: () => ({ top: 0 }) };
		const tailSpacerRef = {
			get previousElementSibling() { return env.taskExtent ? {
				hasAttribute: name => name === 'data-transcript-task-row',
				getBoundingClientRect: () => ({ top: env.proseEnd - env.scrollTop })
			} : null; },
			getBoundingClientRect: () => ({ top: env.proseEnd + env.taskExtent - env.scrollTop })
		};
		// Painted height: the queue's own height, or the slot holding it open.
		const painted = () => Math.max(env.pendingHeight, tailQueueSlotPx);
		// The queue's bubbles dock at the slot's bottom; an empty queue docks none.
		const row = { getBoundingClientRect: () => ({ top: painted() - env.pendingHeight }) };
		const tailControlsRef = {
			getBoundingClientRect: () => ({ top: 0, bottom: painted(), height: painted() }),
			querySelector: () => env.pendingHeight > 0 ? { firstElementChild: row } : null
		}, chatColumnRef = {};
		const getComputedStyle = () => ({ rowGap: String(env.gap) }), rowGapPx = () => env.gap, roomUnderReserve = () => 0;
		const activeSession = {}, get = () => env.session;
		const liveActiveSession = { clearError: () => { env.session = { ...env.session, error: null }; } };
		const untrack = fn => fn();
		const tick = () => new Promise(resolve => env.ticks.push(resolve));
		const requestAnimationFrame = fn => { env.frames.push(fn); return env.frames.length; };
		const maintainCurrentTurnAnchor = () => env.calls.push('anchor');
		const followGrowthNow = () => env.calls.push('follow');
		const refreshLatestTurnTailReserve = () => env.calls.push('reserve');
		const markProgrammaticScrollSettling = () => env.calls.push('settle');
		const pendingMessages = { get length() { return $activeSession.queuedMessages?.length ?? 0; } };
		const notSentHold = { messages: [] }, restingOnNotSentRows = () => env.restingRows;
		const landedFromQueue = env.landedFromQueue;
		let bannerError = null;
		const effects = [];
		const $effect = { pre: fn => { effects.push(fn); } };
		${reserve}
		${freeFloor}
		${transaction}
		${beginTurn}
		${handoffRelease}
		return {
			start: fromQueue => startCurrentTurnAnchor('next', fromQueue),
			dismiss: () => dismissTailError(),
			run() {
				cleanup?.();
				$activeSession = env.session;
				bannerError = env.visibleTurnError($activeSession);
				lastKnownScrollTop = env.scrollTop;
				shouldAutoScroll = env.follows;
				// Both pre-render effects, in source order, as one commit.
				cleanup = effects[0]();
				effects.slice(1).forEach(fn => fn());
			},
			shift() { windowShiftVersion++; ${beginShift} },
			endShift() { windowShifting = false; },
			setRestore(top) {
				pendingReadingRestore = top === null ? null : { container: containerRef, version: windowShiftVersion, top };
			},
			floor: () => followedViewportEnd,
			reserve: () => readingFloorReserve(),
			free: px => freeFollowedFloor(px),
			queueSlot: () => tailQueueSlotPx,
			handoffSlot: () => handoffSlotPx,
			errorOffset: () => tailErrorOffsetPx,
			presentedError: () => presentedTailError,
			depth: () => programmaticScrollDepth
		};
	`);
	const state = create(env) as { dismiss(): void; start(fromQueue: boolean): void; run(): void; shift(): void; endShift(): void; setRestore(top: number | null): void; floor(): number; reserve(): number; free(px: number): void; queueSlot(): number; handoffSlot(): number; errorOffset(): number; presentedError(): string | null; depth(): number };
	const settle = async () => { for (let i = 0; i < 4; i++) await Promise.resolve(); };
	return {
		env, ...state,
		render() { state.run(); tail.style.minHeight = renderSlotStyle(state.queueSlot()); return tail; },
		async flush() { env.ticks.splice(0).forEach(resolve => resolve()); await Promise.resolve(); env.frames.splice(0).forEach(fn => fn()); },
		/** One animation frame, then the microtasks (Svelte ticks included) that run before its paint. */
		async frame() {
			env.frames.splice(0).forEach(fn => fn());
			for (let i = 0; i < 4; i++) { await settle(); env.ticks.splice(0).forEach(resolve => resolve()); }
			await settle();
		}
	};
}

/** The real sender owns intent publication; this adapter only records its updates. */
function senderSnapshots(initial: Session, authoritative = false, switchOnConnection?: Session) {
	const asActive = (value: Session) => ({ title: 'Existing chat', profile: 'claude-code', project: 'proj-1',
		worktreeIntent: 'local', pendingPeerMessages: [], ...value } as unknown as ActiveSessionState);
	let state = asActive(initial);
	const snapshots: ActiveSessionState[] = [];
	const deps = {
		getState: () => state,
		update: (fn: (s: ActiveSessionState) => ActiveSessionState) => { state = fn(state); snapshots.push(state); },
		internal: { pendingTools: new Set(), awaitingNewSession: false, pendingRequestId: null,
			stopRequestedBeforeSession: false, worktreeCreationGeneration: 0, worktreeCreateAbort: null },
		wsConn: { isConnected: () => {
			if (switchOnConnection) { state = asActive(switchOnConnection); switchOnConnection = undefined; }
			return true;
		}, connect: vi.fn(), send: () => true, resetReconnectAttempts: vi.fn() },
		sessionEphemeralCache: { remove: vi.fn(), restore: () => null }, appData: { loadSessions: vi.fn(), loadApiUserSessions: vi.fn() },
		persistSession: vi.fn(), stopTimeout: { get: () => null, set: vi.fn() },
		getActiveSession: () => ({ sendMessage: vi.fn(), createWorktree: vi.fn(), autoCreateWorktree: vi.fn() })
	} as unknown as MessageSenderDeps;
	const sender = createMessageSender(deps);
	return {
		getState: () => state,
		async send(skipMessageAppend = false) {
			const start = snapshots.length;
			const authority = vi.spyOn(pendingQueue, 'authoritySpokeSince').mockReturnValue(authoritative);
			try { expect(await sender.sendMessage('fresh local send', { skipMessageAppend })).toBe(true); }
			finally { authority.mockRestore(); }
			return snapshots.slice(start);
		}
	};
}

function presentedSlot() {
	const p = probe(); p.render();
	p.env.pendingHeight = 164.9375;
	p.env.session = { ...session('long', 18), error: 'CLI error', isStreaming: true };
	expect(p.render().style.minHeight).toBe('164.9375px');
	return p;
}

function captureLongFloor(p: ReturnType<typeof probe>) {
	p.run();
	p.env.session = session('long', 3);
	p.run();
	expect(p.floor()).toBe(5600);
}

describe('MessageArea followed-floor coordinate ownership', () => {
	it.each([
		{ name: 'optimistic queue', streaming: true, skip: false, authoritative: false },
		{ name: 'authoritative queue without local echo', streaming: true, skip: false, authoritative: true },
		{ name: 'pre-appended message', streaming: false, skip: true, authoritative: false },
		{ name: 'transcript append', streaming: false, skip: false, authoritative: false }
	])('renders the released slot from real sender snapshots: $name', async ({ streaming, skip, authoritative }) => {
		const p = presentedSlot();
		// Automatic queued handoff (including clearing error) is not fresh intent.
		p.env.pendingHeight = 86.71875;
		p.env.session = { ...p.env.session, error: null, isStreaming: streaming };
		p.start(true);
		expect(p.render().style.minHeight).toBe('164.9375px');
		const producer = senderSnapshots(p.env.session, authoritative);
		const snapshots = await producer.send(skip);
		expect(snapshots.length).toBeGreaterThan(0);
		for (const snapshot of snapshots.filter(s => s.error === null)) {
			p.env.session = snapshot;
			expect(p.render().style.minHeight).toBe('0px');
			expect(p.errorOffset()).toBe(0);
			expect(p.presentedError()).toBeNull();
		}
		if (streaming || skip) expect(producer.getState().messages).toBe(snapshots[0].messages);
		// Later fromQueue delivery and Stop must not reintroduce the old slot.
		p.env.pendingHeight = 0;
		p.env.session = { ...producer.getState(), queuedMessages: [], isStreaming: false };
		p.start(true);
		expect(p.render().style.minHeight).toBe('0px');
	});

	it('ignores real intent captured for another session when the view changed during send', async () => {
		const p = presentedSlot();
		const producer = senderSnapshots({ ...p.env.session, sessionId: 'other' }, false, p.env.session);
		const snapshots = await producer.send();
		const emitted = snapshots.at(-1)!;
		expect(emitted.sessionId).toBe('long');
		expect(emitted.localSendIntent?.sessionId).toBe('other');
		p.env.session = emitted;
		expect(p.render().style.minHeight).toBe('164.9375px');
		expect(p.presentedError()).toBe('CLI error');
	});

	it('retains the rendered slot through automatic error clearing, queue drain and Stop without fresh intent', () => {
		const p = presentedSlot();
		p.env.pendingHeight = 0;
		p.env.session = { ...p.env.session, error: null, queuedMessages: [], isStreaming: false };
		p.start(true);
		expect(p.render().style.minHeight).toBe('164.9375px');
		expect(p.presentedError()).toBe('CLI error');
	});

	describe('queue handoff hold', () => {
		const queued = (n: number) => Array.from({ length: n }, (_, i) => ({ id: `q${i}` })) as unknown as Session['queuedMessages'];
		const turn = (messages: number, queue: number) => ({ ...session('long', messages), isStreaming: true, queuedMessages: queued(queue) });
		/** A queued prompt's row lands in the same commit its bubble leaves, painted at `painted`px. */
		function handoff(painted: number, queue = 3) {
			const p = probe();
			p.env.session = turn(18, queue); p.render();
			p.env.pendingHeight = painted;
			p.env.session = turn(19, queue - 1);
			expect(p.render().style.minHeight).toBe(`${painted}px`);
			return p;
		}
		const paint = async (p: ReturnType<typeof probe>) => { await p.frame(); await p.frame(); };

		it('keeps a live hold through a queued send in the middle of it', async () => {
			const p = handoff(300, 2);
			p.env.pendingHeight = 80;
			const producer = senderSnapshots(p.env.session);
			const snapshots = await producer.send();
			expect(snapshots.some(s => s.localSendIntent)).toBe(true);
			for (const snapshot of snapshots) {
				p.env.session = snapshot;
				expect(p.render().style.minHeight).toBe('300px');
			}
			expect(p.handoffSlot()).toBe(300);
		});
	});

	describe('handoff slot release', () => {
		const release = source.slice(source.indexOf("\t// Give a queue handoff's held slot back"));
		const body = release.slice(0, release.indexOf('\n\t});\n') + 5);
		function harness(pending: number, slot: number, held: number, error: string | null = null) {
			return new Function('pendingCount', 'slot', 'held', 'error', `
				let tailQueueSlotPx = slot, handoffSlotPx = held, presentedTailError = error, effect;
				const pendingMessages = { length: pendingCount };
				const untrack = fn => fn();
				const $effect = { pre: fn => { effect = fn; } };
				${body}
				effect();
				return { slot: tailQueueSlotPx, held: handoffSlotPx };
			`)(pending, slot, held, error) as { slot: number; held: number };
		}

		it('keeps the slot while any bubble is docked under it', () => {
			expect(harness(1, 176.828125, 176.828125)).toEqual({ slot: 176.828125, held: 176.828125 });
		});

		it('gives the slot back once the queue below it is empty', () => {
			expect(harness(0, 176.828125, 176.828125)).toEqual({ slot: 0, held: 0 });
		});

		it('leaves a slot that now belongs to an error or a newer measurement alone', () => {
			expect(harness(0, 176.828125, 176.828125, 'CLI error')).toEqual({ slot: 176.828125, held: 0 });
			expect(harness(0, 120.71875, 176.828125)).toEqual({ slot: 120.71875, held: 0 });
		});
	});

	it('releases both slots when the reader dismisses the error', () => {
		const p = probe(); p.run();
		p.env.pendingHeight = 164.9375;
		p.env.session = { ...session('long', 18), error: 'CLI error' }; p.run();
		p.dismiss();
		expect(p.queueSlot()).toBe(0);
		expect(p.errorOffset()).toBe(0);
		expect(p.env.session.error).toBeNull();
		expect(source).toContain('onclick={dismissTailError}');
	});

	it.each(['switch', 'clear'] as const)('releases the error queue slot on %s', action => {
		const p = probe(); p.run();
		p.env.pendingHeight = 164.9375;
		p.env.session = { ...session('long', 18), error: 'CLI error' }; p.run();
		p.env.session = action === 'switch' ? session('other') : session('long', 0);
		p.run();
		expect(p.queueSlot()).toBe(0);
	});

	it('holds a pending reading destination until scroll is applied or the window changes', () => {
		const p = probe();
		p.env.follows = false;
		p.env.scrollTop = 0;
		p.env.proseEnd = 560;
		p.run();
		expect(p.reserve()).toBe(40);

		p.setRestore(86);
		expect(p.reserve()).toBe(126);
		p.env.scrollTop = 86;
		p.setRestore(null);
		expect(p.reserve()).toBe(126);

		p.env.scrollTop = 0;
		p.setRestore(86);
		p.shift();
		p.endShift();
		expect(p.reserve()).toBe(40);
	});

	it('does not carry the outgoing long scroll offset into a short completed chat', () => {
		const p = probe();
		captureLongFloor(p);
		p.env.session = session('short', 1);
		p.run();
		expect(p.floor()).toBe(0);
		expect(p.reserve()).toBe(0);
	});

	it('holds the room below the captured prose, not prose that shrinks under the follower', () => {
		// A live work run folds into one label when new prose starts: the prose
		// above a follower shrinks by more than the 600px view. Holding that shrink
		// kept scrollTop on the old end and left the whole viewport blank.
		const p = probe();
		p.env.proseEnd = 5560;
		captureLongFloor(p);
		expect(p.reserve()).toBe(40);
		p.env.proseEnd = 4660;
		expect(p.reserve()).toBe(40);
		// The browser clamps to the shorter transcript; the next boundary must not
		// recapture the collapsed prose, even from a stale scroll baseline.
		p.env.scrollTop = 4100;
		p.env.session = session('long', 4); p.run();
		expect(p.floor()).toBe(4700);
		expect(p.reserve()).toBe(40);
		// Growth (a delivered row landing after its bubble left) still consumes it.
		p.env.proseEnd = 4690;
		expect(p.reserve()).toBe(10);
		// A reader who is not following is still owed their own viewport end.
		p.env.follows = false; p.env.proseEnd = 4500; p.run();
		expect(p.reserve()).toBe(4100 + 600 - 4500);
	});

	it('holds the departing running-task row, but not prose folding above it, on Stop', () => {
		const p = probe();
		p.env.proseEnd = 5469;
		p.env.taskExtent = 91;
		captureLongFloor(p);
		expect(p.reserve()).toBe(40);
		p.env.taskExtent = 0;
		expect(p.reserve()).toBe(131);
		p.env.proseEnd -= 900;
		expect(p.reserve()).toBe(131);
	});

	it('owes a queue bubble that docks after a fold its whole room through dequeue', () => {
		// Round-1 review order: fold from 5600/5560, then a fresh 144px bubble
		// takes the follower to a 4844 viewport end over 4660 prose. Its dequeue
		// lands before the transcript row: the floor must still owe 184px, or
		// the follower clamps 144px up and back down.
		const p = probe();
		p.env.proseEnd = 5560;
		captureLongFloor(p);
		p.env.proseEnd = 4660; p.env.scrollTop = 4100;
		const queued = (status: string) => ({ ...session('long', 3), isStreaming: true, queuedMessages: [{ id: 'q1', status }] } as unknown as Session);
		p.env.session = queued('sending'); p.env.pendingHeight = 144; p.run();
		expect(p.floor()).toBe(4700);
		p.env.scrollTop = 4244; // The follower followed the painted bubble down.
		p.env.session = queued('queued'); p.run();
		expect(p.floor()).toBe(4844);
		// Dequeue: the bubble leaves the reserve; its row is not delivered yet.
		p.env.session = { ...session('long', 3), isStreaming: true }; p.env.pendingHeight = 0; p.run();
		expect(p.floor()).toBe(4844);
		expect(p.reserve()).toBe(184);
		// The delivered row consumes the held room, not more.
		p.env.session = { ...session('long', 4), isStreaming: true }; p.env.proseEnd = 4760; p.run();
		expect(p.reserve()).toBe(84);
	});

	it('gives each repeated fold back once and never resurrects collapsed prose', () => {
		const p = probe();
		p.env.proseEnd = 5560;
		captureLongFloor(p);
		for (const [prose, top] of [[4660, 4100], [3900, 3340], [3100, 2540]]) {
			p.env.proseEnd = prose;
			expect(p.reserve()).toBe(40);
			p.env.scrollTop = top;
			p.env.session = { ...p.env.session, messages: [...p.env.session.messages, {}] } as Session; p.run();
			expect(p.floor()).toBe(prose + 40);
			expect(p.reserve()).toBe(40);
		}
		// A later, larger painted end over the same prose is owed in full.
		p.env.scrollTop = 2700; p.env.session = { ...p.env.session, liveTurnId: 'live' } as Session; p.run();
		expect(p.floor()).toBe(3300);
		expect(p.reserve()).toBe(200);
	});

	it('frees error room from the shrink-adjusted floor, and every floor reset clears its prose end', () => {
		const p = probe();
		p.env.proseEnd = 5500;
		captureLongFloor(p);
		expect(p.reserve()).toBe(100);
		p.env.proseEnd = 4600;
		p.free(30);
		expect(p.reserve()).toBe(70);
		p.env.scrollTop = 4000 - 30; p.env.session = session('long', 4); p.run();
		expect(p.reserve()).toBe(70);
		// Detach, switch, clear, eviction and fresh sends reset the floor; the
		// prose end it was read over must go with it, or a later capture would
		// carry a phantom shrink.
		const resets = source.match(/(?<!let )followedViewportEnd = [^;]*0;/g) ?? [];
		expect(resets.length).toBeGreaterThan(4);
		expect(resets.every(line => line === 'followedViewportEnd = followedProseEnd = 0;')).toBe(true);
	});

	it('still protects same-context terminal growth and never captures a scrolled-up reader', async () => {
		const p = probe();
		captureLongFloor(p);
		await p.flush();
		expect(p.env.calls).toEqual(['anchor', 'follow']);
		p.env.follows = false;
		p.env.session = session('long', 4); p.run();
		await p.flush();
		expect(p.env.calls).toEqual(['anchor', 'follow']);
	});
});

const anchorMaintenance = between('async function maintainCurrentTurnAnchor(', 'function followGrowthNow()')
	.replace('beforeShrink?: number', 'beforeShrink');

const rangeShift = between('function applyMountedRange(', 'function loadOlderItems(')
	.replace('next: TranscriptRange', 'next').replaceAll('<HTMLElement>', '')
	.replace('let delta: number | undefined;', 'let delta;');

const rangePrefix = between('function applyMountedRange(', 'const container = containerRef;')
	.replace('next: TranscriptRange', 'next').replaceAll('<HTMLElement>', '');
const rangeCommit = between('const version = ++windowShiftVersion;', 'void tick().then(async () => {');
function appendProbe(overrides: Record<string, unknown> = {}) {
	const env = { start: 0, end: 2, next: { start: 0, end: 3 }, allowed: true, follows: true,
		shifting: false, gap: 0, leadingKey: 'first', firstKey: 'first', removed: 120.21875, headerHeight: 44, retainedKey: 'second', ...overrides };
	return new Function('env', `
		let mountedRange = { start: env.start, end: env.end };
		const mountedStart = mountedRange.start, mountedEnd = mountedRange.end, earlierShown = mountedStart > 0;
		let followedViewportEnd = 5600, windowShiftVersion = 4, windowShifting = env.shifting, leadingGap = env.gap;
		let selectionBlocksNavigation = false, shouldAutoScroll = env.follows, anchorRounding = null;
		const transcriptWindow = { selectionLimited: false }, pinnedTranscriptRange = () => null;
		const first = { dataset: { transcriptKey: env.leadingKey }, getBoundingClientRect: () => ({ top: 100 }) };
		const retained = { dataset: { transcriptKey: env.retainedKey }, getBoundingClientRect: () => ({ top: 100 + env.removed }) };
		const chatColumnRef = { querySelector: () => first, querySelectorAll: () => [first, retained] };
		const earlierRowRef = { getBoundingClientRect: () => ({ height: env.headerHeight }) };
		const getComputedStyle = () => ({ rowGap: '18' }), roomUnderReserve = () => 0;
		const displayItems = [{ key: env.firstKey }, { key: 'second' }, { key: 'third' }];
		const displayItemKey = item => item.key;
		const windowSessionKey = 'long', mountedRangeCache = new Map(), SCROLL_CACHE_MAX = 1;
		const evictOldest = () => {};
		${rangePrefix}
		${rangeCommit}
		}
		applyMountedRange(env.next, false, false, env.allowed);
		return { floor: followedViewportEnd, version: windowShiftVersion, shifting: windowShifting,
			gap: leadingGap, range: mountedRange, cached: mountedRangeCache.get(windowSessionKey) };
	`)(env);
}

describe('automatic same-context follower appends', () => {
	it('does not invalidate coordinates or pending follow work when only the tail grows', () => {
		const state = appendProbe();
		expect(state).toMatchObject({ floor: 5600, version: 4, shifting: false, range: { start: 0, end: 3 }, cached: { start: 0, end: 3 } });
	});

	it.each([
		['unmounted next leading key', { next: { start: 2, end: 3 } }],
		['explicit leading eviction', { next: { start: 1, end: 3 }, allowed: false }],
		['reader leading eviction', { next: { start: 1, end: 3 }, follows: false }],
		['overlapping leading eviction', { next: { start: 1, end: 3 }, shifting: true }],
		['trailing removal', { next: { start: 0, end: 1 } }],
		['replaced leading key', { firstKey: 'replacement' }],
		['new session or explicit navigation', { allowed: false }],
		['scrolled-up reader', { follows: false }],
		['a genuine shift already in progress', { shifting: true }],
		['transcript clear', { next: { start: 0, end: 0 } }]
	] as const)('retains the strict coordinate-shift path for %s', (_name, overrides) => {
		expect(appendProbe(overrides)).toMatchObject({ floor: 0, version: 5, shifting: true });
	});
});

describe('automatic eviction retains the measured coordinate origin before rendering', () => {
	it.each([120.21875, 3223])('retains a %spx leading removal without invalidating follow work', removed => {
		const state = appendProbe({ next: { start: 1, end: 3 }, removed });
		expect(state).toMatchObject({ floor: 5600, version: 4, shifting: false,
			gap: removed - 62, cached: { start: 1, end: 3, leadingGap: removed - 62 } });
	});
	it('adds dropped height to an already-retained origin without charging the control twice', () => {
		expect(appendProbe({ start: 1, end: 3, next: { start: 2, end: 3 }, firstKey: 'unused', removed: 3223,
			leadingKey: 'old', retainedKey: 'third', gap: 400 }))
			.toMatchObject({ gap: 3623, floor: 5600, version: 4, shifting: false });
	});
});

// Execute each production older-edge entry point, with only layout/state edges
// supplied by the probe. The optional helper also lets the pre-fix inline rule
// execute for red-before proof instead of failing on a missing symbol.
const olderEdgeRule = (source.match(/function olderEdgeDistance\(scrollTop: number\) \{[^}]*\}/)?.[0] ?? '')
	.replace('scrollTop: number', 'scrollTop');
const readerScrollEdge = between('// Shift only in the reader\'s direction', '// Save scroll position');
const readerWheel = between('function handleWheel(', '// Touch: accumulate').replace('e: WheelEvent', 'e');
const readerTouch = between('let touchLastY = 0;', '/**\n\t * Put a reader').replaceAll('e: TouchEvent', 'e');
const readerLoadOlder = between('function loadOlderItems(', 'function loadNewerItems()');
const readerPrefetch = between('const OLDER_TURNS_LEAD', '/** The saved range, where');
function readerEdgeProbe(kind: 'scroll' | 'wheel' | 'touch' | 'explicit', top: number, gap: number, overrides = {}) {
	const env = { top, gap, up: true, shifting: false, held: false, older: 0, follows: true, start: 10, leftOut: false, loads: 0, changed: false, ...overrides };
	new Function('env', 'kind', 'isUserScrollUpGesture', 'overOpenThought', 'pagingLead', 'nextStickToBottom', `
		const headHeight = () => 0;
		let leadingGap = env.gap, windowShifting = env.shifting, mountedStart = env.start, mountedEnd = 100;
		const $activeSession = { olderHistory: env.failed ? 'failed' : env.leftOut ? 'available' : null };
		const earlierShown = mountedStart > 0 || env.leftOut, pageOlderOnceLoaded = (automatic) => { env.loads++; env.automatic = automatic; };
		const containerRef = { scrollTop: env.top, scrollHeight: 10000, clientHeight: 634 };
		const currentScrollTop = env.top, currentMetrics = { ...containerRef, revision: env.changed ? 1 : 0 };
		const shouldAutoScroll = env.follows, lastScrollMetrics = { ...containerRef, scrollTop: env.top + (env.up ? 120 : -120), revision: 0 };
		const manualNavigationReleaseUntil = env.held ? Date.now() + 10000 : 0, displayItems = Array(100);
		const disengageAutoScroll = () => { env.follows = false; };
		const transcriptWindow = { loadOlder: () => ({ start: 6, end: 30 }) };
		const applyMountedRange = () => { env.older++; }, loadNewerItems = () => {};
		${olderEdgeRule}
		${readerPrefetch}
		${readerLoadOlder}
		${readerWheel}
		${readerTouch}
		if (kind === 'explicit') loadOlderItems();
		if (kind === 'scroll') { ${readerScrollEdge} }
		if (kind === 'wheel') handleWheel({ deltaY: env.up ? -120 : 120 });
		if (kind === 'touch') {
			handleTouchStart({ touches: [{ clientY: 100 }] });
			handleTouchMove({ touches: [{ clientY: env.up ? 120 : 80 }] });
		}
	`)(env, kind, isUserScrollUpGesture, () => false, pagingLead, nextStickToBottom);
	return env;
}

describe('older paging uses the retained mounted origin', () => {
	for (const kind of ['scroll', 'wheel', 'touch'] as const) {
		it.each([2400, 1500])(`${kind} pages before a retained gap leaves blank history at %spx`, top => {
			expect(readerEdgeProbe(kind, top, 3285.7)).toMatchObject({ older: 1, follows: false });
		});
		it(`${kind} does not page before approaching the mounted content`, () => {
			expect(readerEdgeProbe(kind, 3285.7 + pagingLead(634) + 1, 3285.7).older).toBe(0);
		});
		it(`${kind} retains the zero-gap boundary behavior`, () => {
			expect(readerEdgeProbe(kind, kind === 'scroll' ? pagingLead(634) - 1 : 0, 0)).toMatchObject({ older: 1, follows: false });
		});
		it(`${kind} does not load older history while moving newer`, () => {
			expect(readerEdgeProbe(kind, 1500, 3285.7, { up: false }).older).toBe(0);
		});
		it(`${kind} respects an in-flight range shift`, () => {
			expect(readerEdgeProbe(kind, 1500, 3285.7, { shifting: true }).older).toBe(0);
		});
	}
	it.each(['scroll', 'wheel', 'touch', 'explicit'] as const)('%s at the top of a chat opened on its newest turns loads the turns before them', kind => {
		expect(readerEdgeProbe(kind, 0, 0, { start: 0, leftOut: true })).toMatchObject({ loads: 1, older: 0, follows: false });
		if (kind !== 'explicit') expect(readerEdgeProbe(kind, 0, 0, { start: 0 }).loads).toBe(0);
		// The loader holds scrolling back for a while after a failure; the button asks at once.
		expect(readerEdgeProbe(kind, 0, 0, { start: 0, leftOut: true, failed: true }))
			.toMatchObject({ loads: 1, automatic: kind !== 'explicit' });
	});
	it.each(['scroll', 'wheel', 'touch', 'explicit'] as const)('%s reads the next page before the reader is out of rows', kind => {
		expect(readerEdgeProbe(kind, 0, 0, { start: 24, leftOut: true })).toMatchObject({ older: 1, loads: 1, automatic: true });
		expect(readerEdgeProbe(kind, 0, 0, { start: 25, leftOut: true })).toMatchObject({ older: 1, loads: 0 });
	});
	it('a move up that a change to the transcript made pages for a reader, not for a follower', () => {
		expect(readerEdgeProbe('scroll', 1500, 0, { changed: true })).toMatchObject({ older: 0, follows: true });
		expect(readerEdgeProbe('scroll', 1500, 0, { changed: true, follows: false }).older).toBe(1);
	});
	it('ordinary scroll still respects an explicit navigation hold', () => {
		expect(readerEdgeProbe('scroll', 1500, 3285.7, { held: true }).older).toBe(0);
	});
	it('Show earlier is the same step a scroll takes', () => {
		expect(readerEdgeProbe('explicit', 0, 0)).toMatchObject({ older: 1, follows: false });
		expect(source).toContain('class="earlier-button" onclick={() => loadOlderItems()}');
	});
});

const readerScroll = between('function handleScroll()', '/**\n\t * Release stick-to-bottom');

// Execute the real automatic loader and anchor compensation, not just a stub
// asserting its option. Geometry alone models the prepended DOM in jsdom.
function olderPagingAnchorProbe(expensive: boolean) {
	const env = { top: 24, ticks: [] as (() => void)[] };
	const state = new Function('env', 'expensive', 'createTranscriptWindow', `
		let costs = [1000, expensive ? 8000 : 1000, 1000, 2000];
		const transcriptWindow = createTranscriptWindow({ cost: i => costs[i], budget: 12000, getReadingIndex: () => 3,
			getVisibleRange: () => ({ start: 2, end: 4 }) });
		transcriptWindow.setItemCount(4);
		transcriptWindow.setItemCount(4, { followTail: false });
		costs = [1000, expensive ? 8000 : 1000, 1000, 6000];
		const repriced = transcriptWindow.setItemCount(4, { followTail: false });
		let mountedRange = expensive ? repriced : transcriptWindow.restoreRange({ start: 2, end: 4 });
		const mountedStart = mountedRange.start, mountedEnd = mountedRange.end;
		let windowShiftVersion = 0, windowShifting = false, followedViewportEnd = 0, leadingGap = 0;
		let selectionBlocksNavigation = false, shouldAutoScroll = false, anchorRounding = null;
		let lastKnownScrollTop = env.top, lastScrollMetrics = null;
		const currentTurnAnchorId = null, pinnedTranscriptRange = () => null;
		const rows = [0, 1, 2, 3].map(index => ({ dataset: { transcriptIndex: String(index) },
			get isConnected() { return index >= mountedRange.start && index < mountedRange.end; },
			getBoundingClientRect: () => ({ top: (index - mountedRange.start) * 130 - env.top,
				bottom: (index - mountedRange.start + 1) * 130 - env.top }) }));
		const containerRef = { get scrollTop() { return env.top; }, set scrollTop(top) { env.top = top; },
			getBoundingClientRect: () => ({ top: 0 }), querySelectorAll: () => rows.filter(row => row.isConnected) };
		const windowSessionKey = 'reader', mountedRangeCache = new Map(), SCROLL_CACHE_MAX = 1;
		const evictOldest = () => {}, markProgrammaticScrollSettling = () => {};
		const readScrollMetrics = () => ({ scrollTop: env.top });
		const tick = () => new Promise(resolve => env.ticks.push(resolve));
		const refreshLatestTurnTailReserve = () => {}, disengageAutoScroll = () => {};
		const bringOlderTurnsAhead = () => {};
		${rangeShift}
		${readerLoadOlder}
		const before = rows[3].getBoundingClientRect().top;
		loadOlderItems(true);
		return () => ({ range: mountedRange, before, top: rows[3].getBoundingClientRect().top,
			connected: rows[3].isConnected, shifting: windowShifting });
	`)(env, expensive, createTranscriptWindow) as () => { range: { start: number; end: number }; before: number; top: number; connected: boolean; shifting: boolean };
	return { state, async flush() {
		for (let i = 0; i < 6; i++) { env.ticks.splice(0).forEach(resolve => resolve()); await Promise.resolve(); }
	} };
}

describe('automatic older paging preserves the reading reply anchor', () => {
	it.each([true, false])('retains the reply position after a streaming reprice (expensive prefix=%s)', async expensive => {
		const probe = olderPagingAnchorProbe(expensive);
		await probe.flush();
		const state = probe.state();
		expect(state).toMatchObject({ connected: true, shifting: false, range: { start: 1, end: 4 } });
		expect(state.top).toBe(state.before);
	});
});
