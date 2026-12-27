<script lang="ts">
	/**
	 * WorkLogGroup — the fold that hides a turn's routine steps.
	 *
	 * Two modes, both rendered as flat rows with no card chrome:
	 *  - live: the turn so far, cut into runs at its protected rows. Each earlier
	 *    run hides behind its own live label ("Read 3 files and ran 2 commands");
	 *    the protected row that ended it stays visible below, and the current run
	 *    folds each row as it completes, so only what is still running shows
	 *    under its label (transcript-organization spec §2).
	 *  - settled: the whole run — tool rows plus the turn's non-final commentary
	 *    — hides behind one "Worked for {duration}" row.
	 *
	 * Live and settled render the SAME keyed row list, so when the turn settles
	 * only `mode` flips: every row that stays on screen keeps its component, and
	 * with it any tool, thinking or worker card the reader expanded (spec §6). A
	 * small cache of recently touched rows stays mounted while a fold hides it.
	 * Both visible and retained rows share a bounded slice: very old card-local
	 * expansion state may be released, while turn/run folds persist separately.
	 *
	 * Open/closed folds live in the fold-state store, keyed by `foldKey`, so they
	 * survive a remount, a session switch and a reload. Without a key (tests,
	 * legacy callers) the group keeps them locally.
	 *
	 * An open fold repeats its fold row as the group's header (spec §7): it sticks
	 * to the top of the transcript while the group is on screen, and clicking it
	 * collapses the group, the same as "Show fewer log entries" at the bottom.
	 *
	 * The rows themselves are rendered by the caller through the `row` snippet,
	 * so this component owns the fold and nothing else; MessageArea keeps the one
	 * dispatch table that decides which component a message becomes.
	 */
	import { tick, untrack, type Snippet } from 'svelte';
	import type { Action } from 'svelte/action';
	import { isNavigableUserTurn, turnAnchorId } from '$lib/utils/transcript-navigation';
	import type { ChatMessage } from '$lib/stores/types';
	import MediaGallery from './MediaGallery.svelte';
	import BoundedTranscriptRows from './BoundedTranscriptRows.svelte';
	import { DISCLOSURE_CLOSED } from './reader-disclosure';
	import { trackRunHeader } from './run-header-placement';
	import { play, settled } from '$lib/motion/move';
	import { reducedMotion } from '$lib/motion/spring';
	import type { GalleryMedia } from '$lib/utils/media-gallery';
	import { isTaskWake, type WorkLogEntry, type WorkLogRun, type WorkLogSequenceEntry } from '$lib/utils/work-log';
	import { foldState, type FoldState } from '$lib/stores/session/fold-state';
	import { openRunKeys, parseRange, rangeId, rangesOver, reconcileRanges, type RunSpan } from './run-fold-ranges';

	interface Props {
		mode: 'live' | 'settled';
		/** Rows behind the fold. */
		folded: WorkLogEntry[];
		/** Rows always visible (live mode's newest row). */
		tail: WorkLogEntry[];
		/** Ordered turn; protected/final rows stay visible while collapsed. */
		sequence?: WorkLogSequenceEntry[];
		/** Live turn: the earlier runs, each folded on its own. */
		runs?: WorkLogRun[];
		/** Fold-state key of the turn (server id of its opening row). */
		foldKey?: string | null;
		/** Optimistic id `foldKey` replaced: its folds move onto `foldKey`. */
		foldAlias?: string | null;
		/** Injected in tests; the app uses the shared store. */
		folds?: FoldState;
		/** "Worked for 2m 14s" / "You stopped after 12s"; null when unknown. */
		durationLabel?: string | null;
		/** Action-specific description of the folded work. */
		summary?: string | null;
		/** Token-condensed variant shown instead of `summary` on narrow screens. */
		compactSummary?: string | null;
		gallery?: GalleryMedia[];
		/** (message, index, gallery sources a prose row drops, generated media a tool row leaves to others) */
		row: Snippet<[ChatMessage, number, ReadonlySet<string>?, ReadonlySet<string>?, boolean?]>;
		/** The turn's name line. Set, it heads the settled turn, above its fold row. */
		speaker?: Snippet<[ChatMessage]>;
		observeTurnAnchor?: Action<HTMLElement>;
		revealMessageId?: string | null;
		pagingEnabled?: boolean;
		/** Release transcript following before a reader changes a fold; false vetoes stale surfaces. */
		onBeforeToggle?: (event: MouseEvent) => boolean | void;
		/** The live turn's status line ("Working for 12s"), drawn in the turn's action slot. */
		activity?: Snippet;
		/** `activity` has something to say now. Between tool calls it does; while
		 *  a call runs, the call's own row stands on the same line instead. */
		activityShown?: boolean;
		/** This group ends the transcript: it never gets shorter while it does. */
		holdHeight?: boolean;
	}

	let {
		mode,
		folded,
		tail,
		sequence = [],
		runs = [],
		foldKey = null,
		foldAlias = null,
		folds = foldState,
		gallery = [],
		durationLabel = null,
		summary = null,
		compactSummary = null,
		row,
		speaker,
		revealMessageId = null,
		pagingEnabled = true,
		onBeforeToggle,
		activity,
		activityShown = false,
		holdHeight = false,
		observeTurnAnchor = () => {}
	}: Props = $props();
	const gallerySources = $derived(new Set(gallery.map(item => item.src)));

	/**
	 * Generated media a tool row must not draw because something on screen
	 * already shows it (#784): the gallery while the turn is collapsed, and the
	 * prose that embeds the same picture. Only rows that made media carry it.
	 * In a live turn, folded prose shows its pictures once the reader opens its
	 * run, so the row leaves those to it while the run is open (#792).
	 */
	function mediaShownElsewhere(entry: WorkLogSequenceEntry): ReadonlySet<string> | undefined {
		const collapsed = !(mode === 'settled' && open);
		let prose = entry.mediaInProse ? (collapsed ? entry.mediaInProse.collapsed : entry.mediaInProse.open) : [];
		const byRun = mode === 'live' ? entry.mediaInProse?.runs : undefined;
		if (byRun) {
			const opened = runs.filter((run) => byRun[run.index] && runOpen(run)).flatMap((run) => byRun[run.index]);
			if (opened.length) prose = [...prose, ...opened];
		}
		const fromGallery = collapsed && mode === 'settled' && entry.inGallery === true;
		if (!prose.length) return fromGallery ? gallerySources : undefined;
		return new Set([...prose, ...(fromGallery ? gallerySources : [])]);
	}

	// ── Fold state ─────────────────────────────────────────────────────────
	// Seeded synchronously: the pre-effects below run before the subscription
	// does, and must see what is already open on a remount.
	let stored = $state<Readonly<Record<string, true>>>(untrack(() => folds.current));
	$effect(() => folds.subscribe((value) => { stored = value; }));
	// An optimistic send keeps its id as the row key (no remount); once the
	// server id is known, folds recorded under the optimistic id move onto it.
	$effect.pre(() => {
		if (foldKey && foldAlias && foldAlias !== foldKey) folds.remap(foldAlias, foldKey);
	});
	// A long chat can open at a background task's wake, whose turn is then keyed
	// by the wake. Loading the earlier messages brings the prompt that turn began
	// with, and what the reader opened under the wake moves onto it. One string,
	// so a streaming reply does not run this again.
	const wakeKeys = $derived(sequence.filter((entry) => isTaskWake(entry.message))
		.map((entry) => entry.message.serverId ?? entry.message.id).join('\0'));
	$effect.pre(() => {
		if (!foldKey || !wakeKeys) return;
		for (const wake of wakeKeys.split('\0')) folds.remap(wake, foldKey);
	});

	let localOpen = $state(false);
	// Runs are keyed by the row they start at (`WorkLogRun.key`), not by
	// ordinal: prose that finishes later inserts a boundary and shifts
	// ordinals. Without a fold key the open ranges are kept here.
	let localRuns = $state<Record<string, boolean>>({});
	const turnFold = $derived(foldKey ? `${foldKey}:turn` : null);
	const runPrefix = $derived(foldKey ? `${foldKey}:run-` : null);
	const openIds = $derived(runPrefix
		? Object.keys(stored).filter((key) => key.startsWith(runPrefix)).map((key) => key.slice(runPrefix.length))
		: Object.keys(localRuns).filter((id) => localRuns[id]));
	const rowId = (entry: WorkLogEntry) => entry.message.serverId ?? entry.message.id ?? `at-${entry.index}`;
	// A row is found by its `id` as well as its `serverId`: the reducer acks an
	// optimistic row (a steer) by adding a `serverId` and keeping its `id`, so
	// a range stored before the ack still names it, and the reconcile below
	// moves the range onto the server id in one write.
	const rowPositions = $derived.by(() => {
		const position = new Map<string, number>();
		sequence.forEach((entry, at) => {
			const { id } = entry.message;
			if (id && !position.has(id)) position.set(id, at);
		});
		sequence.forEach((entry, at) => position.set(rowId(entry), at));
		return position;
	});
	// Settling merges the runs into the turn's one fold: an open run opens it,
	// so the reader's open fold does not close under them (spec §6). Until the
	// store records the promotion, read any open run as the turn being open.
	const anyRunOpen = $derived(runPrefix
		? Object.keys(stored).some((key) => key.startsWith(runPrefix))
		: Object.values(localRuns).some(Boolean));
	const runOpenHere = $derived(anyRunOpen && openIds.some((id) => parseRange(id, rowPositions) !== null));
	const open = $derived(turnFold
		? stored[turnFold] === true || (mode === 'settled' && runOpenHere)
		: localOpen);
	// Only a run range that names a row of this turn opens the settled fold. A
	// range none of whose rows exist any more (an optimistic id gone after a
	// reload) is dropped instead, so it cannot reopen work the reader closed.
	// Residual: a different session whose turn has the SAME turn key would
	// lose its stored live runs here; turn keys are server ids, so this needs
	// a server id collision.
	$effect.pre(() => {
		if (mode !== 'settled' || !foldKey || !runPrefix || !anyRunOpen) return;
		if (runOpenHere) folds.promoteRuns(foldKey);
		else folds.update(openIds.map((id) => `${runPrefix}${id}`), []);
	});
	function setOpen(next: boolean) {
		if (turnFold) folds.setOpen(turnFold, next);
		else localOpen = next;
	}
	/**
	 * Open runs are stored as row ranges, one per open run: the run's first
	 * row through its last (run-fold-ranges.ts). Runs merge and split as prose
	 * finishes; a run is open when its rows overlap a stored range, so the
	 * reader's open work stays open through a merge, a split, a remount or a
	 * reload, decided from the store and the current runs alone.
	 */
	const runSpans = $derived.by(() => {
		const spans = new Map<number, RunSpan>();
		if (mode !== 'live' || runs.length === 0) return spans;
		const keyOfRun = new Map(runs.map((run) => [run.index, run.key]));
		sequence.forEach((entry, at) => {
			const key = entry.run === undefined ? undefined : keyOfRun.get(entry.run);
			if (key === undefined) return;
			const span = spans.get(entry.run!);
			if (span) { span.end = at; span.through = rowId(entry); }
			else spans.set(entry.run!, { key, start: rowPositions.get(key) ?? at, end: at, through: rowId(entry) });
		});
		return spans;
	});
	const openRuns = $derived(openRunKeys(openIds, [...runSpans.values()], rowPositions));
	function runOpen(run: WorkLogRun): boolean {
		return openRuns.has(run.key);
	}
	function writeRuns(close: string[], open: string[]) {
		if (close.length === 0 && open.length === 0) return;
		if (runPrefix) {
			folds.update(close.map((id) => `${runPrefix}${id}`), open.map((id) => `${runPrefix}${id}`));
			return;
		}
		const next = { ...localRuns };
		for (const id of close) delete next[id];
		for (const id of open) next[id] = true;
		localRuns = next;
	}
	/**
	 * A run's range as drawn. Fold rows carry it, and a click acts on the
	 * range it reads back from the clicked row: a click that lands while a
	 * split or merge is queued opens or closes the rows the reader saw, and
	 * the next reconcile fits the range to the new runs.
	 */
	function drawnRange(run: WorkLogRun): string | undefined {
		const span = runSpans.get(run.index);
		return span && rangeId(span);
	}
	function setRunOpen(run: WorkLogRun, next: boolean, drawn?: string) {
		const span = runSpans.get(run.index);
		const seen = drawn === undefined ? null : parseRange(drawn, rowPositions);
		if (next) {
			const id = seen ? drawn! : span && rangeId(span);
			if (id) writeRuns([], [id]);
			return;
		}
		const close = new Set<string>();
		for (const range of [seen, span]) if (range) for (const id of rangesOver(openIds, range, rowPositions)) close.add(id);
		writeRuns([...close], []);
	}
	const drawnOf = (event: Event) => (event.currentTarget as HTMLElement | null)?.dataset.runRange;
	// Keep one range per open run at its current extent. Idempotent: once the
	// ranges match the runs there is nothing to write, so this writes only
	// when a run's extent changes (prose finishing), never per row.
	$effect.pre(() => {
		if (mode !== 'live') return;
		const { add, remove } = reconcileRanges(openIds, [...runSpans.values()], rowPositions);
		writeRuns(remove, add);
	});
	// A settled turn with nothing to hide keeps its group (so settling does not
	// remount its rows) but draws no disclosure.
	const foldable = $derived(
		sequence.some((entry) => entry.hiddenWhenCollapsed) || gallery.length > 1
	);

	let previousMode = $state<'live' | 'settled' | null>(null);

	// Text that is on screen stays where it is. A turn's rows are replaced as it
	// runs: a finished call joins the fold above it, narration folds when the
	// next paragraph starts, the Working line gives way to the next call. Each
	// of those makes the group shorter, and a shorter group at the end of the
	// transcript pulls everything under it up (or, for a reader at the bottom,
	// pushes everything above it down). So the group holds the tallest height
	// it has had as a min-height, and what replaces a row is drawn in the room
	// that row left.
	//
	// Measure an inner wrapper, not the section. The section carries the
	// min-height, so observing it can never see a shrink. A fold the reader
	// opened is skipped: inspecting history is not the turn's own work, and
	// that taller height must not become the floor.
	//
	// A turn drawn as runs (`sequence`) holds its height for as long as it ends
	// the transcript (`holdHeight`); the next turn releases it. It holds only
	// HOLD_SLACK_PX: what is held is empty room under the newest text, and that
	// must stay a band at the foot of the view. A run that folds away more than
	// that (a long opening line) is given up at once, and the transcript
	// re-places its reader as it always has (readingFloorReserve in MessageArea:
	// holding a whole collapsed run left a follower looking at an empty screen).
	//
	// The older shape (folded rows and a visible tail) holds only while live.
	// There, if the same tail row shrinks (the reader collapsed a tool or a
	// worker), the floor drops to the new height; a shorter successor with a
	// new id keeps the peak.
	const HOLD_SLACK_PX = 180;
	let sectionEl = $state<HTMLElement | null>(null);
	let contentEl = $state<HTMLElement | null>(null);
	let reservedPx = $state(0);
	let reservedTailKey = '';

	function tailIdentity(entries: WorkLogEntry[]): string {
		return entries.map((entry) => entry.message.id ?? String(entry.index)).join('\0') || '∅';
	}

	/** Written through to the element as well: the transcript reads this layout
	 *  in the commit that changed it, ahead of the binding's next update. */
	function setFloor(px: number) {
		reservedPx = px;
		if (sectionEl) sectionEl.style.minHeight = px > 0 ? `${px}px` : '';
	}

	/** Content height and mode at the last measure, to tell a settle apart. */
	let measuredPx = 0;
	let measuredMode: 'live' | 'settled' | null = null;

	/** Runs shape: the turn's own growth raises the floor; a shrink within the
	 *  slack is held; a larger one is given up. Settling is passed through: the
	 *  runs merge into one fold above the answer, and the answer is what the
	 *  reader is looking at, so the room under it stays as it was and the
	 *  transcript places the shorter turn as it always has. */
	function holdRuns() {
		if (!contentEl || !holdHeight) return;
		const height = contentEl.getBoundingClientRect().height;
		const held = untrack(() => reservedPx);
		const settling = measuredMode === 'live' && mode === 'settled';
		if (height > held) {
			if (mode === 'live' && !open && openRuns.size === 0) setFloor(height);
		} else if (settling && height < measuredPx) {
			setFloor(Math.max(height, held - (measuredPx - height)));
		} else if (held - height > HOLD_SLACK_PX) {
			setFloor(height);
		}
		measuredPx = height;
		measuredMode = mode;
	}

	// Right after this turn's rows change, ahead of the resize observer below:
	// a large fold must already be given up when the transcript re-places a
	// follower in that same commit.
	$effect(() => {
		void sequence; void activityShown;
		if (sequence.length > 0) holdRuns();
	});

	$effect(() => {
		if (!contentEl || typeof ResizeObserver === 'undefined') return;
		const el = contentEl;
		const apply = () => {
			if (sequence.length > 0) {
				holdRuns();
				return;
			}
			if (mode !== 'live' || open) return;
			const height = el.getBoundingClientRect().height;
			const key = tailIdentity(tail);
			if (height > reservedPx) {
				reservedPx = height;
				reservedTailKey = key;
			} else if (key === reservedTailKey && height < reservedPx) {
				reservedPx = height;
			}
		};
		const observer = new ResizeObserver(apply);
		observer.observe(el);
		apply();
		return () => observer.disconnect();
	});

	// The room held above is what the turn's own work left. A row the reader
	// closed leaves none: whatever it added to the held height goes with it.
	$effect(() => {
		const el = sectionEl;
		if (!el) return;
		const release = () => {
			const height = contentEl?.getBoundingClientRect().height ?? 0;
			if (reservedPx > height) setFloor(height);
			measuredPx = height;
		};
		el.addEventListener(DISCLOSURE_CLOSED, release);
		return () => el.removeEventListener(DISCLOSURE_CLOSED, release);
	});

	$effect(() => {
		if (sequence.length > 0 ? !holdHeight : mode !== 'live') {
			reservedPx = 0;
			reservedTailKey = '';
			measuredPx = 0;
			measuredMode = null;
		}
	});

	// A finished call or a passage folds away in one step, and what stood under it
	// is suddenly higher. It glides there from where it was, and a row that comes
	// in under it rides along. An open run's header sticks and places itself, so it
	// stays out. Started right after the commit: from a resize observer the rows
	// would be painted at their new place for one frame first.
	const foldedRows = $derived(mode === 'live' ? sequence.filter((entry) => entry.foldsInRun).length : 0);
	let gliding: (Animation | null)[] = [];
	/** Places each open run's header again; it reads where the run's last row is drawn. */
	const headerPlacers = new Set<() => void>();
	$effect.pre(() => {
		const el = contentEl;
		if (!foldedRows || !el || reducedMotion()) return;
		const rows = () => [...el.querySelectorAll('.sequence-row:not([hidden]), [data-run-fold], [data-run-end], .action-slot')];
		const was = new Map(rows().map((row) => [row, row.getBoundingClientRect().top]));
		void tick().then(() => {
			for (const glide of gliding) glide?.cancel();
			const moves: [Element, number][] = [];
			let by = 0;
			for (const row of rows()) {
				const before = was.get(row);
				if (before !== undefined) by = before - row.getBoundingClientRect().top;
				if (Math.abs(by) > 1) moves.push([row, by]);
			}
			gliding = moves.map(([row, from]) => play(row, [{ transform: `translateY(${from}px)` }, { transform: 'none' }]));
			if (headerPlacers.size) void Promise.all(gliding.map(settled)).then(() => { for (const place of headerPlacers) place(); });
		});
	});

	// Without a fold key the group keeps its folds locally: at settle the turn
	// fold opens exactly when the reader had a run open. With one, the store
	// carries the same rule across a reload (`promoteRuns`, spec §6).
	$effect(() => {
		const currentMode = mode;
		if (previousMode === 'live' && currentMode === 'settled' && !turnFold) localOpen = anyRunOpen;
		previousMode = currentMode;
	});

	const collapsedLabel = $derived(
		mode === 'live'
			? (summary ?? `+${folded.length} previous tool ${folded.length === 1 ? 'call' : 'calls'}`)
			: (durationLabel ?? 'Worked')
	);
	const disclosureLabel = $derived(
		open ? 'Hide work details' : `Show work details: ${collapsedLabel}${summary && mode === 'settled' ? `, ${summary}` : ''}`
	);

	// Explicit input only: automatic reveal/promotion must not release following.
	function toggleFromReader(event: MouseEvent, change: () => void) {
		if (onBeforeToggle?.(event) !== false) change();
	}

	// ── Header (spec §7) ───────────────────────────────────────────────────
	const headerLabel = $derived(
		`Hide work details: ${collapsedLabel}${summary && mode === 'settled' ? `, ${summary}` : ''}`
	);
	/**
	 * Collapse from the header. When the header was stuck (the group's top had
	 * scrolled away), bring the collapsed group back to the top of the view so
	 * the reader stays where they were rather than wherever the rows below
	 * happen to land.
	 *
	 * Only the nearest scrolling ancestor moves, and only by the distance the
	 * group's top sits above the line the header was stuck to. `scrollIntoView`
	 * would also scroll overflow-hidden layout boxes around the transcript
	 * (the chat column), shifting the whole conversation under the top bar.
	 */
	function collapseFromHeader(event: MouseEvent, close: () => void) {
		if (onBeforeToggle?.(event) === false) return;
		const header = event.currentTarget as HTMLElement;
		const section = sectionEl;
		const stuckAt = header.getBoundingClientRect().top;
		const stuck = !!section && stuckAt - section.getBoundingClientRect().top > 1;
		close();
		if (stuck && section) landAt(section, () => section, stuckAt);
	}

	/**
	 * Collapse an open live run from its header. When the header was stuck
	 * (or being pushed off by the run's end), the collapsed run's fold row is
	 * brought back to where the header was, so a long earlier run does not
	 * collapse to a row far above the view. The origin is the run's own fold
	 * row, not the section top.
	 */
	function collapseRunFromHeader(event: MouseEvent, run: WorkLogRun) {
		if (onBeforeToggle?.(event) === false) return;
		const header = event.currentTarget as HTMLElement;
		const drawn = header.dataset.runRange;
		const stuckAt = header.getBoundingClientRect().top;
		const line = scrollParent(header)?.getBoundingClientRect().top;
		const stuck = line !== undefined && stuckAt - line < 1;
		setRunOpen(run, false, drawn);
		if (stuck) landAt(header, () => sectionEl?.querySelector<HTMLElement>(`[data-run-fold="${run.index}"]`), stuckAt);
	}

	/** Scroll only the nearest scroller so `target()` lands at viewport y `at`. */
	function landAt(from: HTMLElement, target: () => HTMLElement | null | undefined, at: number) {
		const scroller = scrollParent(from);
		if (!scroller) return;
		requestAnimationFrame(() => {
			const el = target();
			if (el) scroller.scrollTop += el.getBoundingClientRect().top - at;
		});
	}

	function scrollParent(el: HTMLElement): HTMLElement | null {
		for (let node = el.parentElement; node; node = node.parentElement) {
			const overflow = getComputedStyle(node).overflowY;
			if (overflow === 'auto' || overflow === 'scroll') return node;
		}
		return null;
	}

	// ── Live runs ──────────────────────────────────────────────────────────
	const runByIndex = $derived(new Map(runs.map((run) => [run.index, run])));
	/** Sequence positions of each folded run's first and last hidden row. */
	const runEdges = $derived.by(() => {
		const first = new Map<number, number>();
		const last = new Map<number, number>();
		if (mode !== 'live') return { first, last };
		sequence.forEach((entry, position) => {
			if (!entry.foldsInRun || entry.run === undefined || !runByIndex.has(entry.run)) return;
			if (!first.has(entry.run)) first.set(entry.run, position);
			last.set(entry.run, position);
		});
		// The current run's held call keeps its line under the run's label,
		// so the label never lands below it when only rows after it folded.
		sequence.forEach((entry, position) => {
			if (!entry.heldCall || entry.run === undefined || !first.has(entry.run)) return;
			if (position < first.get(entry.run)!) first.set(entry.run, position);
		});
		return { first, last };
	});
	function runLabel(run: WorkLogRun): string {
		return run.summary ?? `+${run.folded.length} previous tool ${run.folded.length === 1 ? 'call' : 'calls'}`;
	}

	/**
	 * Keep an open run's sticky header inside its run. A sticky element is
	 * bounded by its parent, and a run's rows sit in the turn's container
	 * beside other rows, so CSS alone would keep the header stuck to the end
	 * of the turn. Once the run's last row ("Show fewer log entries") rises to
	 * the header's bottom edge, the header is translated up with it, the way
	 * section headers hand over in a list; when it is fully off the line it
	 * is marked `data-run-header-off`.
	 *
	 * The placement depends on geometry as well as scroll position, so it is
	 * recalculated on scroll, when the header or the work log's content
	 * resizes (a breakpoint changes the header height, a row expands or folds
	 * inside the run), after any click in the group, when a glide ends, and on
	 * window resize.
	 * All open headers share one frame that measures every header before
	 * writing any, and skips headers far off-screen (run-header-placement.ts).
	 */
	const stickWithinRun: Action<HTMLElement, number> = (node, runIndex) => {
		let current = runIndex;
		const tracked = trackRunHeader({
			node,
			scroller: scrollParent(node),
			end: () => sectionEl?.querySelector<HTMLElement>(`[data-run-end="${current}"]`)
		});
		const group = sectionEl;
		group?.addEventListener('click', tracked.place);
		headerPlacers.add(tracked.place);
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(tracked.place);
		observer?.observe(node);
		if (contentEl) observer?.observe(contentEl);
		return {
			update(next: number) { current = next; tracked.place(); },
			destroy() {
				group?.removeEventListener('click', tracked.place);
				headerPlacers.delete(tracked.place);
				observer?.disconnect();
				tracked.release();
			}
		};
	};

	// ── Row visibility ─────────────────────────────────────────────────────
	function rowKey(entry: WorkLogEntry): string {
		return entry.message.id ?? String(entry.index);
	}
	function rowVisible(entry: WorkLogSequenceEntry): boolean {
		if (mode === 'settled') return open || !entry.hiddenWhenCollapsed;
		const run = entry.run === undefined ? undefined : runByIndex.get(entry.run);
		return !entry.foldsInRun || !run || runOpen(run);
	}
	// Rows the reader clicked into (expanded a tool, a thought, a worker card).
	let touched = $state<Record<string, true>>({});
	const trackTouch: Action<HTMLElement, string> = (node, key) => {
		let current = key;
		const mark = () => {
			// Keep a small convenience cache, never arbitrary hidden DOM for
			// every tool the reader has ever opened in a multi-day turn.
			const recent = Object.keys(touched).filter(id => id !== current).slice(-7);
			touched = Object.fromEntries([...recent, current].map(id => [id, true]));
		};
		node.addEventListener('click', mark, true);
		return {
			update(next: string) { current = next; },
			destroy() { node.removeEventListener('click', mark, true); }
		};
	};

	// Filter before windowing: hidden routine rows must not consume the budget
	// or make protected user prompts inaccessible. Keep each folded run's header.
	const renderSequence = $derived(sequence.map((entry, position) => ({ entry, position }))
		.filter(({ entry, position }) => rowVisible(entry) || touched[rowKey(entry)] ||
			(mode === 'live' && entry.run !== undefined && runEdges.first.get(entry.run) === position)));
	const revealRowKey = $derived.by(() => {
		if (!revealMessageId) return null;
		const entry = sequence.find(item => item.message.id === revealMessageId || item.message.serverId === revealMessageId);
		return entry ? rowKey(entry) : null;
	});
	$effect.pre(() => {
		if (!revealRowKey) return;
		const entry = sequence.find(item => rowKey(item) === revealRowKey);
		if (!entry || rowVisible(entry)) return;
		if (mode === 'settled') setOpen(true);
		else {
			const run = entry.run === undefined ? undefined : runByIndex.get(entry.run);
			if (run) setRunOpen(run, true);
		}
	});

	function isAssistantProse(entry: WorkLogSequenceEntry): boolean {
		return entry.message.role === 'assistant' && (entry.message.type === 'text' || !entry.message.type);
	}

	/** The reply whose name line moves up to head the turn; it then leaves its own out. */
	const namedReply = $derived(
		speaker && mode === 'settled' && foldable
			? sequence.find((entry) => isAssistantProse(entry) && entry.message.content?.trim() && rowVisible(entry))
			: undefined
	);
