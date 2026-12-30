// @vitest-environment node
/** Run MessageArea's actual reserve, follow, handoff and release code against a
 * small layout model, and check what a reader would see: the applied tail
 * padding, scrollTop, and where the queued bubbles, the reply's end and the
 * error banner land on screen. jsdom has no layout; the model below is the
 * CSS of .chat-column, .tail-controls and .tail-error in MessageArea.svelte. */
import { describe, expect, it } from 'vitest';
import { transformSync } from 'esbuild';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import * as autoScroll from '$lib/stores/session/auto-scroll';
import { landedFromQueue } from '$lib/utils/queue-handoff';

const source = readFileSync(resolve(process.cwd(), 'src/lib/components/chat/MessageArea.svelte'), 'utf8');
function between(start: string, end: string) {
	const from = source.indexOf(start), to = source.indexOf(end, from);
	if (from < 0 || to <= from) throw new Error(`Missing source block: ${start}`);
	return source.slice(from, to);
}
const observerStart = 'const observer = new MutationObserver(() => {';
const observer = between(observerStart, 'observer.observe(chatColumnRef');
const resizeStart = 'resizeObserver = new ResizeObserver((entries) => {';
const resize = between(resizeStart, 'resizeObserver.observe(containerRef);');
// The effect that re-measures once the reader follows again (shouldAutoScroll turns true).
const followStart = '$effect(() => {\n\t\tif (!shouldAutoScroll) return;';
const follow = between(followStart, '\t// A browser clamp belongs');
// Scrollbar, scroll-key and middle-click input, with the document it listens on.
const input = between('\tlet pointerScrolling = false;', '\tfunction handleScroll() {')
	.replace('$effect(() => {', 'const listenForInput = (() => {');
const code = transformSync([
	between('\tfunction markProgrammaticScrollSettling() {', '\tfunction setProgrammaticScrollTop('),
	between('\tfunction cancelCurrentTurnAnchor(', '\t// Queue/error controls share'),
	input,
	between('\tfunction tailControlsExtent(', '\t/**\n\t * Where a stopped turn'),
	between("\tlet layoutBoundary = '';", '\t// Rendered geometry has one lifecycle'),
	between("\t// Give a queue handoff's held slot back", '\t// Keep a freshly-sent pending bubble in view'),
	between('\tfunction handleScroll() {', '\t/**\n\t * Release stick-to-bottom'),
	between('\tlet placeBeforeTaller', '\t// Retained space is outside'),
	between('\tfunction disengageAutoScroll() {', '\t// A reader-controlled disclosure'),
	`const onMutation = () => {${observer.slice(observerStart.length, observer.lastIndexOf('});'))}};`,
	`const onResize = (entries) => {${resize.slice(resizeStart.length, resize.lastIndexOf('});'))}};`,
	`const onFollow = () => {${follow.slice('$effect(() => {'.length, follow.lastIndexOf('});'))}};`
].join('\n'), { loader: 'ts' }).code;

const ROW_GAP = 18, BUBBLE_GAP = 12, BOTTOM = 24;
type Layout = {
	clientHeight: number; scrollTop: number; proseEnd: number; anchorTop: number;
	bubbles: number[]; banner: number; width?: number;
	/** The safe area and call room the column's padding adds under the reserve. */
	room?: number;
	/** The window paged the latest prompt out of the mounted rows. */
	unmounted?: boolean;
};
type Session = { sessionId: string; messages: unknown[]; isStreaming: boolean; liveTurnId: string | null;
	error: string | null; queuedMessages: { id: string }[]; stopRequestedTurnId?: string | null };

