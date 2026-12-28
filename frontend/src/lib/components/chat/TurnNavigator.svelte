<script lang="ts">
	/** Left-rail user-turn minimap. Each tick is a turn, on the prompt that
	 *  opened it (a mid-turn steer is not a stop of its own); hover reveals the
	 *  message. Stays in the transcript gutter and never touches the composer.
	 *  One rail at every history length: when the ticks outgrow the rail it
	 *  scrolls (wheel, keyboard, or a touch scrub held at its edge) instead of
	 *  switching to another UI.
	 *
	 *  Touch has no hover, so sliding a finger along the rail scrubs it: the
	 *  tick under the finger lights up and shows its preview like a mouse hover,
	 *  and the transcript jumps to it once the finger rests on it or lifts. */
	import type { UserTurnNavigationItem } from '$lib/utils/transcript-navigation';
	import { resolveTurnNavigationIndex } from '$lib/utils/transcript-navigation';
	import { platform } from '$lib/stores/platform.svelte';
	import { dockHeight } from './dock-height';
	import { tick as nextTick, untrack } from 'svelte';

	interface Props {
		items: UserTurnNavigationItem[];
		currentIndex: number;
		onSelect: (index: number) => void;
		/** Turns waiting on the reader (spec §5 "Needs you"): their ticks
		 *  carry the amber dot the sidebar's Needs-you rows use. */
		needsYouIds?: readonly string[];
		/** A long chat opens on its newest turns: earlier ones are not in `items`. */
		olderTurns?: 'available' | 'loading' | 'failed' | null;
		/** Load them, then go to the turn before the first one here (or the chat's first). */
		onOlder?: (first: boolean) => Promise<void>;
	}

	let { items, currentIndex, onSelect, needsYouIds = [], olderTurns = null, onOlder }: Props = $props();
	const OLDER_FAILED = 'Could not load earlier turns. Try again';
	let focused = $state(false);
	let hoveredIndex = $state<number | null>(null);
	// Roving tab stop: one tick is in the Tab order (the focused one, else the
	// current turn) so a long history is not hundreds of Tab presses to cross.
	// Arrows, Home and End move between ticks.
	let focusedTick = $state<number | null>(null);
	let lastPointerType = '';
	// The preview lives outside the scrolling rail so the rail's overflow
	// cannot clip it; it keeps the last item while it fades out.
	let previewIndex = $state(0);
	let previewTop = $state(0);
	let canScrollUp = $state(false);
	let canScrollDown = $state(false);
	let nav = $state<HTMLElement>();
	let lane = $state<HTMLElement>();
	let rail = $state<HTMLElement>();
	const resolvedIndex = $derived(Math.max(0, Math.min(items.length - 1, currentIndex)));
	const previewItem = $derived(items[previewIndex] ?? null);
	// Plain variable: revealing must not re-run when only the rail scrolls.
	let revealedKey = '';

	function tickAt(index: number): HTMLElement | undefined {
		return rail?.children[index] as HTMLElement | undefined;
	}

	/** Scroll only the rail (never the transcript) so the tick is visible with
	 *  a couple of ticks of context on each side, less when a tall draft leaves
	 *  the rail too short for that context: the tick itself always stays in view. */
	function revealTick(index: number) {
		const target = tickAt(index);
		if (!rail || !target) return;
		const margin = Math.min(target.offsetHeight * 2, Math.max(0, (rail.clientHeight - target.offsetHeight) / 2));
		const top = target.offsetTop - margin;
		const bottom = target.offsetTop + target.offsetHeight + margin;
		if (top < rail.scrollTop) rail.scrollTop = Math.max(0, top);
		else if (bottom > rail.scrollTop + rail.clientHeight) rail.scrollTop = bottom - rail.clientHeight;
		updateScrollEdges();
	}

	function updateScrollEdges() {
		if (!rail) return;
		canScrollUp = rail.scrollTop > 1;
		canScrollDown = rail.scrollTop + rail.clientHeight < rail.scrollHeight - 1;
	}

	function positionPreview() {
		const target = hoveredIndex === null ? undefined : tickAt(hoveredIndex);
		if (!nav || !target) return;
		const box = target.getBoundingClientRect();
		previewTop = box.top + box.height / 2 - nav.getBoundingClientRect().top;
	}

	function showPreview(index: number) {
		hoveredIndex = index;
		previewIndex = index;
		positionPreview();
	}

	function onRailScroll() {
		updateScrollEdges();
		positionPreview();
	}

	// Keep the reading position's tick in view as the transcript moves. Only a
	// change of position (or of session) scrolls the rail, so browsing it is
	// never undone by a new turn arriving. A touch scrub holds the rail still:
	// moving it under the finger would change which tick the finger is on.
	$effect(() => {
		const index = resolvedIndex;
		const key = `${items[0]?.id}:${index}`;
		if (!rail || key === revealedKey || scrubbing) return;
		revealedKey = key;
		revealTick(index);
	});

	// Edge fades track the rail's size and its tick count.
	$effect(() => {
		void items.length;
		if (rail) void nextTick().then(updateScrollEdges);
	});

	$effect(() => {
		if (!rail || typeof ResizeObserver === 'undefined') return;
		const observer = new ResizeObserver(updateScrollEdges);
		observer.observe(rail);
		return () => observer.disconnect();
	});

	// ── Vertical centring ───────────────────────────────────────────────────
	/** How far off-centre the rail may drift before it moves. Re-centring on
	 *  every change shifted each tick by half a row on every send, and again
	 *  as the composer cleared. */
	const RECENTRE_DRIFT_PX = 40;
	let navTop = $state<number | null>(null);
	let centredSession: string | undefined;

	/** The least rail worth keeping above a tall draft. */
	const MIN_RAIL_PX = 40;
	/** The composer height the rail's position is measured against. */
	let placedComposer = 0;
	/** Transcript plus composer when last measured. A draft trades height between
	 *  the two and leaves the sum alone; a window or keyboard change does not. */
	let placedTotal = 0;

	/** The rail's height with nothing squeezing it. A tall draft shortens the box,
	 *  down to nothing, and a box read then would look like a rail wanting to move. */
	function restingHeight(navEl: HTMLElement): number {
		if (!rail) return navEl.offsetHeight;
		const cap = parseFloat(getComputedStyle(rail).maxHeight) || Infinity;
		return Math.max(navEl.offsetHeight, Math.min(rail.scrollHeight, cap));
	}

	function centreNav(force = false) {
		const host = lane?.parentElement;
		if (!nav || !host || (scrubbing && !force)) return;
		const available = host.clientHeight;
		const height = restingHeight(nav);
		const composer = dockHeight(nav.closest('.chat-view'));
		// A real change of window height ends the hold a tall draft left behind:
		// measure against the composer as it rests, so the rail can centre again.
		if (available + composer !== placedTotal) {
			placedTotal = available + composer;
			placedComposer = Math.min(placedComposer, composer);
		}
		const cramped = force || navTop === null || available - navTop < Math.min(height, MIN_RAIL_PX);
		// The composer trades height one for one with the transcript. Measure as if it
		// were still the height the rail was placed against, or a draft growing or
		// being sent counts as drift and the rail follows every send (#1094). Only a
		// draft that leaves the rail no room moves it, and that alone resets the
		// height measured against: an ordinary re-centre stays in the same frame, so
		// the send after it finds the rail where it already is.
		const room = cramped ? available : available + composer - placedComposer;
		const centred = Math.max(0, Math.round((room - height) / 2));
		if (cramped) placedComposer = composer;
		if (cramped || navTop! + height > room || Math.abs(centred - navTop!) > RECENTRE_DRIFT_PX) {
			navTop = centred;
		}
	}

	// A different chat centres exactly; a new turn only moves past the drift.
	$effect(() => {
		const session = items[0]?.id;
		void items.length;
		if (!nav) return;
		const force = session !== centredSession;
		centredSession = session;
		void nextTick().then(() => centreNav(force));
	});

	$effect(() => {
		const host = lane?.parentElement;
		if (!host || typeof ResizeObserver === 'undefined') return;
		const observer = new ResizeObserver(() => centreNav());
		observer.observe(host);
		return () => observer.disconnect();
	});

	// ── Touch scrub ─────────────────────────────────────────────────────────
	/** Movement that turns a touch into a scrub; less is a tap (the click path). */
	const SCRUB_SLOP_PX = 4;
	/** How long the finger rests on one tick before the transcript follows it. */
	const SCRUB_DWELL_MS = 300;
	/** Band at each rail edge where a held finger scrolls the rail. */
	const SCRUB_EDGE_PX = 28;
	/** Fastest edge scroll, per 60 Hz frame (scaled by the real frame time so
	 *  a 120 Hz phone scrolls at the same speed). */
	const SCRUB_EDGE_MAX_STEP_PX = 12;
	const FRAME_MS = 1000 / 60;

	interface Scrub {
		pointerId: number;
		startY: number;
		y: number;
		active: boolean;
		/** Last index handed to onSelect during this gesture. */
		selected: number | null;
		/** Tick the finger landed on, whose click a scrub must swallow. */
		startTick: number;
		/** Timestamp of the previous edge-scroll frame (0: not scrolling). */
		lastFrame: number;
		/** This press closes an open sheet or picker, so the rail does nothing with it. */
		dismissing: boolean;
		/** What this press read at the window. The gesture holds its own copy because a
		 *  mouse press has to replace the shared one, and the rail starts no gesture for it. */
		expanded: Element[];
	}
	let scrub: Scrub | null = null;
	let scrubbing = $state(false);
	let dwellTimer: ReturnType<typeof setTimeout> | undefined;
	let edgeFrame = 0;
	let suppressClick = { index: -1, until: 0 };
	let pendingSelect: ReturnType<typeof setTimeout> | undefined;
	/** Popup triggers expanded as this touch began, read at the window, ahead of any
	 *  popup's own outside-press handling. A trigger inside `inert` is left out: Settings
	 *  kept alive behind the chat closes its picker on this press, and nobody saw it. */
	let expandedAtPress: Element[] = [];

	function readExpandedAtPress(event: PointerEvent) {
		// The rail ignores a second finger, so it must not replace the first finger's reading.
		if (event.isPrimary === false) return;
		expandedAtPress =
			event.pointerType === 'mouse'
				? []
				: [...document.querySelectorAll('[aria-haspopup][aria-expanded="true"]')].filter((t) => !t.closest('[inert]'));
	}

	/** Did the press that read these triggers close a popup? A press that dismisses one
	 *  must not also act on what is beneath it. Asking what really closed, not what looks
	 *  open, lets a popup the rail cannot close (one left behind a collapsed sidebar)
	 *  never block a tap. */
	function pressClosedPopup(expanded: Element[]): boolean {
		return expanded.some((t) => !t.isConnected || t.getAttribute('aria-expanded') !== 'true');
	}

	/** Runs a tap on the rail, unless its press was the one that closed a popup. */
	function actOnTap(act: () => void, event: MouseEvent) {
		// A keyboard click has no press of its own to read.
		const expanded = expandedAtPress;
		if (event.detail === 0 || expanded.length === 0) {
			act();
			return;
		}
		if (pressClosedPopup(expanded)) return;
		// Many popups close on this same click at the document or window, after this
		// handler has run, so the answer is only known once the event has finished.
		pendingSelect = setTimeout(() => {
			if (!pressClosedPopup(expanded)) act();
		}, 0);
	}

	/** The tick nearest a viewport y, clamped to the rail's visible box. */
	function indexAtY(clientY: number): number | null {
		if (!rail || items.length === 0) return null;
		const box = rail.getBoundingClientRect();
		const y = Math.min(Math.max(clientY, box.top), box.bottom) - box.top + rail.scrollTop;
		let lo = 0;
		let hi = items.length - 1;
		while (lo < hi) {
			const mid = (lo + hi + 1) >> 1;
			if ((tickAt(mid)?.offsetTop ?? 0) <= y) lo = mid;
			else hi = mid - 1;
		}
		const tickEl = tickAt(lo);
		const next = tickAt(lo + 1);
		if (tickEl && next && y - (tickEl.offsetTop + tickEl.offsetHeight) > next.offsetTop - y) return lo + 1;
		return lo;
	}

	function selectFromScrub(index: number) {
		if (!scrub || scrub.selected === index) return;
		scrub.selected = index;
		onSelect(index);
	}

	function trackScrub() {
		if (!scrub?.active) return;
		const index = indexAtY(scrub.y);
		if (index !== null && index !== hoveredIndex) {
			showPreview(index);
			clearTimeout(dwellTimer);
			dwellTimer = setTimeout(() => selectFromScrub(index), SCRUB_DWELL_MS);
		}
		if (!edgeFrame && typeof requestAnimationFrame === 'function') edgeFrame = requestAnimationFrame(edgeScroll);
	}

	/** Held near (or past) an edge with more turns beyond it, the rail scrolls
	 *  under the finger, faster the further out the finger is. */
	function edgeScroll(now: number) {
		edgeFrame = 0;
		if (!scrub?.active || !rail) return;
		const box = rail.getBoundingClientRect();
		const intoTop = box.top + SCRUB_EDGE_PX - scrub.y;
		const intoBottom = scrub.y - (box.bottom - SCRUB_EDGE_PX);
		const frames = scrub.lastFrame ? Math.min(3, (now - scrub.lastFrame) / FRAME_MS) : 1;
		const step = (depth: number) =>
			Math.ceil(Math.min(1, depth / (SCRUB_EDGE_PX * 2)) * SCRUB_EDGE_MAX_STEP_PX * frames);
		let delta = 0;
		if (intoTop > 0 && rail.scrollTop > 0) delta = -step(intoTop);
		else if (intoBottom > 0 && rail.scrollTop + rail.clientHeight < rail.scrollHeight) delta = step(intoBottom);
		if (!delta) {
			scrub.lastFrame = 0;
			return;
		}
		scrub.lastFrame = now;
		rail.scrollTop += delta;
		updateScrollEdges();
		trackScrub();
	}

	function endScrub(commit: boolean) {
		const active = scrub?.active ?? false;
		const startTick = scrub?.startTick ?? -1;
		clearTimeout(dwellTimer);
		if (edgeFrame && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(edgeFrame);
		edgeFrame = 0;
		if (active && commit && hoveredIndex !== null) selectFromScrub(hoveredIndex);
		scrub = null;
		if (!active) return;
		scrubbing = false;
		// Anything the gesture held the rail still for applies now.
		centreNav();
		hoveredIndex = null;
		// The gesture's own click (if the browser still sends one) must not
		// select the tick the finger started on. Other ticks stay tappable.
		suppressClick = { index: startTick, until: Date.now() + 400 };
		// Like a tap, a scrub must not leave a focused tick lit as if current.
		const focusedEl = document.activeElement;
		if (focusedEl instanceof HTMLElement && nav?.contains(focusedEl)) focusedEl.blur();
	}

	function onRailPointerDown(event: PointerEvent) {
		if (event.pointerType === 'mouse' || event.isPrimary === false) return;
		endScrub(false);
		suppressClick = { index: -1, until: 0 };
		const landed = event.target instanceof Element ? event.target.closest('.tick') : null;
		scrub = {
			pointerId: event.pointerId,
			startY: event.clientY,
			y: event.clientY,
			active: false,
			selected: null,
			startTick: landed && rail ? Array.prototype.indexOf.call(rail.children, landed) : -1,
			lastFrame: 0,
			dismissing: false,
			expanded: expandedAtPress
		};
	}

	function onRailPointerMove(event: PointerEvent) {
		if (!scrub || scrub.dismissing || event.pointerId !== scrub.pointerId) return;
		scrub.y = event.clientY;
		if (!scrub.active) {
			if (Math.abs(scrub.y - scrub.startY) < SCRUB_SLOP_PX) return;
			if (pressClosedPopup(scrub.expanded)) {
				scrub.dismissing = true;
				return;
			}
			scrub.active = true;
			scrubbing = true;
			// Capture on the rail so the finger can leave it (to scroll at an
			// edge) and the release no longer reads as a tap on the first tick.
			try {
				rail?.setPointerCapture(event.pointerId);
			} catch {
				// Pointer already gone; pointerup/cancel ends the scrub.
			}
		}
		event.preventDefault();
		trackScrub();
	}

	function onRailPointerEnd(event: PointerEvent) {
		if (!scrub || event.pointerId !== scrub.pointerId) return;
		// The click that follows this lift belongs to this press.
		expandedAtPress = scrub.expanded;
		endScrub(event.type === 'pointerup');
	}

	$effect(() => () => {
		endScrub(false);
		clearTimeout(pendingSelect);
	});

	// The rail rests invisible and shows while the transcript beside it scrolls.
	let scrolling = $state(false);
	$effect(() => {
		const host = lane?.parentElement;
		if (!host) return;
		let timer: ReturnType<typeof setTimeout> | undefined;
		// On the phone only the reader's own scroll counts: the rail stands beside
		// the text there, and the app scrolls by itself on open and while a reply
		// runs. A flick may go on for a few seconds after the finger lifts.
		let movedAt = -Infinity;
		const onMove = () => (movedAt = performance.now());
		const moves = platform.isMobile ? ['touchmove', 'wheel', 'keydown'] : [];
		const onScroll = (event: Event) => {
			if (!(event.target instanceof Node) || nav?.contains(event.target) || !host.contains(event.target)) return;
			if (moves.length && performance.now() - movedAt > (scrolling ? 3000 : 300)) return;
			scrolling = true;
			clearTimeout(timer);
			timer = setTimeout(() => (scrolling = false), 1200);
		};
		// Scroll events don't bubble: only a capturing listener hears the scroller.
		host.addEventListener('scroll', onScroll, { capture: true, passive: true });
		for (const move of moves) host.addEventListener(move, onMove, { capture: true, passive: true });
		return () => {
			clearTimeout(timer);
			host.removeEventListener('scroll', onScroll, { capture: true });
			for (const move of moves) host.removeEventListener(move, onMove, { capture: true });
		};
	});

	/** Past the first tick, in a chat whose earlier turns are not here yet. */
	async function selectOlder(first: boolean, keyboard: boolean) {
		await onOlder?.(first);
		// The control is gone and the ticks are new: put keyboard focus on the turn reached.
		if (!keyboard) return;
		await nextTick();
		tickAt(resolvedIndex)?.focus({ preventScroll: true });
	}

	// Older turns arriving under a finger renumber every tick: end that scrub.
	let firstId: string | undefined;
	$effect(() => {
		const id = items[0]?.id;
		if (firstId !== undefined && id !== firstId) untrack(() => endScrub(false));
		firstId = id;
	});

	function onKeydown(event: KeyboardEvent, index: number) {
		if (olderTurns && (event.key === 'Home' || (event.key === 'ArrowUp' && index === 0))) {
			event.preventDefault();
			void selectOlder(event.key === 'Home', true);
			return;
		}
		let destination: number;
		if (event.key === 'Home' || event.key === 'End') {
			destination = event.key === 'Home' ? 0 : items.length - 1;
		} else if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
			destination = resolveTurnNavigationIndex(index, items.length, event.key === 'ArrowUp' ? -1 : 1);
		} else {
			return;
		}
		event.preventDefault();
		// Focus follows the selection so the next key starts from the tick the
		// reader can see; the rail scrolls itself, not the page.
		tickAt(destination)?.focus({ preventScroll: true });
		revealTick(destination);
		if (event.key === 'Home' || event.key === 'End' || destination !== resolvedIndex) onSelect(destination);
	}
