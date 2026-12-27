<script lang="ts">
	/**
	 * MobileAppLayout - the mobile app shell.
	 *
	 * Two layers. Home, the chat list (the same Sidebar the desktop shell docks),
	 * lies underneath; the shared MainPanel with a chat or a page lies on top and
	 * is out of sight while home is open. Both stay mounted, so going either way
	 * is instant and each keeps its place. `phoneHome.open` says which one is on
	 * screen, and Back order follows it (navigation/phone-home).
	 *
	 * Opening a chat flies its title from the row to the bar and Back flies it
	 * home again. A right swipe takes the page off home, following the finger.
	 * The state always changes first: no movement is waited for.
	 *
	 * The bar at the thumb (ThumbBar) is on home and on every page. In a chat the
	 * composer has its place.
	 */
	import { flushSync, onMount, tick, untrack } from 'svelte';
	import { layout, activeView, viewOwnsPanel, type ViewType } from '$lib/stores/layout.svelte';
	import type { AppShellProps } from '$lib/components/layout/app-shell';
	import { activeSession } from '$lib/stores/active-session';
	import { sessionListStatus, sessions } from '$lib/stores/app-data.svelte';
	import { announceUiReady } from '$lib/api/native-shell';
	import { liveBanners, notify } from '$lib/stores/notifications';
	import { phoneHome } from '$lib/navigation/phone-home.svelte';
	import { goHome, pushNewChatHistory, stepBack } from '$lib/services/session-navigation';
	import { flyText, play } from '$lib/motion/move';
	import { springs } from '$lib/motion/spring';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { phoneBack } from '$lib/components/settings/shell/BackRow.svelte';
	import MainPanel from '$lib/components/layout/MainPanel.svelte';
	import Sidebar from '$lib/components/layout/Sidebar.svelte';
	import NotificationDock from '$lib/components/NotificationDock.svelte';
	import CredentialStorageBanner from '$lib/components/CredentialStorageBanner.svelte';
	import AppTopBar from './AppTopBar.svelte';
	import PlacesSheet from './PlacesSheet.svelte';
	import ThumbBar from './ThumbBar.svelte';
	import WorkerName from '$lib/components/layout/places/WorkerName.svelte';
	import WorkerSwitcher from './WorkerSwitcher.svelte';
	import { canStartSwipe, completes, dragOffset, lockAxis } from './home-swipe';

	let {
		isAdmin,
		onNewSession,
		onSettledOpenSession,
		onOpenSession,
		onOpenFeature,
		onOpenSpotlight
	}: AppShellProps = $props();

	// The list is always an overlay on the mobile shell (never persisted).
	onMount(() => {
		layout.setSidebarOverlay(true);
	});

	const home = $derived(phoneHome.open);
	const onPage = $derived(viewOwnsPanel($activeView?.type));
	let homeRef = $state<HTMLElement | null>(null);
	let pageRef = $state<HTMLElement | null>(null);

	let placesOpen = $state(false);
	const workerLabelId = $props.id();
	let workerOpen = $state(false);
	let workerLabel = $state('');
	let workerNotable = $state<string | null>(null);
	let workerName = $state<string | null>(null);
	let workerTrouble = $state<string | null>(null);
	const worker = $derived({ name: workerName, trouble: workerTrouble, label: workerLabel, notable: workerNotable, labelId: workerLabelId, onOpen: () => (workerOpen = true) });

	// --- the app's loading surface ---------------------------------------------------
	// It covers this page until there is something to use: the list, or a chat's
	// words. A chat that takes its time is worth seeing as it is.
	const CHAT_WAIT_MS = 2500;
	let waited = $state(false);
	onMount(() => {
		const timer = setTimeout(() => (waited = true), CHAT_WAIT_MS);
		return () => clearTimeout(timer);
	});
	const useful = $derived(home ? $sessionListStatus !== 'loading' || $sessions.length > 0
		: onPage || waited || !($activeSession.isRestoringSession || $activeSession.isLoadingSession));
	$effect(() => { if (useful) announceUiReady(); });

	// --- places -----------------------------------------------------------------
	/** New chat over home or an open chat: Back returns there. */
	function newChat() {
		pushNewChatHistory();
		onNewSession();
	}

	const wordsOfNewChat = () => pageRef?.querySelector<HTMLElement>('[data-message-editor] [contenteditable="true"]') ?? null;
	/** The words of "Ask anything" in the bar, for the flight there and back. */
	const wordsOfBar = () => homeRef?.querySelector<HTMLElement>('[data-thumb-bar] .ask > span') ?? null;
	/**
	 * "Ask anything": the words grow out of the bar into the page and the keyboard
	 * comes up at once. The focus has to happen inside the tap itself: iOS and
	 * Android show the keyboard for nothing later.
	 */
	function ask(start: () => void) {
		const words = wordsOfBar();
		start();
		flushSync();
		const editor = wordsOfNewChat();
		if (editor) editor.focus({ preventScroll: true });
		else void tick().then(() => wordsOfNewChat()?.focus({ preventScroll: true }));
		if (words) void flyText(words, wordsOfNewChat);
	}

	/** A place from the menu: its name goes on to be the page's title. */
	function openPlace(feature: ViewType, name: HTMLElement) {
		onOpenFeature(feature);
		void flyText(name, () => {
			const title = pageRef?.querySelector<HTMLElement>('.tb-title:not(.sr-only)');
			return title?.textContent === name.textContent ? title : null;
		});
		lift(name);
	}

	const back = $derived(phoneBack.onclick
		? { label: phoneBack.label, go: phoneBack.onclick }
		: { go: stepBack });

	// --- Undo in the bar ----------------------------------------------------------
	const undoable = $derived(home ? $liveBanners.find((b) => b.action?.label === 'Undo' && !b.secondaryAction) ?? null : null);
	const notice = $derived(undoable && {
		text: undoable.message,
		undo: () => {
			undoable.action?.onClick();
			notify.dismissLive(undoable.id);
		}
	});

	// --- home and page change places ----------------------------------------------
	// One screen clears before the other comes in, so two texts never mix; the
	// title in flight carries the eye across.
	const GOES: Keyframe[] = [{ opacity: 1, visibility: 'visible' }, { opacity: 0, visibility: 'visible', offset: 0.45 }, { opacity: 0, visibility: 'visible' }];
	const COMES: Keyframe[] = [{ opacity: 0 }, { opacity: 0, offset: 0.4 }, { opacity: 1 }];

	/** The words in flight are not also where they left. */
	const lift = (title: HTMLElement) => play(title, [{ opacity: 0 }, { opacity: 0 }], { spring: springs.quick });

	/** The swipe already moved the page off: nothing else has to. */
	let swept = false;
	const rowTitle = (id: string | null | undefined) =>
		(id && [...(homeRef?.querySelectorAll<HTMLElement>('[data-session-card]') ?? [])].find((row) => row.dataset.sessionCard === id)?.querySelector<HTMLElement>('.title')) || null;
	const barTitle = () => pageRef?.querySelector<HTMLElement>('.chev-title') ?? null;
	const inView = (el: HTMLElement | null) => {
		const at = el?.getBoundingClientRect();
		return at && at.bottom > 0 && at.top < window.innerHeight ? el : null;
	};

	let wasHome = untrack(() => phoneHome.open);
	$effect(() => {
		const now = home;
		if (now === wasHome) return;
		wasHome = now;
		untrack(() => {
			const chatId = onPage ? null : $activeSession.sessionId;
			moveFocus(now);
			if (swept) {
				swept = false;
				return;
			}
			const row = inView(rowTitle(chatId));
			if (now) {
				const title = barTitle();
				if (title && row) {
					void flyText(title, () => row);
					lift(title);
				}
				// An untouched new chat goes back into the bar it grew out of.
				const words = chatId || onPage ? null : wordsOfNewChat();
				if (words && !words.textContent?.trim()) void flyText(words, wordsOfBar, { text: 'Ask anything' });
				play(pageRef, GOES, { spring: springs.quick });
				play(homeRef, COMES, { spring: springs.quick });
			} else {
				if (row) {
					void flyText(row, () => { const title = barTitle(); return title?.textContent === row.textContent ? title : null; });
					lift(row);
				}
				play(homeRef, GOES, { spring: springs.quick });
				play(pageRef, COMES, { spring: springs.quick });
			}
		});
	});

	/** Focus goes with the screen: a hidden layer never keeps it, and a field that took it does. */
	function moveFocus(toHome: boolean) {
		void tick().then(() => {
			const at = document.activeElement;
			const [shown, target] = toHome ? [homeRef, '[data-home-title]'] : [pageRef, '.tb-home, [data-thumb-bar] .back'];
			if (!shown || phoneHome.open !== toHome || (at && at !== document.body && !(toHome ? pageRef : homeRef)?.contains(at))) return;
			shown.querySelector<HTMLElement>(target)?.focus({ preventScroll: true });
		});
	}

	// --- The bar's rule -------------------------------------------------------------
	let ruled = $state(false);
	/** What scrolls under the bar. A short transcript can scroll a few pixels: not worth a rule. */
	let scroller = $state.raw<HTMLElement | null>(null);
	const underBar = () => !!scroller?.offsetParent && scroller.scrollTop > 8;
	const place = $derived(`${$activeView?.type}:${$activeView?.itemId ?? ''}:${$activeSession.sessionId}`);
	$effect(() => {
		void place;
		// Another place may have no scrolling of its own; the same one may be scrolled already.
		void tick().then(() => (ruled = underBar()));
	});
	// A transcript that is replaced or hidden sends no scroll event: its size says so.
	$effect(() => {
		if (!scroller || typeof ResizeObserver === 'undefined') return;
		const seen = new ResizeObserver(() => (ruled = underBar()));
		seen.observe(scroller);
		return () => seen.disconnect();
	});
	function onPageScroll(event: Event) {
		const el = event.target;
		if (!(el instanceof HTMLElement) || el.clientHeight < 240) return;
		scroller = el;
		ruled = underBar();
	}

	// --- A page's bar steps aside for the keyboard ------------------------------------
	let typing = $state(false);
	let tallest = 0;
	function watchKeyboard() {
		const height = window.visualViewport?.height ?? window.innerHeight;
		const at = document.activeElement;
		tallest = Math.max(tallest, height);
		typing = height < tallest * 0.8 && at instanceof HTMLElement && at.matches('input, textarea, [contenteditable="true"]');
	}
	$effect(() => {
		const turned = () => { tallest = 0; };
		watchKeyboard();
		window.visualViewport?.addEventListener('resize', watchKeyboard);
		window.addEventListener('resize', watchKeyboard);
		window.addEventListener('orientationchange', turned);
		return () => {
			window.visualViewport?.removeEventListener('resize', watchKeyboard);
			window.removeEventListener('resize', watchKeyboard);
			window.removeEventListener('orientationchange', turned);
		};
	});

	// --- Swipe home -------------------------------------------------------------------
	interface Swipe { id: number; x0: number; y0: number; locked: boolean; lastX: number; lastT: number; velocity: number }
	let swipe: Swipe | null = null;
	/** The page's offset while a finger drags it; null otherwise. */
	let dragX = $state<number | null>(null);
	let width = $state(typeof window === 'undefined' ? 400 : window.innerWidth);

	function touchStart(e: TouchEvent) {
		if (e.touches.length !== 1) { endSwipe(false); return; }
		if (swipe || phoneHome.open || !(e.target instanceof Node) || !pageRef?.contains(e.target) || !canStartSwipe(e.target)) return;
		const touch = e.touches[0];
		width = window.innerWidth || width;
		swipe = { id: touch.identifier, x0: touch.clientX, y0: touch.clientY, locked: false, lastX: touch.clientX, lastT: e.timeStamp || performance.now(), velocity: 0 };
	}

	function touchMove(e: TouchEvent) {
		const current = swipe;
		if (!current) return;
		const touch = Array.from(e.touches).find((t) => t.identifier === current.id);
		if (!touch || e.touches.length !== 1) { endSwipe(false); return; }
		const dx = touch.clientX - current.x0;
		if (!current.locked) {
			const lock = lockAxis(dx, touch.clientY - current.y0);
			if (lock === null) return;
			if (!lock || !e.cancelable) { swipe = null; return; }
			current.locked = true;
		}
		e.preventDefault();
		const now = e.timeStamp || performance.now();
		const dt = now - current.lastT;
		if (dt > 0) current.velocity = 0.7 * ((touch.clientX - current.lastX) / dt) + 0.3 * current.velocity;
		current.lastX = touch.clientX;
		current.lastT = now;
		dragX = dragOffset(dx, width);
	}

	function endSwipe(release: boolean) {
		const current = swipe;
		const from = dragX;
		swipe = null;
		dragX = null;
		if (!current?.locked || from === null) return;
		const leaves = release && completes(from, current.velocity, width);
		const seen = { visibility: 'visible' };
		if (leaves) {
			swept = true;
			goHome();
		}
		play(pageRef, [{ ...seen, transform: `translateX(${from}px)` }, { ...seen, transform: `translateX(${leaves ? width : 0}px)` }], { spring: springs.quick });
		play(homeRef, [{ ...seen, transform: `translateX(${under(from)}px)` }, { ...seen, transform: `translateX(${under(leaves ? width : 0)}px)` }], { spring: springs.quick });
	}
	/** Home follows from a little to the left, so the page visibly lifts off it. */
	const under = (x: number) => Math.round((x - width) * 0.22);

	$effect(() => {
		const end = (e: TouchEvent) => { if (swipe) endSwipe(e.touches.length === 0); };
		const cancel = () => endSwipe(false);
		window.addEventListener('touchstart', touchStart, { capture: true, passive: true });
		window.addEventListener('touchmove', touchMove, { passive: false });
		window.addEventListener('touchend', end);
		window.addEventListener('touchcancel', cancel);
		return () => {
			window.removeEventListener('touchstart', touchStart, true);
			window.removeEventListener('touchmove', touchMove);
			window.removeEventListener('touchend', end);
			window.removeEventListener('touchcancel', cancel);
		};
	});