function view(layout: Layout, anchored: boolean, isMobile = false) {
	class Node { closest() { return null; } }
	const listeners: Record<string, (e: unknown) => void> = {};
	const store: Record<string, unknown> = {
		...autoScroll, landedFromQueue, READER_JUMP_UP: 'readerjumpup', layout, anchored, platform: { isMobile },
		handoffPainted: false, heldBlankPx: 0, handoffHold: 0, tailErrorBaselinePx: 0, tailErrorWidthPx: 0, tailErrorDockedPx: 0, tailErrorPaintedDockedPx: 0, tailErrorDockedAt: '', handoffExcessFreed: false, transcriptChangedSinceFrame: false,
		// handleScroll's surroundings: a fully mounted window, no rail jump or selection.
		scrollRafPending: false, lastScrollMetrics: null, anchorRounding: null, manualNavigationReleaseUntil: 0,
		mountedStart: 0, mountedEnd: 0, displayItems: [], pinnedTranscriptRange: () => null, STREAM_DEBUG: false,
		scrollPositionCache: new Map(), scrollTopPersist: { schedule: () => {} }, Node, HTMLElement: Node, listeners,
		window: { addEventListener: (type: string, fn: (e: unknown) => void) => { listeners[`window:${type}`] = fn; } },
		queuedPrompts: { releaseStopFollow: () => {} }, pendingScrollToBottom: false,
		document: { getElementById: () => (layout.unmounted ? null : anchorEl),
			addEventListener: (type: string, fn: (e: unknown) => void) => { listeners[type] = fn; } },
		liveActiveSession: { clearError: () => {} },
		getComputedStyle: () => ({ rowGap: String(ROW_GAP), scrollMarginBottom: `${layout.room ?? 0}px`, marginTop: '0', marginBottom: '0', getPropertyValue: () => '0' }),
	};
	// A name only some revisions declare (or a no-op side channel) resolves here.
	const scope = new Proxy(store, {
		has: (target, key) => typeof key === 'string' && (key in target || !(key in globalThis)),
		get: (target, key) => (typeof key !== 'string' ? undefined : key in target ? target[key] : (() => undefined)),
		set: (target, key, value) => { target[key as string] = value; return true; }
	});
	const anchorEl = { getBoundingClientRect: () => ({ top: layout.anchorTop - layout.scrollTop }), compareDocumentPosition: () => 0 };
	return new Function('scope', `with (scope) {
		let $activeSession = null, lastKnownScrollTop = 0, bannerError = null;
		let followedViewportEnd = 0, followedProseEnd = 0, followedFloorContext = null, presentedTailError = null, tailErrorOffsetPx = 0;
		let tailQueueSlotPx = 0, handoffSlotPx = 0;
		let tailReservePx = MIN_TRANSCRIPT_TAIL_RESERVE, latestTurnTailPx = MIN_TRANSCRIPT_TAIL_RESERVE;
		let windowShifting = false, windowShiftVersion = 0, isMounted = true, shouldAutoScroll = true;
		let programmaticScrollDepth = 0, showJumpToLatest = false, selectionBlocksNavigation = false;
		let currentTurnAnchorId = anchored ? 'turn' : null, anchorMaintenanceRaf = null, anchorPlacementOwedFor = null;
		let cleanup, frames = [], effects = [], viewportHeight = 0;
		const transcript = { latestUserTurnId: 'turn' };
		const activeSession = {}, get = () => $activeSession;
		const notSentHold = { messages: [], bubbles: [] }, restingOnNotSentRows = () => false;
		const pendingMessages = { get length() { return $activeSession?.queuedMessages?.length ?? 0; } };
		const $effect = { pre: fn => effects.push(fn) };
		const untrack = fn => fn();
		const turnAnchorId = id => id;
		const requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
		const cancelAnimationFrame = () => {};

		// What the browser has applied: Svelte state reaches the DOM on commit.
		const room = layout.room ?? 0;
		let padding = MIN_TRANSCRIPT_TAIL_RESERVE + room, minHeight = 0, errorOffset = 0;
		const maxTop = () => Math.max(0, layout.proseEnd + padding - layout.clientHeight);
		const clamp = () => { layout.scrollTop = Math.min(Math.max(0, layout.scrollTop), maxTop()); };
		function commit() {
			padding = Math.max(tailReservePx, latestTurnTailPx) + room;
			minHeight = tailQueueSlotPx;
			errorOffset = tailErrorOffsetPx;
			clamp();
		}
		const tick = () => Promise.resolve().then(commit);
		const docked = () => layout.bubbles.length ? layout.bubbles.reduce((a, b) => a + b, 0) + ${BUBBLE_GAP} * (layout.bubbles.length - 1) : 0;
		// .tail-controls: bottom: calc(24px - var(--transcript-tail-reserve)) under the zero-height spacer.
		const slotBottom = () => layout.proseEnd + padding - room - ${BOTTOM} - layout.scrollTop;
		const slotHeight = () => Math.max(minHeight, docked());
		const containerRef = {
			get clientHeight() { return layout.clientHeight; },
			get scrollHeight() { return layout.proseEnd + padding; },
			get scrollTop() { return layout.scrollTop; },
			set scrollTop(v) { layout.scrollTop = v; clamp(); },
			getBoundingClientRect: () => ({ top: 0, bottom: layout.clientHeight }),
			contains: () => true
		};
		const tailSpacerRef = { getBoundingClientRect: () => ({ top: layout.proseEnd - layout.scrollTop }) };
		const firstRow = { getBoundingClientRect: () => ({ top: slotBottom() - docked() }) };
		const tailControlsRef = {
			getBoundingClientRect: () => ({ top: slotBottom() - slotHeight(), bottom: slotBottom(), height: slotHeight(), width: layout.width ?? 358 }),
			querySelector: () => layout.bubbles.length ? { firstElementChild: firstRow } : null
		};
		const tailErrorRef = { getBoundingClientRect: () => {
			const shown = presentedTailError && layout.banner > 0 ? layout.banner : 0;
			const bottom = slotBottom() - errorOffset;
			return { top: bottom - shown, bottom, height: shown };
		} };
		// The column's padding is the tail reserve, and it ends the scroll content.
		const chatColumnRef = { getBoundingClientRect: () => ({ bottom: layout.proseEnd + padding - layout.scrollTop }) };
		const readScrollMetrics = () => ({ scrollTop: layout.scrollTop, scrollHeight: containerRef.scrollHeight, clientHeight: layout.clientHeight, revision: transcriptRevision });
		let transcriptRevision = 0;
		function setProgrammaticScrollTop(top) {
			containerRef.scrollTop = Math.max(0, top);
			lastKnownScrollTop = containerRef.scrollTop;
		}
		${code}
		listenForInput();
		const settle = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
		return {
			/** One store update: the pre-render effects, the DOM commit, then the observer. */
			async update(session, dom = () => {}) {
				cleanup?.();
				$activeSession = session;
				bannerError = session.error;
				lastKnownScrollTop = layout.scrollTop;
				cleanup = effects[0]();
				effects.slice(1).forEach(fn => fn());
				dom();
				commit();
				await Promise.resolve();
				onMutation();
				for (let i = 0; i < 6; i++) await Promise.resolve();
				commit();
			},
			/** Reply text grows in place (a streaming fold). */
			async grow(px) {
				layout.proseEnd += px;
				commit();
				await Promise.resolve();
				onMutation();
				for (let i = 0; i < 6; i++) await Promise.resolve();
				commit();
			},
			/** An animation frame and the microtasks before its paint. */
			async frame() {
				frames.splice(0).forEach(fn => fn());
				for (let i = 0; i < 8; i++) await Promise.resolve();
				commit();
			},
			async resize(height) {
				layout.clientHeight = height;
				clamp();
				onResize([{ contentRect: { height } }]);
				for (let i = 0; i < 6; i++) await Promise.resolve();
			},
			/** The pane grows; the browser reports any move it made with a scroll event, on either side of the resize report. */
			async grownTo(height, scrollFirst) {
				layout.clientHeight = height;
				clamp();
				const moved = () => { handleScroll(); frames.splice(0).forEach(fn => fn()); };
				if (scrollFirst) moved();
				onResize([{ contentRect: { height } }]);
				if (!scrollFirst) moved();
				for (let i = 0; i < 6; i++) await Promise.resolve();
			},
			/** The reader scrolls by px (negative: up), which sets following as handleScroll would. */
			scroll(px) {
				const was = shouldAutoScroll;
				layout.scrollTop += px; clamp(); lastKnownScrollTop = layout.scrollTop; shouldAutoScroll = px >= 0;
				if (!was && shouldAutoScroll) onFollow();
			},
			/** A scrollbar drag or keyboard scroll (PageUp, Home, End): only a scroll
			 * event, no wheel/touch intent, so handleScroll alone decides following.
			 * The browser reported the geometry before it (layout changes emit their own). */
			async drag(px) {
				const was = shouldAutoScroll;
				lastScrollMetrics = readScrollMetrics();
				layout.scrollTop += px; clamp();
				handleScroll();
				frames.splice(0).forEach(fn => fn());
				for (let i = 0; i < 8; i++) await Promise.resolve();
				if (!was && shouldAutoScroll) onFollow();
			},
			/** Real input events, as the document sees them. */
			press(button = 0) { listeners.pointerdown({ button, target: new Node(), pointerType: 'mouse', clientX: 100 }); },
			key(key, ctrlKey = false) { listeners.keydown({ key, ctrlKey, target: new Node() }); },
			/** The find bar closes, or the reader clicks back into the page. */
			pageFocused() { listeners['window:focus'](); },
			/** One scroll event px higher, right after a streamed delta was followed. */
			async stepUp(px) {
				followGrowthNow();
				layout.scrollTop -= px;
				handleScroll();
				await settle();
			},
			/** Content shrinks and clamps the view; the observer runs before the clamp's scroll event. */
			async shrink(px) {
				layout.proseEnd -= px;
				clamp();
				onMutation();
				await settle();
				commit();
				handleScroll();
				await settle();
			},
			/** The same, with the observer running again on the refilled reserve before the place is restored. */
			async shrinkSeenTwice(px) {
				layout.proseEnd -= px;
				clamp();
				onMutation();
				await Promise.resolve();
				onMutation();
				await settle();
				commit();
			},
			/** A tool run folds and the next words fill its room again, all before the
			 * observer runs: the view is up where the clamp left it, at the old height. */
			async foldAndRefill(px) {
				layout.proseEnd -= px;
				clamp();
				layout.proseEnd += px;
				onMutation();
				await settle();
				commit();
				handleScroll();
				await settle();
			},
			/** The same, first seen by the clamp's scroll event once our own scrolling is over. */
			async foldSeenByScroll(px) {
				layout.proseEnd -= px;
				clamp();
				layout.proseEnd += px;
				transcriptRevision++;
				handleScroll();
				await settle();
			},
			olderAbove(rows, load) { earlierShown = true; olderEdgeDistance = () => rows; pagingLead = () => 2400; loadOlderItems = load; },
			/** A jump the browser makes in one step (Tab, find in page), seen by the observer before its one scroll event. */
			async jumpTo(top) {
				layout.scrollTop = top;
				onMutation();
				handleScroll();
				await settle();
			},
			/** A click that takes the reader to a row above (revealInTranscript), in one step. */
			async revealUp(top) {
				listeners.readerjumpup?.({ target: new Node() });
				layout.scrollTop = top;
				handleScroll();
				await settle();
			},
			/** A card above the composer shortens the pane, and the row it changes reaches the observer first. */
			async shortenedTo(height) {
				layout.clientHeight = height;
				clamp();
				onMutation();
				await settle();
				onResize([{ contentRect: { height } }]);
				await settle();
				commit();
			},
			savedTop: () => scrollPositionCache.get('chat'),
			/** The banner's dismiss button. */
			dismiss() { dismissTailError(); },
			start(id) { startCurrentTurnAnchor(id, true); },
			async place() { await maintainCurrentTurnAnchor(true); commit(); },
			read: () => ({
				padding, reserve: tailReservePx, scrollTop: layout.scrollTop, slotTop: slotBottom() - slotHeight(),
				bubblesTop: slotBottom() - docked(), slotBottom: slotBottom(), replyEnd: layout.proseEnd - layout.scrollTop,
				banner: tailErrorRef.getBoundingClientRect(), errorOffset: tailErrorOffsetPx, minHeight,
				following: shouldAutoScroll, floor: followedViewportEnd
			})
		};
	}`)(scope) as {
		update(session: Session, dom?: () => void): Promise<void>;
		grow(px: number): Promise<void>;
		frame(): Promise<void>;
		resize(height: number): Promise<void>;
		grownTo(height: number, scrollFirst: boolean): Promise<void>;
		scroll(px: number): void;
		drag(px: number): Promise<void>;
		press(button?: number): void;
		key(key: string, ctrlKey?: boolean): void;
		pageFocused(): void;
		foldAndRefill(px: number): Promise<void>;
		foldSeenByScroll(px: number): Promise<void>;
		olderAbove(rows: number, load: () => void): void;
		stepUp(px: number): Promise<void>;
		shrink(px: number): Promise<void>;
		shrinkSeenTwice(px: number): Promise<void>;
		jumpTo(top: number): Promise<void>;
		revealUp(top: number): Promise<void>;
		shortenedTo(height: number): Promise<void>;
		savedTop(): number | undefined;
		dismiss(): void;
		start(id: string): void;
		place(): Promise<void>;
		read(): { padding: number; reserve: number; scrollTop: number; slotTop: number; bubblesTop: number; slotBottom: number;
			replyEnd: number; banner: { top: number; bottom: number; height: number }; errorOffset: number; minHeight: number;
			following: boolean; floor: number };
	};
}