</script>

<!-- A failure in a summary is the one part of it worth colouring. -->
{#snippet summaryText(text: string)}{#each text.split(/(\b\d+ failed\b)/) as part, index}{#if index % 2}<span class="fold-failed">{part}</span>{:else}{part}{/if}{/each}{/snippet}

<section
	bind:this={sectionEl}
	class="worklog"
	class:is-settled={mode === 'settled'}
	style:min-height={reservedPx > 0 && (mode === 'live' || sequence.length > 0) ? `${reservedPx}px` : undefined}
	aria-label="Work log"
	data-work-log-mode={mode}
>
	<div class="worklog-measure" bind:this={contentEl}>
	{#if sequence.length > 0}
		<!-- One keyed row list for live and settled: settling must not remount rows. -->
		{#if mode === 'settled' && foldable}
			{#if namedReply && speaker}{@render speaker(namedReply.message)}{/if}
			{#if open}
				<button
					type="button"
					class="wlrow fold"
					data-fold-header
					onclick={(event) => collapseFromHeader(event, () => setOpen(false))}
					aria-expanded="true"
					aria-label={headerLabel}
				>
					<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
						<path d="m18 15-6-6-6 6" />
					</svg>
					<span class="fold-label">{collapsedLabel}</span>
					{#if summary}
						<span class="fold-summary" title={summary}>· {#if compactSummary}<span class="fold-prose">{@render summaryText(summary)}</span><span class="fold-compact">{@render summaryText(compactSummary)}</span>{:else}{@render summaryText(summary)}{/if}</span>
					{/if}
				</button>
			{:else}
				<button
					type="button"
					class="wlrow fold"
					onclick={(event) => toggleFromReader(event, () => setOpen(true))}
					aria-expanded="false"
					aria-label={disclosureLabel}
				>
					<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
						<path d="m6 9 6 6 6-6" />
					</svg>
					<span class="fold-label">{collapsedLabel}</span>
					{#if summary}
						<span class="fold-summary" title={summary}>· {#if compactSummary}<span class="fold-prose">{@render summaryText(summary)}</span><span class="fold-compact">{@render summaryText(compactSummary)}</span>{:else}{@render summaryText(summary)}{/if}</span>
					{/if}
				</button>
			{/if}
		{/if}
		<div class="work-sequence" class:is-expanded={mode === 'settled' && open} class:is-collapsed={!(mode === 'settled' && open)}>
			{#if mode === 'settled' && !open && gallery.length > 1}<MediaGallery items={gallery} />{/if}
			<BoundedTranscriptRows items={renderSequence} keyOf={item => rowKey(item.entry)} rowId={item => item.entry.message.id} revealKey={revealRowKey} startAtTail={true} {pagingEnabled}>
			{#snippet children({ entry, position })}
				{@const run = mode === 'live' && entry.run !== undefined ? runByIndex.get(entry.run) : undefined}
				{@const visible = rowVisible(entry)}
				{#if run && runEdges.first.get(run.index) === position}
					{#if runOpen(run)}
						<!-- The run's fold row heads it while open and sticks (§7). A run's
						     rows share the turn's container, so `stickWithinRun` pushes the
						     header off the stuck line as the run's last row passes: it
						     never rides over later rows and hands over to the next run's. -->
						<button
							type="button"
							class="wlrow fold"
							data-run-header={run.index}
							data-run-range={drawnRange(run)}
							use:stickWithinRun={run.index}
							onclick={(event) => collapseRunFromHeader(event, run)}
							aria-expanded="true"
							aria-label={`Hide work details: ${runLabel(run)}`}
						>
							<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
								<path d="m18 15-6-6-6 6" />
							</svg>
							<span class="fold-label">
								{#if run.summary && run.compactSummary}
									<span class="fold-prose" title={run.summary}>{run.summary}</span>
									<span class="fold-compact">{run.compactSummary}</span>
								{:else}
									{runLabel(run)}
								{/if}
							</span>
						</button>
					{:else}
						<button
							type="button"
							class="wlrow fold"
							data-run-fold={run.index}
							data-run-range={drawnRange(run)}
							onclick={(event) => toggleFromReader(event, () => setRunOpen(run, true, drawnOf(event)))}
							aria-expanded="false"
							aria-label={`Show work details: ${runLabel(run)}`}
						>
							<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
								<path d="m6 9 6 6 6-6" />
							</svg>
							<span class="fold-label">
								{#if run.summary && run.compactSummary}
									<span class="fold-prose" title={run.summary}>{run.summary}</span>
									<span class="fold-compact">{run.compactSummary}</span>
								{:else}
									{runLabel(run)}
								{/if}
							</span>
						</button>
					{/if}
				{/if}
				{#if visible || touched[rowKey(entry)]}
					<div
						class="sequence-row"
						class:is-prose={isAssistantProse(entry)}
						hidden={!visible}
						id={entry.message.id && isNavigableUserTurn(entry.message) ? turnAnchorId(entry.message.id) : undefined}
						data-user-turn-id={entry.message.id && isNavigableUserTurn(entry.message) ? entry.message.id : undefined}
						use:observeTurnAnchor
						use:trackTouch={rowKey(entry)}
					>
						{@render row(entry.message, entry.index, mode === 'settled' && !open && entry.inGallery ? gallerySources : undefined, mediaShownElsewhere(entry), entry === namedReply)}
					</div>
				{/if}
				{#if run && runEdges.last.get(run.index) === position && runOpen(run)}
					<button type="button" class="wlrow fold" data-run-end={run.index} data-run-range={drawnRange(run)} onclick={(event) => toggleFromReader(event, () => setRunOpen(run, false, drawnOf(event)))} aria-expanded="true" aria-label="Hide work details">
						<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
							<path d="m18 15-6-6-6 6" />
						</svg>
						Show fewer log entries
					</button>
				{/if}
			{/snippet}
			</BoundedTranscriptRows>
		</div>
		{#if mode === 'settled' && foldable && open}
			<button type="button" class="wlrow fold" onclick={(event) => toggleFromReader(event, () => setOpen(false))} aria-expanded="true" aria-label={disclosureLabel}>
				<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
					<path d="m18 15-6-6-6 6" />
				</svg>
				Show fewer log entries
			</button>
		{/if}
		{#if activity && activityShown}
			<!-- The turn's action slot: the running call's row, or this line
			     between calls, on the same line. -->
			<div class="action-slot">{@render activity()}</div>
		{/if}
	{:else if open}
		<!-- Legacy shape (folded rows + visible tail, no ordered sequence). -->
		<button
			type="button"
			class="wlrow fold"
			data-fold-header
			onclick={(event) => collapseFromHeader(event, () => setOpen(false))}
			aria-expanded="true"
			aria-label={headerLabel}
		>
			<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
				<path d="m18 15-6-6-6 6" />
			</svg>
			<span class="fold-label">{collapsedLabel}</span>
			{#if mode === 'settled' && summary}
				<span class="fold-summary" title={summary}>· {@render summaryText(summary)}</span>
			{/if}
		</button>
		<BoundedTranscriptRows items={[...folded, ...tail]} keyOf={rowKey} rowId={entry => entry.message.id} {pagingEnabled}>
			{#snippet children(entry)}{@render row(entry.message, entry.index)}{/snippet}
		</BoundedTranscriptRows>
		<button type="button" class="wlrow fold" onclick={(event) => toggleFromReader(event, () => setOpen(false))} aria-expanded="true" aria-label={disclosureLabel}>
			<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
				<path d="m18 15-6-6-6 6" />
			</svg>
			Show fewer log entries
		</button>
	{:else}
		<button
			type="button"
			class="wlrow fold"
			onclick={(event) => toggleFromReader(event, () => setOpen(true))}
			aria-expanded="false"
			aria-label={disclosureLabel}
		>
			<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
				<path d="m6 9 6 6 6-6" />
			</svg>
			<span class="fold-label">
				{#if mode === 'live' && summary && compactSummary}
					<!-- Phones swap the prose sentence for its token-condensed form;
					     the title attribute keeps the full sentence reachable. -->
					<span class="fold-prose" title={summary}>{summary}</span>
					<span class="fold-compact">{compactSummary}</span>
				{:else}
					{collapsedLabel}
				{/if}
			</span>
			{#if mode === 'settled' && summary}
				<span class="fold-summary" title={summary}>· {#if compactSummary}<span class="fold-prose">{@render summaryText(summary)}</span><span class="fold-compact">{@render summaryText(compactSummary)}</span>{:else}{@render summaryText(summary)}{/if}</span>
			{/if}
		</button>
		<BoundedTranscriptRows items={tail} keyOf={rowKey} rowId={entry => entry.message.id} startAtTail={mode === 'live'} {pagingEnabled}>
			{#snippet children(entry)}{@render row(entry.message, entry.index)}{/snippet}
		</BoundedTranscriptRows>
	{/if}
	</div>
</section>

<style>
	.worklog {
		margin: 0;
		min-width: 0;
	}

	.worklog-measure {
		display: flex;
		flex-direction: column;
		gap: 1px;
		min-width: 0;
	}

	.worklog.is-settled {
		animation: worklog-settle 180ms ease-out both;
	}

	.work-sequence {
		display: flex;
		flex-direction: column;
		gap: 8px;
		min-width: 0;
	}

	.work-sequence.is-collapsed {
		gap: 12px;
	}

	.sequence-row {
		min-width: 0;
	}

	/* A running call's row is 31px tall, 12px under the row above it. The
	   Working line takes exactly that place, so the two swap in one slot. */
	.action-slot {
		min-height: 31px;
		margin-top: 11px;
	}

	.sequence-row.is-prose {
		margin-top: 12px;
	}

	.work-sequence.is-collapsed .sequence-row.is-prose {
		margin-top: 8px;
	}

	.work-sequence + .wlrow.fold {
		margin-top: 8px;
	}

	.wlrow.fold {
		display: flex;
		align-items: center;
		gap: 7px;
		/* The chevron sits on the transcript's text edge; the hover fill bleeds
		   past it by the row's own padding. */
		width: calc(100% + 16px);
		margin-inline: -8px;
		padding: 6px 8px;
		border: none;
		background: transparent;
		border-radius: 8px;
		text-align: left;
		cursor: pointer;
		font-size: 13px;
		line-height: 1.5;
		color: var(--muted-foreground);
		transition: background-color 180ms ease-out, color 180ms ease-out;
	}

	.wlrow.fold > svg {
		flex: none;
		margin-left: -3px;
	}

	.fold-label {
		flex: 0 1 auto;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		font-variant-numeric: tabular-nums;
	}

	.fold-failed {
		color: var(--destructive);
	}

	.fold-summary {
		/* The row's 7px gap less 3px: the same space before the dot as its own after. */
		margin-left: -3px;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		color: var(--subtle-foreground);
	}


	/* The token-condensed form is the only summary a phone sees; the prose
	   sentence returns at tablet width. Both stay in the DOM so the title
	   tooltip keeps the full sentence reachable everywhere. */
	.fold-compact {
		display: none;
	}

	@media (max-width: 639px) {
		.fold-prose {
			display: none;
		}

		.fold-compact {
			display: inline;
		}
	}

	.wlrow.fold:hover {
		background: var(--scrim);
		color: var(--foreground);
	}

	.wlrow.fold:active {
		background: var(--active-overlay, var(--scrim));
	}

	/* Spec §7: the open group's fold row is its header and stays at the top of
	   the transcript while the group is on screen. The page background keeps
	   rows from showing through it; hover lays the usual scrim over that. */
	.wlrow.fold[data-fold-header],
	.wlrow.fold[data-run-header] {
		position: sticky;
		top: 0;
		z-index: 1;
		background: var(--background);
	}

	.wlrow.fold[data-fold-header]:hover,
	.wlrow.fold[data-run-header]:hover {
		background: linear-gradient(var(--scrim), var(--scrim)), var(--background);
	}

	.wlrow.fold[data-fold-header]:active,
	.wlrow.fold[data-run-header]:active {
		background: linear-gradient(var(--active-overlay, var(--scrim)), var(--active-overlay, var(--scrim))), var(--background);
	}

	.wlrow.fold:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}

	@keyframes worklog-settle {
		/* Settlement can fade its summary in, but must not move already-read
		   prose inside the same work-log group (#1008/#1112). */
		from { opacity: 0; }
		to { opacity: 1; }
	}

	@media (prefers-reduced-motion: reduce) {
		.worklog.is-settled { animation: none; }
	}

	@media (max-width: 639px) {
		.wlrow.fold {
			min-height: 44px;
		}
	}
</style>