</script>

<div class="app-shell mobile">
	<CredentialStorageBanner />
	<div class="app-body">
		<div
			class="layer home-layer"
			class:shown={home || dragX !== null}
			bind:this={homeRef}
			inert={!home}
			style:transform={dragX === null ? undefined : `translateX(${under(dragX)}px)`}
			use:obscuresTranscript={home}
		>
			<Sidebar
				{isAdmin}
				drawerOpen={home}
				onNewSession={newChat}
				{onSettledOpenSession}
				{onOpenSession}
				{onOpenFeature}
				onOpenUpdates={worker.onOpen}
			>
				{#snippet homeBar({ ask: start, askLabel }: { ask: () => void; askLabel: string })}
					<ThumbBar
						onMenu={() => (placesOpen = true)}
						onMenuClose={() => (placesOpen = false)}
						menuOpen={placesOpen}
						ask={{ label: askLabel, go: () => ask(start) }}
						onSearch={() => onOpenSpotlight()}
						{notice}
					/>
				{/snippet}
				{#snippet homeNote()}
					<!-- The menu names the worker; home says only that something is wrong with it. -->
					{#if worker.name && worker.trouble}<div class="worker-line"><WorkerName {worker} /></div>{/if}
				{/snippet}
			</Sidebar>
			{#if home}<div class="home-alerts"><NotificationDock omit={undoable?.id} /></div>{/if}
		</div>

		<div
			class="layer page-layer"
			class:shown={!home}
			class:dragging={dragX !== null}
			bind:this={pageRef}
			inert={home}
			style:transform={dragX === null ? undefined : `translateX(${dragX}px)`}
			onscrollcapture={onPageScroll}
			onfocusin={watchKeyboard}
			onfocusout={watchKeyboard}
		>
			<MainPanel {onOpenSession} navigationOverlayOpen={home}>
				{#snippet header(ctx)}
					<AppTopBar
						onHome={goHome}
						{ruled}
						{worker}
						hideGlobalStt={ctx.isSessionView || ctx.embedded}
						actions={ctx.isSessionView && !ctx.subagentChat ? ctx.headerActions : undefined}
					/>
				{/snippet}
			</MainPanel>
			{#if onPage && !typing}
				<div class="page-dock"><ThumbBar onMenu={() => (placesOpen = true)} onMenuClose={() => (placesOpen = false)} menuOpen={placesOpen} {back} /></div>
			{/if}
		</div>
	</div>
</div>
<WorkerSwitcher {isAdmin} labelId={workerLabelId} bind:open={workerOpen} bind:label={workerLabel} bind:notable={workerNotable} bind:name={workerName} bind:trouble={workerTrouble} />
<PlacesSheet open={placesOpen} {isAdmin} {worker} onClose={() => (placesOpen = false)} onOpen={openPlace} />

<style>
	.app-shell {
		display: flex;
		flex-direction: column;
		width: 100%;
		height: 100vh;
		height: 100dvh;
		/* visualViewport.height — tracks the virtual keyboard, unlike dvh */
		height: var(--app-viewport-height, 100dvh);
		background: var(--background);
		overflow: hidden;
	}

	.app-body {
		position: relative;
		flex: 1;
		min-height: 0;
		min-width: 0;
		overflow: hidden;
	}

	/* The layer out of sight keeps its layout (so its scroll place) and paints nothing. */
	.layer { position: absolute; inset: 0; display: flex; flex-direction: column; min-width: 0; background: var(--background); visibility: hidden; }
	.layer.shown { visibility: visible; }
	.page-layer { z-index: 1; touch-action: pan-y; }
	.page-layer > :global(.main-panel) { flex: 1; height: auto; }
	.page-layer.dragging { box-shadow: 0 0 40px color-mix(in oklab, black 18%, transparent); }
	.page-dock { flex: none; padding-top: 8px; background: var(--background); }
	.home-alerts { position: absolute; inset: env(safe-area-inset-top, 0px) 0 0; z-index: 9; pointer-events: none; }
	/* The voice island has its own line over home's first row, never on it. */
	.home-layer :global(.home-head) { transition: padding-top var(--dur-move) var(--spring-move); }
	.home-layer:has(.home-alerts :global(.island)) :global(.home-head) { padding-top: 60px; }
	@media (prefers-reduced-motion: reduce) { .home-layer :global(.home-head) { transition: none; } }
	.worker-line { margin: 4px 0 -14px; }
</style>