const queued = (n: number) => Array.from({ length: n }, (_, i) => ({ id: `q${i}` }));
const turn = (messages: number, queue: number, error: string | null = null): Session => ({
	sessionId: 'chat', messages: Array(messages).fill({}), isStreaming: true, liveTurnId: 'live', error, queuedMessages: queued(queue)
});
/** The reserve docked bubbles alone need under a reply that already fills the view. */
const settledReserve = (bubbles: number[]) =>
	autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE + bubbles.reduce((a, b) => a + b, 0) + BUBBLE_GAP * (bubbles.length - 1)
	+ autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE + ROW_GAP;

/** A followed, anchored turn (its reply fills the view by default), four short prompts queued. */
async function streamingTurn(clientHeight = 600, reply = 1000) {
	const layout: Layout = { clientHeight, scrollTop: 0, proseEnd: 2000, anchorTop: 2000 - reply, bubbles: [80, 80, 80, 80], banner: 0 };
	const v = view(layout, true);
	await v.update(turn(4, 4));
	await v.place();
	await v.grow(10);
	return { layout, v };
}
/** The next queued prompt's row lands in the same commit its bubble leaves. */
const dequeue = (v: ReturnType<typeof view>, layout: Layout, messages: number, bubbles: number[]) =>
	v.update(turn(messages, bubbles.length), () => { layout.proseEnd += 60; layout.bubbles = bubbles; });

