/**
 * Windowed transcript mounting — scheduling and geometry helpers.
 *
 * Why (PERFORMANCE_REVIEW §3.2 R4): MessageArea used to mount EVERY display
 * item. `content-visibility: auto` skips paint and layout for off-screen rows,
 * but component creation, markdown parsing, DOMPurify sanitising and Shiki
 * tokenisation all still run at mount — so opening a 500-message session paid
 * hundreds of parse passes before first paint.
 *
 * `createTranscriptWindow` mounts a bounded slice and shifts it on explicit
 * scroll/search/turn navigation. It never schedules idle growth. The caller
 * preserves a keyed DOM anchor across shifts, including eviction at either edge.
 *
 * Legacy progressive-window helpers remain below for compatibility; unlike the
 * bounded controller they only limit initial mounting, not eventual DOM size.
 */

/** A bounded, half-open slice. Capture a keyed DOM anchor before moving it and
 * restore that anchor after rendering; bottom-distance compensation is not safe
 * when a shift also unmounts rows at the opposite edge. */
export interface TranscriptRange { readonly start: number; readonly end: number }

/** Whether a jump to `index` can scroll to what is mounted. The target alone is
 * not enough: the reader came for the reply after it, and a prompt that ends
 * the mounted slice (its reply is over the content budget) would be shown bare
 * above "Show newer messages". */
export function jumpTargetMounted(range: TranscriptRange, index: number, count: number): boolean {
	return index >= range.start && index < count && Math.min(count, index + 2) <= range.end;
}

/** Read the actual native selection before a range shift, including reverse
 * selections and endpoints outside the list. Resolve row keys against the
 * current model: a prepend must not pin the old numerical indices. */
export function selectedRowRange(
	root: HTMLElement | null | undefined,
	selector: string,
	indexOf: (row: HTMLElement) => number
): TranscriptRange | null {
	const selection = root?.ownerDocument.getSelection();
	if (!root || !selection || selection.isCollapsed || !selection.rangeCount) return null;
	const selected = selection.getRangeAt(0);
	let start = Infinity, end = -1;
	for (const row of root.querySelectorAll<HTMLElement>(selector)) {
		if (!selected.intersectsNode(row)) continue;
		const index = indexOf(row);
		if (index < 0) continue;
		start = Math.min(start, index);
		end = Math.max(end, index + 1);
	}
	return end < 0 ? null : { start, end };
}

/** Prefer the row covering most of the clipped viewport, not a short prompt
 * crossing its top edge. When visible rows cannot jointly fit, this lets the
 * controller keep the dominant reply as the permitted oversize singleton.
 * Called lazily on repricing, never on every scroll frame/token. */
export function dominantReadingIndex<T extends { getBoundingClientRect(): { top: number; bottom: number } }>(
	rows: Iterable<T>, viewport: { top: number; bottom: number }, indexOf: (row: T) => number
): number | null {
	let reading: number | null = null, largest = 0;
	for (const row of rows) {
		const box = row.getBoundingClientRect();
		const visible = Math.min(box.bottom, viewport.bottom) - Math.max(box.top, viewport.top);
		if (visible <= largest) continue;
		const index = indexOf(row);
		if (index < 0) continue;
		reading = index;
		largest = visible;
	}
	return reading;
}

/** The rows on screen and a viewport either side of it: what paging in either
 *  direction must leave alone. Null when none can be seen. */
export function rowsAround<T extends { getBoundingClientRect(): { top: number; bottom: number } }>(
	rows: Iterable<T>, viewport: { top: number; bottom: number }, indexOf: (row: T) => number
): TranscriptRange | null {
	const margin = viewport.bottom - viewport.top;
	if (margin <= 0) return null;
	let start = Infinity, end = -1;
	for (const row of rows) {
		const box = row.getBoundingClientRect();
		if (box.bottom <= viewport.top - margin || box.top >= viewport.bottom + margin) continue;
		const index = indexOf(row);
		if (index < 0) continue;
		start = Math.min(start, index);
		end = Math.max(end, index + 1);
	}
	return end < 0 ? null : { start, end };
}

/** How far from the end of the mounted rows the next ones are mounted. A fling
 *  covers a few thousand pixels while a phone builds one long reply; it must
 *  not run into the edge before they are in. */
export function pagingLead(viewportHeight: number): number {
	return Math.max(2400, viewportHeight * 3);
}