</script>

<svelte:window
	onpointerdowncapture={readExpandedAtPress}
/>

<div class="turn-lane" bind:this={lane}>
<nav
	bind:this={nav}
	class="turn-nav"
	class:is-focused={focused}
	class:is-scrubbing={scrubbing}
	class:is-scrolling={scrolling}
	class:needs-you={needsYouIds.length > 0}
	style="--count: {items.length}; top: {navTop ?? 0}px; max-height: calc(100% - {navTop ?? 0}px)"
	aria-label="Navigate user turns"
	onfocusin={() => (focused = true)}
	onfocusout={() => (focused = false)}
	onmouseleave={() => (hoveredIndex = null)}
	onpointerdown={(event) => {
		lastPointerType = event.pointerType;
		onRailPointerDown(event);
	}}
	onpointermove={onRailPointerMove}
	onpointerup={onRailPointerEnd}
	onpointercancel={onRailPointerEnd}
>
	{#if olderTurns}
		<button
			type="button"
			class="older-turns"
			class:failed={olderTurns === 'failed'}
			aria-label={olderTurns === 'loading' ? 'Loading earlier turns' : olderTurns === 'failed' ? OLDER_FAILED : 'Earlier turns'}
			title={olderTurns === 'failed' ? OLDER_FAILED : 'Earlier turns'}
			aria-busy={olderTurns === 'loading'}
			onclick={(event) => actOnTap(() => void selectOlder(false, event.detail === 0), event)}
		>
			<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 15 6-6 6 6" /></svg>
		</button>
	{/if}
	<div
		bind:this={rail}
		class="turn-rail"
		class:can-scroll-up={canScrollUp}
		class:can-scroll-down={canScrollDown}
		onscroll={onRailScroll}
	>
		{#each items as item, index (item.id)}
			<button
				type="button"
				class="tick"
				class:is-current={index === resolvedIndex}
				class:is-hovered={hoveredIndex === index}
				style="--proximity: {hoveredIndex === null ? 0 : Math.max(0, 1 - Math.abs(index - hoveredIndex) / 3)}"
				aria-label="{olderTurns ? 'Loaded turn' : 'Turn'} {index + 1} of {items.length}: {item.label}{needsYouIds.includes(item.id) ? ' (needs you)' : ''}"
				aria-current={index === resolvedIndex ? 'true' : undefined}
				tabindex={index === (focusedTick ?? resolvedIndex) ? 0 : -1}
				onclick={(event) => {
					if (index !== suppressClick.index || Date.now() >= suppressClick.until) actOnTap(() => onSelect(index), event);
					// A tap focuses the tick, which would keep it lit as if it were
					// the current turn after the reader scrolls on.
					if (lastPointerType === 'touch') event.currentTarget.blur();
				}}
				onkeydown={(event) => onKeydown(event, index)}
				onmouseenter={() => showPreview(index)}
				onfocus={() => {
					focusedTick = index;
					showPreview(index);
				}}
				onblur={() => {
					if (focusedTick === index) focusedTick = null;
					if (hoveredIndex === index) hoveredIndex = null;
				}}
			>
				<span class="bar" aria-hidden="true"></span>
				{#if needsYouIds.includes(item.id)}
					<span class="ml-0.5 h-1.5 w-1.5 shrink-0 rounded-full bg-warning" data-needs-you aria-hidden="true"></span>
				{/if}
			</button>
		{/each}
	</div>
	{#if previewItem}
		<span
			class="preview"
			class:is-visible={hoveredIndex !== null}
			class:is-above={scrubbing}
			style="top: {previewTop}px; --preview-y: {previewTop}px" aria-hidden="true">
			<span class="preview-title">{previewItem.title}</span>
			{#if previewItem.preview}
				<span class="preview-body">{previewItem.preview}</span>
			{/if}
		</span>
	{/if}
</nav>
</div>

<style>
	/* As wide as the chat, for the rail to fit beside its text. */
	.turn-lane { position: absolute; inset: 0; z-index: 12; container: turn-lane / inline-size; pointer-events: none; }
	.turn-nav {
		position: absolute;
		left: 6px;
		/* `top` and `max-height` are set inline: vertically centred, see centreNav().
		   The height stops at the transcript's bottom, so a tall draft takes room from
		   the rail's bottom and the rail itself stays where it is (#1094). */
		--visible-height: var(--app-viewport-height, 100dvh);
		z-index: 12;
		display: flex;
		flex-direction: column;
		pointer-events: auto;
	}

	/* The way to turns a long chat has not loaded yet; shows with the rail. */
	.older-turns {
		flex: none;
		display: grid;
		place-items: center;
		width: 24px;
		height: 24px;
		color: var(--muted-foreground);
		border-radius: var(--radius-sm, 6px);
		opacity: 0;
		transition: opacity 180ms ease, color 120ms ease;
	}
	.older-turns svg { width: 14px; height: 14px; }
	.older-turns:hover { color: var(--foreground); }
	.older-turns:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.older-turns.failed { color: var(--destructive); opacity: 1; }
	.older-turns[aria-busy='true'] { cursor: progress; }
	.turn-nav:hover .older-turns,
	.turn-nav.is-focused .older-turns,
	.turn-nav.is-scrubbing .older-turns,
	.turn-nav.is-scrolling .older-turns,
	.turn-nav.needs-you .older-turns {
		opacity: 1;
	}

	/* At rest the rail is invisible: it answers to the pointer, to the keyboard
	   and to scrolling. A turn waiting on you keeps it up, since that dot is the
	   only sign of it here. */
	.turn-rail {
		opacity: 0;
		transition: opacity 180ms ease;
	}
	.turn-nav:hover .turn-rail,
	.turn-nav.is-focused .turn-rail,
	.turn-nav.is-scrubbing .turn-rail,
	.turn-nav.is-scrolling .turn-rail,
	.turn-nav.needs-you .turn-rail {
		opacity: 1;
	}

	.turn-rail::before,
	.turn-rail::after {
		content: '';
		flex: none;
		height: calc(10px - var(--rail-gap));
	}

	/* Ticks start at the top and never shrink: a centred, shrinking column is
	   what pushed the first turns off-screen in long sessions (#1378). */
	.turn-rail {
		position: relative;
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		--rail-gap: clamp(3px, calc(var(--visible-height) * 0.42 / var(--count, 4) - 2px), 9px);
		gap: var(--rail-gap);
		max-height: calc(var(--visible-height) * 0.56);
		min-height: 0;
		/* The 2px left pad (the nav sits at left: 0) keeps the focus ring
		   clear of the rail's horizontal clip. The 10px above and below the
		   ticks are the spacers below, not padding: padding would hold the
		   rail 20px tall even when a keyboard leaves no transcript at all. */
		padding: 0 12px 0 2px;
		overflow-x: hidden;
		overflow-y: auto;
		overscroll-behavior: contain;
		scrollbar-width: none;
		/* A finger on the rail scrubs it (see the script) rather than panning;
		   holding at an edge scrolls it. Wheel and trackpad are unaffected. */
		touch-action: none;
		-webkit-user-select: none;
		user-select: none;
		-webkit-touch-callout: none;
		mask-image: linear-gradient(to bottom, transparent 0, #000 0px, #000 100%, transparent 100%);
	}

	.turn-rail::-webkit-scrollbar {
		display: none;
	}

	/* Fade the edge that has more turns beyond it. Each state spells out its
	   mask rather than setting a custom property: custom properties inherit, so
	   toggling one here restyled every tick of a long history on each scroll. */
	.turn-rail.can-scroll-up {
		mask-image: linear-gradient(to bottom, transparent 0, #000 24px, #000 100%, transparent 100%);
	}

	.turn-rail.can-scroll-down {
		mask-image: linear-gradient(to bottom, transparent 0, #000 0px, #000 calc(100% - 24px), transparent 100%);
	}

	.turn-rail.can-scroll-up.can-scroll-down {
		mask-image: linear-gradient(to bottom, transparent 0, #000 24px, #000 calc(100% - 24px), transparent 100%);
	}

	.tick {
		position: relative;
		pointer-events: auto;
		display: flex;
		flex-shrink: 0;
		align-items: center;
		width: 28px;
		height: 10px;
		padding: 0;
		border: 0;
		background: transparent;
		cursor: pointer;
	}

	.bar {
		display: block;
		height: 1px;
		width: 10px;
		border-radius: 999px;
		background: color-mix(in oklch, var(--subtle-foreground) 55%, transparent);
		transform: translateX(calc(var(--proximity, 0) * 4px)) scaleX(calc(1 + var(--proximity, 0) * 0.8));
		transform-origin: left center;
		transition:
			background-color 180ms ease,
			transform 240ms cubic-bezier(0.22, 1, 0.36, 1),
			opacity 160ms ease;
	}

	.turn-nav:hover .tick:not(:hover):not(.is-current) .bar,
	.turn-nav.is-focused .tick:not(:focus-visible):not(.is-current) .bar {
		opacity: calc(0.42 + var(--proximity, 0) * 0.58);
	}

	.tick.is-current .bar {
		background: color-mix(in oklch, var(--foreground) 82%, transparent);
	}

	.tick:hover .bar,
	.tick.is-hovered .bar,
	.tick:focus-visible .bar {
		background: var(--foreground);
		height: 3px;
		transform: translateX(0) scaleX(2.2);
	}

	.tick:focus-visible {
		outline: none;
	}

	.tick:focus-visible .bar {
		box-shadow: 0 0 0 2px color-mix(in oklch, var(--ring) 70%, transparent);
	}

	.preview {
		position: absolute;
		left: 40px;
		width: min(320px, calc(100vw - 96px));
		padding: 10px 12px;
		border: 1px solid color-mix(in oklch, var(--border) 88%, transparent);
		border-radius: 12px;
		background: color-mix(in oklch, var(--popover) 96%, transparent);
		box-shadow: var(--shadow-m);
		backdrop-filter: var(--fx-rail-backdrop);
		-webkit-backdrop-filter: var(--fx-rail-backdrop);
		opacity: 0;
		pointer-events: none;
		transform: translate(-8px, -50%) scale(0.98);
		transform-origin: left center;
		transition:
			opacity 160ms ease,
			transform 180ms cubic-bezier(0.22, 1, 0.36, 1);
		z-index: 2;
		text-align: left;
	}

	.preview.is-visible {
		opacity: 1;
		transform: translate(0, -50%) scale(1);
	}

	/* During a touch scrub the thumb covers the space beside the tick, so the
	   preview rides above the finger instead, as far as the top of the rail
	   allows: over the first ticks there is no room left above them. */
	.preview.is-above {
		transform: translate(-8px, max(calc(-100% - 20px), calc(4px - var(--preview-y)))) scale(0.98);
		transform-origin: left bottom;
	}

	.preview.is-above.is-visible {
		transform: translate(0, max(calc(-100% - 28px), calc(4px - var(--preview-y)))) scale(1);
	}

	.preview-title {
		display: block;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 13px;
		font-weight: 600;
		letter-spacing: -0.015em;
		line-height: 1.3;
		color: var(--foreground);
	}

	.preview-body {
		display: -webkit-box;
		-webkit-line-clamp: 3;
		line-clamp: 3;
		-webkit-box-orient: vertical;
		overflow: hidden;
		margin-top: 4px;
		font-size: 12px;
		line-height: 1.45;
		color: var(--muted-foreground);
	}

	/* Mouse readers get a quiet gutter; keep the existing focus and touch
   scrub path visible, including pending-turn marks. */
  @media (hover: hover) and (pointer: fine) {
   .bar { background: color-mix(in oklch, var(--subtle-foreground) 35%, transparent); }
   .tick.is-current .bar { background: color-mix(in oklch, var(--foreground) 55%, transparent); }
   .tick:hover .bar, .tick:focus-visible .bar { background: var(--foreground); }
  }

	/* Compact and touch layouts: a narrower rail with taller tap targets. */
	/* Inside a phone's 16px transcript margin, so it never sits on the text. */
	@media (max-width: 640px) {
		.turn-nav { left: 0; }
		.turn-rail { padding-right: 0; }
		.tick { width: 16px; }
	}

	@media (max-width: 639px), (pointer: coarse) {
		.turn-rail {
			gap: 0;
			padding-right: 4px;
		}

		.tick {
			width: 20px;
			height: 16px;
		}

		.bar {
			width: 12px;
		}

		/* A smaller stretch so the hovered or focused bar fits the narrow rail. */
		.tick:hover .bar,
		.tick.is-hovered .bar,
		.tick:focus-visible .bar {
			transform: translateX(0) scaleX(1.6);
		}
	}

	/* A chat no wider than its text: the rail keeps to the 24px beside it. */
	@media (min-width: 640px) and (pointer: fine) {
		@container turn-lane (max-width: 868px) {
			.turn-nav { left: 0; }
			.turn-rail { padding-right: 0; }
			.tick { width: 20px; }
			.tick:hover .bar, .tick.is-hovered .bar, .tick:focus-visible .bar { transform: translateX(0) scaleX(1.6); }
			.preview { left: 28px; }
		}
	}

	/* A touch scrub is the touch stand-in for hover: the same dimming around
	   the tick under the finger. */
	.turn-nav.is-scrubbing .tick:not(.is-hovered):not(.is-current) .bar {
		opacity: calc(0.42 + var(--proximity, 0) * 0.58);
	}

	/* Touch browsers can hold :hover on the tick the finger landed on; only
	   the tick under the finger should read as lit. */
	.turn-nav.is-scrubbing .tick:hover:not(.is-hovered):not(.is-current) .bar {
		height: 1px;
		background: color-mix(in oklch, var(--subtle-foreground) 55%, transparent);
		transform: translateX(calc(var(--proximity, 0) * 4px)) scaleX(calc(1 + var(--proximity, 0) * 0.8));
	}

	/* No hover on touch: a tap navigates, so a preview or ripple would only
	   linger over the transcript the tap just moved. A scrub shows both while
	   the finger is down and drops them when it lifts. */
	@media (hover: none) {
		.turn-nav:not(.is-scrubbing) .preview {
			display: none;
		}

		.turn-nav:not(.is-scrubbing) .tick .bar,
		.turn-nav:not(.is-scrubbing) .tick:hover .bar,
		.turn-nav:not(.is-scrubbing) .tick.is-hovered .bar {
			transform: none;
		}

		/* Touch browsers keep :hover on the last tapped tick. Without this it
		   stays lit and dims the rest, so it reads as the current turn after
		   the reader scrolls away from it. */
		.turn-nav:not(.is-scrubbing):hover .tick:not(:hover):not(.is-current) .bar {
			opacity: 1;
		}

		.turn-nav:not(.is-scrubbing) .tick:hover:not(.is-current) .bar {
			height: 1px;
			background: color-mix(in oklch, var(--subtle-foreground) 55%, transparent);
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.bar,
		.turn-rail,
		.preview { transition: none; }
		.bar { transform: none; }
	}
</style>