describe('a reader scrolling up while a reply streams', () => {
	type View = ReturnType<typeof view>;
	it.each<[string, (v: View) => void]>([
		// The press is well inside the content: an overlay scrollbar has no gutter.
		['scrollbar', v => v.press()],
		['middle-click autoscroll', v => v.press(1)],
		['scroll key', v => v.key('PageUp')]
	])('%s: one scroll event releases following and saves the place', async (_label, input) => {
		const { layout, v } = await streamingTurn();
		layout.proseEnd += 40;
		input(v);
		await v.stepUp(8);
		const { scrollTop } = v.read();
		expect(v.read().following).toBe(false);
		await v.frame();
		expect(v.savedTop()).toBe(scrollTop);
		// The next delta leaves the reader where they are.
		await v.grow(200);
		expect(v.read().scrollTop).toBe(scrollTop);
	});

	it('keeps following when no such input is in progress', async () => {
		const { layout, v } = await streamingTurn();
		layout.proseEnd += 40;
		await v.stepUp(8);
		expect(v.read().following).toBe(true);
	});

	/** A short followed turn with its prompt at the top, and both scroll baselines taken there. */
	async function shortAnchoredTurn() {
		const v = view({ clientHeight: 600, scrollTop: 984, proseEnd: 1400, anchorTop: 1000, bubbles: [], banner: 0 }, true);
		await v.update(turn(4, 0));
		await v.place();
		await v.drag(0);
		await v.frame();
		await v.frame();
		expect(v.read()).toMatchObject({ scrollTop: 984, following: true });
		return v;
	}

	it('keeps the prompt at the top over a phone\'s safe area at the bottom of a short turn', async () => {
		// 34px under the reserve: each pass used to owe it again, so the bottom,
		// where a follower is scrolled to, went 34px further into blank space.
		const v = view({ clientHeight: 600, scrollTop: 984, proseEnd: 1100, anchorTop: 1000, bubbles: [], banner: 0, room: 34 }, false);
		await v.update(turn(4, 0));
		await v.drag(99999);
		for (let i = 0; i < 6; i++) {
			await v.frame();
			await v.update(turn(5 + i, 0));
			await v.grow(20);
			await v.frame();
			await v.drag(99999);
			expect(v.read()).toMatchObject({ scrollTop: 984, following: true });
		}
	});

	it('does not take a clamp under an anchored prompt for the reader', async () => {
		const v = await shortAnchoredTurn();
		await v.shrinkSeenTwice(80);
		expect(v.read()).toMatchObject({ scrollTop: 984, following: true });
	});

	it.each<[string, (v: View) => void]>([
		['a button is held', v => v.press()],
		['the find bar is open', v => v.key('f', true)]
	])('does not take that clamp for the reader while %s', async (_label, input) => {
		const v = await shortAnchoredTurn();
		input(v);
		await v.shrinkSeenTwice(80);
		expect(v.read()).toMatchObject({ scrollTop: 984, following: true });
		// Their own move up afterwards still counts.
		await v.jumpTo(300);
		expect(v.read()).toMatchObject({ scrollTop: 300, following: false });
	});

	it.each<[string, (v: View) => void]>([
		['Tab', v => v.key('Tab')],
		['find in page', v => v.key('f', true)]
	])('keeps and saves a jump up by %s that the observer sees before its scroll event', async (_label, input) => {
		const v = await shortAnchoredTurn();
		input(v);
		await v.jumpTo(300);
		await v.frame();
		expect(v.read()).toMatchObject({ scrollTop: 300, following: false });
		expect(v.savedTop()).toBe(300);
	});

	it('keeps and saves a jump up that a click makes in one step', async () => {
		const v = await shortAnchoredTurn();
		await v.revealUp(300);
		await v.frame();
		expect(v.read()).toMatchObject({ scrollTop: 300, following: false });
		expect(v.savedTop()).toBe(300);
	});

	it('cuts the room below to a shorter pane whose row changed first', async () => {
		const v = view({ clientHeight: 800, scrollTop: 928, proseEnd: 1200, anchorTop: 944, bubbles: [], banner: 0 }, false);
		await v.update(turn(4, 0));
		await v.drag(99999);
		await v.update(turn(5, 0));
		expect(v.read()).toMatchObject({ scrollTop: 928, floor: 1728, following: true });
		await v.shortenedTo(500);
		expect(v.read()).toMatchObject({ scrollTop: 928, floor: 1428, following: true });
	});

	it('cuts the room below to a pane that grew without moving the view, then went back', async () => {
		const v = view({ clientHeight: 500, scrollTop: 0, proseEnd: 320, anchorTop: 16, bubbles: [], banner: 0 }, true);
		await v.update(turn(1, 0));
		await v.drag(0);
		await v.resize(900);
		await v.frame();
		await v.update({ ...turn(1, 0), isStreaming: false, liveTurnId: null });
		expect(v.read()).toMatchObject({ scrollTop: 0, floor: 900, following: true });
		await v.shortenedTo(500);
		expect(v.read()).toMatchObject({ scrollTop: 0, floor: 500, following: true });
	});

	it('keeps a jump up without any input once the turn has ended', async () => {
		const v = await shortAnchoredTurn();
		// The end of the turn moves nothing, so no scroll event reports the new layout.
		await v.update({ ...turn(4, 0), isStreaming: false, liveTurnId: null });
		await v.jumpTo(300);
		await v.frame();
		expect(v.read()).toMatchObject({ scrollTop: 300, following: false });
	});

	/** A long reply followed at its end, both scroll baselines taken there and our own scrolling over. */
	async function longFollowedTurn() {
		const v = view({ clientHeight: 600, scrollTop: 0, proseEnd: 4000, anchorTop: 100, bubbles: [], banner: 0 }, false);
		await v.update(turn(4, 0));
		await v.drag(99999);
		for (let i = 0; i < 3; i++) await v.frame();
		expect(v.read()).toMatchObject({ scrollTop: 3424, following: true });
		return v;
	}

	it('keeps following when a run folds and new words bring the height back', async () => {
		const v = await longFollowedTurn();
		await v.foldAndRefill(244);
		for (let i = 0; i < 3; i++) await v.frame();
		expect(v.read()).toMatchObject({ scrollTop: 3424, following: true });
	});

	it('keeps following when the scroll event is the first to see that fold', async () => {
		const v = await longFollowedTurn();
		await v.foldSeenByScroll(244);
		for (let i = 0; i < 3; i++) await v.frame();
		expect(v.read().following).toBe(true);
	});

	it('does not load older rows for a follower the layout moved up, only for a reader', async () => {
		const v = await longFollowedTurn();
		let loads = 0;
		v.olderAbove(1000, () => { loads++; });
		await v.foldSeenByScroll(244);
		for (let i = 0; i < 3; i++) await v.frame();
		expect(loads).toBe(0);
		await v.drag(-300);
		expect(loads).toBe(1);
	});

	it('ends find in page once the page has the keyboard again', async () => {
		const v = await longFollowedTurn();
		v.key('f', true);
		v.pageFocused();
		await v.foldAndRefill(244);
		for (let i = 0; i < 3; i++) await v.frame();
		expect(v.read().following).toBe(true);
	});

	it('does not take a fold that clamps the view for the reader, even while a button is held', async () => {
		// The reserve grows back under the clamp before its scroll event arrives.
		const layout: Layout = { clientHeight: 600, scrollTop: 984, proseEnd: 1400, anchorTop: 1000, bubbles: [], banner: 0 };
		const v = view(layout, false);
		await v.update(turn(4, 0));
		await v.grow(0);
		layout.scrollTop = 984;
		await v.grow(0);
		expect(v.read()).toMatchObject({ scrollTop: 984, padding: 184, following: true });
		// Both scroll baselines hold the place before the fold.
		await v.drag(0);
		await v.frame();
		v.press(1);
		await v.shrink(100);
		await v.frame();
		expect(v.read().following).toBe(true);
	});
});