/** Hard limit for outer items; nested row windows need their own bound. */
export const TRANSCRIPT_WINDOW_CAP = 120;
/** Approximate nested markup work, in addition to the outer-row cap. A single
 * oversize message is shown in full, on its own: history is never truncated. */
export const TRANSCRIPT_CONTENT_BUDGET = 12_000;

import type { ChatMessage } from '$lib/stores/types';
import type { DisplayItem } from '$lib/utils/work-log';
const contentCosts = new WeakMap<DisplayItem, number>();
function messageCost(message: ChatMessage): number {
	const content = message.content ?? '';
	// Fences/tables expand into many elements (especially syntax-token spans).
	// Plain prose is cheap. No parse, sanitize or DOM creation is needed to pick
	// the window; the item identity memo makes warm navigation a constant read.
	const rich = /```|~~~|\|[^\n]+\|/.test(content);
	return 64 + Math.ceil(content.length / (rich ? 4 : 80));
}
export function transcriptItemCost(item: DisplayItem): number {
	const hit = contentCosts.get(item);
	if (hit !== undefined) return hit;
	const cost = item.kind === 'message' ? messageCost(item.message)
		: item.kind === 'system_group' ? item.messages.reduce((sum, message) => sum + messageCost(message), 32)
		: item.sequence.reduce((sum, entry) => sum +
			((item.mode === 'settled' ? !entry.hiddenWhenCollapsed : !entry.foldsInRun) ? messageCost(entry.message) : 0), 96);
	contentCosts.set(item, cost);
	return cost;
}

function rangeAt(start: number, count: number, cap: number, previous?: TranscriptRange): TranscriptRange {
	if (!Number.isInteger(count) || count < 0 || !Number.isInteger(cap) || cap < 1) {
		throw new RangeError('Item count must be non-negative and cap must be positive integers');
	}
	start = Math.max(0, Math.min(Math.floor(start), Math.max(0, count - cap)));
	const end = Math.min(count, start + cap);
	return previous?.start === start && previous.end === end ? previous : { start, end };
}

/** Per-view range controller. No timers or idle expansion: only explicit
 * navigation moves into history. Apply the same controller to rows inside a
 * large group: an outer-item cap alone cannot bound nested mounted rows. */
export function createTranscriptWindow({ cap = TRANSCRIPT_WINDOW_CAP, step = 30, cost, budget = Infinity, getPinnedRange, getReadingIndex, getVisibleRange }: {
	cap?: number; step?: number; cost?: (index: number) => number; budget?: number;
	/** Only currently mounted, selected rows may be pinned; never retained DOM trees. */
	getPinnedRange?: () => TranscriptRange | null;
	/** Resolve the dominant visible reading key when automatic repricing may evict it. */
	getReadingIndex?: () => number | null;
	/** The mounted rows the reader can see (`rowsAround`), which paging keeps. */
	getVisibleRange?: () => TranscriptRange | null
} = {}) {
	if (!Number.isInteger(cap) || cap < 1 || !Number.isInteger(step) || step < 1 || !(budget > 0)) {
		throw new RangeError('Transcript cap, step and content budget must be positive');
	}
	step = Math.min(step, Math.max(1, cap - 1));
	let count = 0;
	let range: TranscriptRange = { start: 0, end: 0 };
	let followsTail = true;
	let hidden = false;
	let streaming = false;
	const weighted = !!cost && Number.isFinite(budget);
	const charge = (index: number) => Math.max(1, cost?.(index) ?? 1);
	let selectionLimited = false;
	/** A range the reader asked for that is over the budget: a jump's target and
	 * the long reply after it (windowAround), or the next row beside those on
	 * screen (page). Automatic repricing keeps it for as long as it is still the
	 * mounted range; navigating to any other range ends it. */
	let held: TranscriptRange | null = null;
	/** Where `prepend` left the first mounted row, and how many rows followed it.
	 * A chat that opened on its newest turns mounts fewer rows than the budget
	 * allows. Following its end must not fill up with rows above the reader:
	 * they would push down everything on screen. */
	let front: { start: number; rows: number } | null = null;
	function commit(start: number, end: number, readingIndex?: number | null): TranscriptRange {
		selectionLimited = false;
		// Nothing to pin when every row is mounted. Do not ask: reading the native
		// selection forces a layout, and a nested list asks in the commit that
		// evicts the transcript's oldest rows, before their gap is there to hold
		// the scroll position.
		const selected = start === 0 && end === count ? null : getPinnedRange?.();
		let pinned = selected;
		// Explicit selection keeps its existing stronger budget priority. A soft
		// viewport key must not enlarge that span and admit unselected content.
		if (!selected && readingIndex != null && Number.isInteger(readingIndex) && readingIndex >= 0 && readingIndex < count) {
			pinned = { start: readingIndex, end: readingIndex + 1 };
		}
		if (count && pinned && pinned.end > pinned.start) {
			const first = Math.max(0, pinned.start), last = Math.min(count, pinned.end);
			const requestedStart = start, requestedEnd = end;
			// Protected selection/reading keys come only from already-mounted (<= cap) rows.
			// If a model rewrite moves those keys further apart, freeze navigation
			// rather than admitting an unbounded new range.
			if (last - first > cap) { selectionLimited = !!selected; return range; }
			start = Math.min(start, first);
			end = Math.max(end, last);
			const older = requestedStart < range.start;
			const trim = () => {
				if (older && end > last) return --end;
				if (start < first) return start++;
				if (end > last) return --end;
				return null;
			};
			while (end - start > cap && trim() !== null) { /* retain the selected span */ }
			if (weighted) {
				let used = 0;
				for (let i = start; i < end; i++) used += charge(i);
				while (used > budget) {
					const removed = trim();
					if (removed === null) break;
					used -= charge(removed);
				}
				// Never truncate a protected body/selection that itself exceeds the
				// budget; keep that span without admitting further unprotected rows.
			}
			selectionLimited = !!selected && (start !== requestedStart || end !== requestedEnd);
		}
		if (range.start !== start || range.end !== end) range = { start, end };
		return range;
	}
	function startingRange(start: number): TranscriptRange {
		if (!weighted) return rangeAt(start, count, cap, range);
		start = Math.max(0, Math.min(Math.floor(start), Math.max(0, count - 1)));
		let end = start, used = 0;
		while (end < count && end - start < cap) {
			const next = charge(end);
			if (end > start && used + next > budget) break;
			used += next; end++;
		}
		return { start, end };
	}
	function endingRange(end: number): TranscriptRange {
		if (!weighted) return startingRange(end - cap);
		end = Math.max(0, Math.min(count, end));
		let start = end, used = 0;
		while (start > 0 && end - start < cap) {
			const next = charge(start - 1);
			if (start < end && used + next > budget) break;
			used += next; start--;
		}
		return { start, end };
	}
	function move(start: number): TranscriptRange {
		held = front = null;
		const next = startingRange(start);
		return commit(next.start, next.end);
	}
	function followEnd(): TranscriptRange {
		held = null;
		// A rewind can take most of those rows: then the tail needs older ones.
		if (front && (count - front.start) * 2 < front.rows) front = null;
		const next = endingRange(count);
		return commit(Math.max(next.start, front?.start ?? 0), next.end);
	}
	function reprice(checkReadingKey = false): TranscriptRange {
		// The reader asked for these rows, and the usual forward fill has no room
		// for them: repricing would drop one again at the next turn boundary of a
		// chat that is still running. They are held only while they are still the
		// mounted range and still over the budget: the same indices in another
		// chat, or a reply that has since shrunk, are priced the normal way.
		if (held) {
			let used = 0;
			for (let i = range.start; i < Math.min(range.end, count); i++) used += charge(i);
			if (range === held && range.end <= count && used > budget) return range;
			held = null;
		}
		const next = startingRange(range.start);
		// Most streaming updates keep the entire mounted slice. Do not
		// force a DOM/layout read on each token just to rediscover that fact.
		const retainsMounted = next.start <= range.start && next.end >= Math.min(count, range.end);
		if (!weighted || !count || (!checkReadingKey && retainsMounted)) return commit(next.start, next.end);
		// No viewport (e.g. controller-only consumers): retain the old trailing row
		// rather than silently dropping a growing reply. The rendered caller names
		// its actual visible key, including its new index after a prepend.
		const reading = getReadingIndex?.() ?? Math.min(count, range.end) - 1;
		if (!Number.isInteger(reading) || reading < 0 || reading >= count) return commit(next.start, next.end);
		// Fill forward from the visible key, then backfill affordable neighbours.
		// Merely pinning it in the old-start candidate can preserve an offscreen
		// expensive prefix and still evict a visible reply immediately below it.
		const around = endingRange(startingRange(reading).end);
		return commit(around.start, around.end, reading);
	}
	const shift = () => weighted ? Math.min(step, Math.max(1, Math.floor((range.end - range.start) / 4))) : step;
	function toTail(): TranscriptRange { followsTail = true; front = null; return followEnd(); }
	/**
	 * Move the slice one step up or down. It always takes in at least one more
	 * row, and never drops one the reader can see: the far end gives way, and
	 * where that is not enough the slice goes over the budget for as long as
	 * those rows are on screen. A step that kept to the budget there left the
	 * reader at a dead end, or put other rows in place of the ones being read.
	 */
	function page(older: boolean): TranscriptRange {
		const previous = range;
		if (older ? previous.start <= 0 : previous.end >= count) return range;
		// A native selection has its own, stronger rule (commit).
		const seen = getPinnedRange?.() ? null : getVisibleRange?.();
		const keep = seen && seen.start < previous.end && seen.end > previous.start ? seen : null;
		let start = previous.start, end = previous.end;
		if (older) end = keep ? Math.min(end, keep.end) : start;
		else start = keep ? Math.max(start, keep.start) : end;
		let used = 0;
		for (let i = start; i < end; i++) used += charge(i);
		const fits = (index: number) => end - start < cap && used + charge(index) <= budget;
		let steps = shift();
		if (older) {
			do used += charge(--start); while (--steps > 0 && start > 0 && fits(start - 1));
			while (end < previous.end && fits(end)) used += charge(end++);
			// No room for the rows after them: use what is left for older ones.
			if (end < previous.end) while (start > 0 && fits(start - 1)) used += charge(--start);
		} else {
			do used += charge(end++); while (--steps > 0 && end < count && fits(end));
			while (start > previous.start && fits(start - 1)) used += charge(--start);
			if (start > previous.start) while (end < count && fits(end)) used += charge(end++);
		}
		if (keep && end - start > cap) return range;
		commit(start, end);
		if (range !== previous) {
			held = keep && used > budget ? range : null;
			if (older) front = null;
		}
		return range;
	}
	function extendOlder(): TranscriptRange { followsTail = false; return page(true); }
	return {
		cap,
		get visibleRange() { return range; },
		get selectionLimited() { return selectionLimited; },
		get followsTail() { return followsTail; },
		get isStreaming() { return streaming; },
		setItemCount(next: number, options: { followTail?: boolean; hidden?: boolean; newSession?: boolean } = {}): TranscriptRange {
			if (!Number.isInteger(next) || next < 0) throw new RangeError('Item count must be a non-negative integer');
			// Visibility and the current item vector form one transaction. Resuming
			// with the PREVIOUS count can charge rows removed by a session switch.
			const countChanged = count !== next;
			count = next;
			if (options.newSession) held = front = null;
			hidden = options.hidden ?? hidden;
			followsTail = options.followTail ?? followsTail;
			if (hidden && count >= range.end) return range;
			return followsTail ? followEnd() : reprice(countChanged);
		},
		/** `added` items arrived in FRONT of the ones here (a long chat's older
		 *  turns): keep exactly the same rows mounted, under their new indices. */
		prepend(added: number, next: number): TranscriptRange {
			count = next;
			range = { start: range.start + added, end: range.end + added };
			if (held) held = range;
			front = { start: range.start, rows: next - range.start };
			return range;
		},
		extendOlder,
		loadOlder: extendOlder,
		extendNewer(): TranscriptRange {
			page(false);
			followsTail = range.end === count;
			return range;
		},
		windowAround(index: number): TranscriptRange {
			if (!Number.isInteger(index) || index < 0 || index >= count) return range;
			followsTail = false;
			front = null;
			if (!weighted) return move(index - Math.floor(cap / 2));
			let start = index, end = index + 1, used = charge(index);
			// A jump lands on a prompt, and the reader came for what follows it.
			// When the reply alone is over the budget it would otherwise be left
			// out, and the view shows a bare prompt above "Show newer messages".
			// That reply is mounted on its own anyway once asked for, so admit the
			// one row after a target that fits, whatever it costs, before spending
			// the rest on neighbours. An oversize target still stands alone.
			const paired = used <= budget && end < count && cap > 1;
			if (paired) used += charge(end++);
			let left = true, right = true;
			while (end - start < cap && (left || right)) {
				if (left && start > 0 && used + charge(start - 1) <= budget) { used += charge(--start); }
				else left = false;
				if (end - start === cap) break;
				if (right && end < count && used + charge(end) <= budget) { used += charge(end++); }
				else right = false;
			}
			const committed = commit(start, end);
			held = paired && used > budget && committed.start === index && committed.end === index + 2 ? committed : null;
			return committed;
		},
		/** Saved scrollTop is relative to this exact bounded range, not cap/2. */
		restoreRange(saved: TranscriptRange): TranscriptRange {
			followsTail = false;
			const { start, end } = saved;
			if (start >= 0 && start < end && end <= count && end - start <= cap) {
				let used = 0;
				for (let i = start; i < end; i++) used += charge(i);
				// The reader had more than the budget here (`held`), and still has.
				if (used > budget) {
					front = null;
					commit(start, end);
					return (held = range);
				}
			}
			return move(start);
		},
		toTail,
		onStreamingChange(value: boolean): TranscriptRange { streaming = value; return range; },
		pauseWhenHidden(value: boolean): TranscriptRange {
			hidden = value;
			return hidden ? range : followsTail ? followEnd() : reprice(true);
		}
	};
}

/** Per-turn position relative to the reading line, as reported by the observer. */
export type TurnVisibility = 'above' | 'inside' | 'below';

/**
 * Translate observed turn visibility into the `turnTops` vector
 * `resolveCurrentTurnIndex()` consumes, so the rail keeps its exact semantics
 * (last turn whose top crossed the reading line) while costing O(1) per scroll
 * frame instead of a `getBoundingClientRect()` per turn.
 *
 * Turns with no observation are unmounted: anything before the mounted window is
 * older, hence above the reading line; anything after it has not been reached.
 */
export function turnTopsFromVisibility(
	turnIds: readonly string[],
	states: ReadonlyMap<string, TurnVisibility>,
	readingLine: number,
	isMounted: (turnId: string) => boolean
): number[] {
	return turnIds.map((id) => {
		const state = states.get(id);
		if (state === 'above') return -1;
		if (state === 'inside') return 0;
		if (state === 'below') return readingLine + 1;
		return isMounted(id) ? Number.POSITIVE_INFINITY : -1;
	});
}

/**
 * Classify one IntersectionObserver entry for a turn anchor.
 *
 * The observer's root is clipped to the band between the container top and the
 * reading line, so "intersecting" means the anchor is inside that band; anything
 * else is decided by comparing the anchor's top against the band's top — the
 * rect the callback already carries, so no extra layout read.
 */
export function classifyTurnEntry(
	isIntersecting: boolean,
	anchorTop: number,
	rootTop: number | null | undefined,
	previous: TurnVisibility | undefined
): TurnVisibility | undefined {
	if (isIntersecting) return 'inside';
	if (rootTop === null || rootTop === undefined) return previous;
	return anchorTop < rootTop ? 'above' : 'below';
}

/**
 * Correct anchors the observer skipped. It only reports an anchor when its band
 * membership changes, so a jump that carries an anchor from below the band to
 * above it (or back) within one frame reports nothing, and the stale state then
 * pins the rail to the wrong turn. An anchor just reported inside the band is
 * real geometry and anchors are in document order, so earlier turns cannot be
 * below the band and later turns cannot be above it. No layout is read.
 * `reportedIds` are the anchors in this observer batch; only those whose
 * resulting state is 'inside' count, because one batch can carry several
 * entries for the same anchor and the last one wins.
 */
export function settleSkippedTurns(
	turnIds: readonly string[],
	states: Map<string, TurnVisibility>,
	reportedIds: ReadonlySet<string>
): void {
	if (reportedIds.size === 0) return;
	let first = -1;
	let last = -1;
	turnIds.forEach((id, index) => {
		if (!reportedIds.has(id) || states.get(id) !== 'inside') return;
		if (first < 0) first = index;
		last = index;
	});
	if (first < 0) return;
	turnIds.forEach((id, index) => {
		const state = states.get(id);
		if (index < first && state === 'below') states.set(id, 'above');
		else if (index > last && state === 'above') states.set(id, 'below');
	});
}