describe('queue handoff hold geometry', () => {
	it('gives each dequeue its freed blank back on the pass that measures it, with the slot still', async () => {
		const { layout, v } = await streamingTurn();
		const { slotTop, slotBottom } = v.read();
		await dequeue(v, layout, 5, [80, 80]);
		// The handoff paint keeps the slot and the reserve it was painted with.
		expect(v.read()).toMatchObject({ slotTop, slotBottom, padding: settledReserve([80, 80, 80, 80]) });
		// No reply growth needed: the pass after that paint gives the blank back.
		await v.frame(); await v.frame();
		expect(v.read()).toMatchObject({ slotTop, slotBottom, padding: settledReserve([80, 80]) });
		expect(v.read().replyEnd).toBe(layout.clientHeight - settledReserve([80, 80]));
		// A second dequeue under the same hold frees its bubble at once.
		await dequeue(v, layout, 6, [80]);
		expect(v.read()).toMatchObject({ slotTop, slotBottom, padding: settledReserve([80]) });
		await v.grow(100);
		expect(v.read()).toMatchObject({ slotTop, slotBottom, padding: settledReserve([80]) });
		expect(v.read().replyEnd).toBe(layout.clientHeight - settledReserve([80]));
	});

	it('sizes the reserve for a height-only resize from the docked bubbles, as if never held', async () => {
		// A short reply: the prompt's own room, not the queue, sizes the reserve.
		const held = await streamingTurn(560, 100);
		await dequeue(held.v, held.layout, 5, [80]);
		await held.v.frame(); await held.v.frame();
		const fresh = { layout: { ...held.layout, scrollTop: 0, bubbles: [80] } as Layout, v: null as unknown as ReturnType<typeof view> };
		fresh.v = view(fresh.layout, true);
		await fresh.v.update(turn(5, 1));
		await fresh.v.place();
		await fresh.v.grow(0);
		// The keyboard opens: only the container's height changes.
		await held.v.resize(300); await held.v.frame(); await held.v.frame();
		await fresh.v.resize(300); await fresh.v.frame(); await fresh.v.frame();
		expect(held.v.read().padding).toBe(fresh.v.read().padding);
		expect(held.v.read().replyEnd).toBe(fresh.v.read().replyEnd);
		expect(held.v.read().bubblesTop).toBe(fresh.v.read().bubblesTop);
	});

	it.each([
		['the reader scrolled up', true, async (v: ReturnType<typeof view>) => v.scroll(-300)],
		['Stop is pending', false, async (v: ReturnType<typeof view>) => v.update({ ...turn(5, 1), stopRequestedTurnId: 'live' })]
	])('keeps the held blank where %s, then gives it back once followed again', async (_name, scrolledUp, change) => {
		const { layout, v } = await streamingTurn();
		await dequeue(v, layout, 5, [80]);
		await change(v);
		const before = v.read();
		await v.frame(); await v.frame();
		await v.grow(20);
		// No reserve clamp moves the reader: the padding stays, and so does a scrolled-up reader.
		expect(v.read().padding).toBe(settledReserve([80, 80, 80, 80]));
		if (scrolledUp) expect(v.read().scrollTop).toBe(before.scrollTop);
		await v.update(turn(5, 1));
		v.scroll(0);
		await v.grow(20);
		expect(v.read().padding).toBe(settledReserve([80]));
	});

	describe('an error after the hold gave its blank back (390x400)', () => {
		async function givenBack() {
			const { layout, v } = await streamingTurn(400);
			await dequeue(v, layout, 5, [80, 80]);
			await v.frame(); await v.frame();
			layout.banner = 60;
			return { layout, v };
		}

		it('raises the banner just above the docked bubbles, on screen', async () => {
			const { v } = await givenBack();
			await v.update(turn(5, 2, 'CLI error'));
			const { banner, bubblesTop } = v.read();
			expect(banner.bottom).toBe(bubblesTop - ROW_GAP);
			expect(banner.top).toBeGreaterThanOrEqual(0);
		});

		it('reserves only the docked bubbles while the banner steps aside for its Error row', async () => {
			const { layout, v } = await givenBack();
			layout.banner = 0;
			await v.update(turn(5, 2, 'CLI error'));
			await v.grow(20);
			expect(v.read().padding).toBe(settledReserve([80, 80]));
			expect(v.read().replyEnd).toBe(layout.clientHeight - settledReserve([80, 80]));
		});

		describe('giving back a narrow column\'s excess lift', () => {
			/** An error over two queued bubbles that a narrower column wraps taller than the pane shows under the banner. */
			async function narrowLift(anchored: boolean) {
				const layout: Layout = { clientHeight: 400, scrollTop: 0, proseEnd: 2000, anchorTop: 1000, bubbles: [80, 80], banner: 60 };
				const v = view(layout, anchored);
				await v.update(turn(4, 2));
				if (anchored) await v.place();
				await v.grow(10);
				await v.update(turn(4, 2, 'CLI error'));
				Object.assign(layout, { width: 298, bubbles: [180, 180] });
				await v.resize(400); await v.frame();
				// At the scroll bottom, where a passive follow pins the reader (pinBelowCurrentReserve).
				v.scroll(layout.proseEnd);
				return { layout, v, lifted: v.read() };
			}
			/** A queued prompt is withdrawn: its bubble leaves and no transcript row comes. */
			const withdraw = (v: ReturnType<typeof view>, layout: Layout, bubbles: number[]) =>
				v.update(turn(4, bubbles.length, 'CLI error'), () => { layout.bubbles = bubbles; });
			const bannerReserve = (offset: number) => offset + 60 + ROW_GAP + 2 * autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE;

			/** A settled error over one queued bubble, its banner shown or stepped aside for its Error row. */
			async function settledError(anchored: boolean, banner: number, bubbles = [80]) {
				const layout: Layout = { clientHeight: 400, scrollTop: 0, proseEnd: 2000, anchorTop: 1000, bubbles, banner };
				const v = view(layout, anchored);
				await v.update(turn(4, bubbles.length));
				if (anchored) await v.place();
				await v.grow(10);
				await v.update(turn(4, bubbles.length, 'CLI error'));
				await v.frame(); await v.grow(0);
				v.scroll(layout.proseEnd);
				return { layout, v };
			}

			it.each([
				['an inline Error row, passive follow', false, 0], ['an inline Error row, active anchor', true, 0],
				['the banner shown, passive follow', false, 60], ['the banner shown, active anchor', true, 60]
			])('keeps a scrolled-up reader still when the last bubble is withdrawn under %s (S18)', async (_name, anchored, banner) => {
				const { layout, v } = await settledError(anchored, banner);
				v.scroll(-48);
				const away = v.read();
				await withdraw(v, layout, []);
				for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
				expect(v.read()).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd });
				expect(v.read().padding).toBeGreaterThanOrEqual(away.padding - 48);
				// Following again re-measures to the reserve and lift of a reader who never
				// left; one the withdrawal already brought to the bottom is not moved for it.
				v.scroll(layout.proseEnd);
				const resumed = v.read().scrollTop;
				await v.grow(0); await v.frame(); await v.grow(0);
				const stayed = await settledError(anchored, banner);
				await withdraw(stayed.v, stayed.layout, []);
				for (let i = 0; i < 3; i++) { await stayed.v.frame(); await stayed.v.grow(0); }
				expect(v.read()).toMatchObject({ padding: stayed.v.read().padding, errorOffset: stayed.v.read().errorOffset, scrollTop: resumed });
				expect(resumed).toBeGreaterThanOrEqual(stayed.v.read().scrollTop - 48);
			});

			/** The column narrows (the two bubbles wrap taller), then widens back. */
			async function narrowThenWiden(v: ReturnType<typeof view>, layout: Layout) {
				const steps: ReturnType<typeof v.read>[] = [];
				for (const [width, bubbles] of [[298, [180, 180]], [358, [80, 80]]] as const) {
					Object.assign(layout, { width, bubbles: [...bubbles] });
					await v.resize(400); await v.frame(); await v.grow(0);
					steps.push(v.read());
				}
				return steps;
			}

			// Scrolling up cancels an active anchor (handleScroll), so a detached reader is a passive one.
			it('gives a reader far above the queue back the reserve a narrow→wide resize grew, under an inline Error row (S19)', async () => {
				const { layout, v } = await settledError(false, 0, [80, 80]);
				v.scroll(-600);
				const away = v.read();
				const [narrow, wide] = await narrowThenWiden(v, layout);
				expect(narrow).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd });
				expect(narrow.padding).toBeGreaterThan(away.padding);
				expect(wide).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd, padding: away.padding });
			});

			// The last bubble takes the controls' gap and breathing room with it: the
			// applied reserve falls by more than the bubble. Room between the two is the
			// boundary a share-sized hold missed.
			it('spends no more than the room below a reader when the last bubble goes, under an inline Error row (S20)', async () => {
				const { layout, v } = await settledError(false, 0, [80]);
				const room = 90;
				v.scroll(-room);
				const away = v.read();
				expect(away.padding - autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE).toBeGreaterThan(room);
				await withdraw(v, layout, []);
				for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
				expect(v.read()).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd, padding: away.padding - room });
				// Following again applies what a reader who never left has.
				v.scroll(layout.proseEnd);
				for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
				const stayed = await settledError(false, 0, [80]);
				await withdraw(stayed.v, stayed.layout, []);
				for (let i = 0; i < 3; i++) { await stayed.v.frame(); await stayed.v.grow(0); }
				expect(v.read().padding).toBe(stayed.v.read().padding);
			});

			// A long turn pages its own prompt out (#1747): the passive pass has no
			// prompt-first room to compute, but a reader who is not following still
			// keeps their place.
			it('spends no more than the room below a reader when the last bubble goes with the prompt paged out (S21)', async () => {
				const { layout, v } = await settledError(false, 0, [80]);
				layout.unmounted = true;
				await v.grow(0);
				const room = 90;
				v.scroll(-room);
				const away = v.read();
				expect(away.padding - autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE).toBeGreaterThan(room);
				await withdraw(v, layout, []);
				for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
				expect(v.read()).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd, padding: away.padding - room });
				// A follower gets the no-prompt room, as before: what a reader who never left has.
				v.scroll(layout.proseEnd);
				for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
				const stayed = await settledError(false, 0, [80]);
				stayed.layout.unmounted = true;
				await withdraw(stayed.v, stayed.layout, []);
				for (let i = 0; i < 3; i++) { await stayed.v.frame(); await stayed.v.grow(0); }
				expect(v.read().padding).toBe(stayed.v.read().padding);
			});

			// Dismissing the banner leaves no tail control to ask for a reserve pass,
			// and a settled reply changes nothing else: following again must.
			it('gives back the reserve a dismissed banner left once the reader follows again (S22)', async () => {
				const { layout, v } = await settledError(false, 60, []);
				v.scroll(-40);
				const away = v.read();
				v.dismiss();
				await v.update(turn(4, 0));
				for (let i = 0; i < 3; i++) await v.frame();
				expect(v.read()).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd });
				expect(v.read().padding).toBeGreaterThan(autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE);
				// Up a little, then back down to the physical bottom: no layout change in between.
				v.scroll(-30);
				v.scroll(layout.proseEnd);
				for (let i = 0; i < 3; i++) await v.frame();
				const followed = v.read();
				expect(followed.padding).toBe(autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE);
				expect(followed.scrollTop).toBe(layout.proseEnd + followed.padding - layout.clientHeight);
			});

			it('keeps the detached reserve through zero geometry, and drops it on a session switch (S18)', async () => {
				const { layout, v } = await settledError(false, 0);
				v.scroll(-48);
				const away = v.read();
				await withdraw(v, layout, []);
				await v.resize(0); await v.frame(); await v.grow(0);
				await v.resize(400); await v.frame(); await v.grow(0);
				expect(v.read()).toMatchObject({ scrollTop: away.scrollTop, replyEnd: away.replyEnd });
				// Another chat, no queue and no error: nothing of the old slot is kept. The
				// switch opens it at the bottom, following (the session-switch effect).
				await v.update({ ...turn(4, 0), sessionId: 'other' });
				v.scroll(0);
				for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
				expect(v.read().padding).toBe(autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE);
			});

			it.each([['an active anchor', true], ['a passive follow', false]])(
				'releases the followed floor with the lift when the queue drains by withdrawal, under %s (S16)', async (_name, anchored) => {
					const { layout, v, lifted } = await narrowLift(anchored);
					await withdraw(v, layout, [180]);
					await withdraw(v, layout, []);
					for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
					const drained = v.read();
					expect(drained.errorOffset).toBeLessThan(lifted.errorOffset);
					// The reserve holds the banner and no blank beyond: the floor gave the same amount back.
					expect(drained.padding).toBe(bannerReserve(drained.errorOffset));
					expect(drained.scrollTop).toBe(layout.proseEnd + drained.padding - layout.clientHeight);
					expect(drained.banner.top).toBeGreaterThanOrEqual(0);
					expect(drained.banner.bottom).toBeLessThanOrEqual(layout.clientHeight);
				});
		});
	});
});

// The phone's question card folds to its header and opens again above the
// composer, so the pane grows and shrinks by the card's height.
describe('a phone prompt card that folds and opens', () => {
	const TALL = 564, SHORT = 187;
	async function settle(v: ReturnType<typeof view>) {
		for (let i = 0; i < 3; i++) { await v.frame(); await v.grow(0); }
	}

	it('keeps the end of the transcript in view for a reader at the end', async () => {
		const layout: Layout = { clientHeight: TALL, scrollTop: 0, proseEnd: 1149, anchorTop: 906, bubbles: [], banner: 0 };
		const v = view(layout, false, true);
		// At the scroll bottom, where a passive follow pins the reader (pinBelowCurrentReserve).
		const pinned = async (height: number) => {
			await v.resize(height);
			await settle(v);
			v.scroll(layout.proseEnd);
		};
		await v.update(turn(2, 0));
		await pinned(TALL);
		for (let i = 0; i < 3; i++) {
			// A row lands while the pane is tall: the follower is owed the whole view, blank room included.
			await v.update(turn(3 + i, 0));
			await pinned(SHORT);
			// The last line, with only its usual breathing room below.
			expect(v.read().replyEnd).toBe(SHORT - autoScroll.MIN_TRANSCRIPT_TAIL_RESERVE);
			await pinned(TALL);
		}
	});

	it.each([['before', true], ['after', false]])('gives a reader further up their place back, unless they moved meanwhile (scroll event %s the resize)', async (_name, scrollFirst) => {
		const layout: Layout = { clientHeight: SHORT, scrollTop: 0, proseEnd: 1149, anchorTop: 200, bubbles: [], banner: 0 };
		const v = view(layout, false, true);
		await v.update(turn(2, 0));
		await v.resize(SHORT);
		await settle(v);
		await v.drag(-200);
		const place = v.read().scrollTop;
		await v.grownTo(TALL, scrollFirst);
		await settle(v);
		expect(v.read().scrollTop).toBeLessThan(place);
		await v.resize(SHORT);
		await settle(v);
		expect(v.read().scrollTop).toBe(place);

		await v.grownTo(TALL, scrollFirst);
		await settle(v);
		await v.drag(-100);
		const moved = v.read().scrollTop;
		await v.resize(SHORT);
		await settle(v);
		expect(v.read().scrollTop).toBe(moved);
	});
});
