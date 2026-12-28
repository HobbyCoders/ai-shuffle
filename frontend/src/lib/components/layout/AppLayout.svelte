<script lang="ts">
	/**
	 * AppLayout - the desktop app shell (Studio Noir)
	 *
	 * The worker-served web UI renders this shell in every browser, at any
	 * window width: one base plane (`--sidebar`) carries the inbox (Sidebar), and
	 * the main panel is a card lying on it (from 768px; below that the page is
	 * full-bleed). Pages open from the menu in its Ask bar (DeskMenu). The side
	 * panel then holds the page's own list in place of the chats, search takes the
	 * same place, and the bar stays at the foot with a way back.
	 *
	 * The side panel hides (Ctrl+B or its own button) and its collapsed state
	 * persists via the layout store. The card then fills the window, and one small
	 * control (PanelControl) brings the panel back. In a narrow window the panel is
	 * an overlay that starts hidden, so the card keeps the full width.
	 *
	 * The mobile shell (compact app bar + slide-in drawer) is not part of this
	 * build: it is the mobile app's own layout in `mobile/src/shell`, which
	 * wraps the same MainPanel. See docs/mobile-desktop-ui-split.md.
	 */
	import { onMount, onDestroy, tick, untrack } from 'svelte';
	import { activeView, layout, sidebarCollapsed, viewOwnsPanel, VIEW_TITLES } from '$lib/stores/layout.svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { pageRoom, sidePanel } from '$lib/stores/view-panel.svelte';
	import { backToChats } from '$lib/services/session-navigation';
	import { activeSession } from '$lib/stores/active-session';
	import { showResult } from '$lib/stores/session/unread-results';
	import MainPanel from './MainPanel.svelte';
	import Sidebar from './Sidebar.svelte';
	import PanelControl, { type PanelBadge } from './PanelControl.svelte';
	import DeskMenu from './places/DeskMenu.svelte';
	import './menu-motion.css';
	import { cardSpot, slideCard, type CardSpot } from './shell-motion';
	import { play, settled } from '$lib/motion/move';
	import { broadcastDialog } from '$lib/stores/broadcast-dialog.svelte';
	import CredentialStorageBanner from '../CredentialStorageBanner.svelte';
	import ClaudeReloginBanner from '../ClaudeReloginBanner.svelte';
	import FirstCopyBanner from '../FirstCopyBanner.svelte';
	import PeerTerminalRequestBanner from '../terminal/PeerTerminalRequestBanner.svelte';

	interface Props {
		isAdmin?: boolean;
		onNewSession: () => void;
		onSettledOpenSession: () => void;
		onOpenSession: (sessionId: string) => void;
		onOpenFeature: (type: ViewType, itemId?: string | null) => void;
		onOpenSpotlight?: () => void;
	}

	let {
		isAdmin = false,
		onNewSession,
		onSettledOpenSession,
		onOpenSession,
		onOpenFeature,
		onOpenSpotlight
	}: Props = $props();

	/** Window is too narrow for a docked sidebar. */
	let narrow = $state(false);
	/** Wide enough for the card on its plane. */
	let carded = $state(false);
	let viewportWidth = $state(0);
	let workspaceStart = $state<HTMLDivElement>();

	// --- resizable sidebar ---------------------------------------------------
	// Matches the layout store's clamp.
	const WIDTH_MIN = 280;
	const WIDTH_MAX = 440;
	const WIDTH_DEFAULT = 384;
	let sidebarWidth = $state(layout.current.sidebarWidth);
	let resizing = $state(false);
	$effect(() => { if (!resizing) sidebarWidth = $layout.sidebarWidth; });
	function persistWidth() { layout.setSidebarWidth(sidebarWidth); }

	function startResize(e: PointerEvent) {
		e.preventDefault();
		resizing = true;
		const startX = e.clientX;
		const startWidth = sidebarWidth;

		const move = (ev: PointerEvent) => {
			sidebarWidth = Math.min(WIDTH_MAX, Math.max(WIDTH_MIN, startWidth + ev.clientX - startX));
		};
		const up = () => {
			resizing = false;
			persistWidth();
			window.removeEventListener('pointermove', move);
			window.removeEventListener('pointerup', up);
		};
		window.addEventListener('pointermove', move);
		window.addEventListener('pointerup', up);
	}

	function resetWidth() {
		sidebarWidth = WIDTH_DEFAULT;
		persistWidth();
	}

	// The sidebar is an overlay (collapsed by default, not persisted) only
	// while the window is narrow.
	let overlayApplied: boolean | null = null;
	function syncOverlay() {
		viewportWidth = window.innerWidth;
		carded = viewportWidth >= 768;
		narrow = !carded || viewportWidth - sidebarWidth < 480;
		if (narrow === overlayApplied) return;
		overlayApplied = narrow;
		layout.setSidebarOverlay(narrow);
	}

	$effect(() => { sidebarWidth; if (viewportWidth) syncOverlay(); });
	onMount(() => {
		syncOverlay();
		window.addEventListener('resize', syncOverlay);
	});

	onDestroy(() => {
		showResult(null);
		pageRoom.width = 0;
		if (typeof window !== 'undefined') {
			window.removeEventListener('resize', syncOverlay);
		}
	});

	// A chat on screen is read, however the user got to it (Back, the palette)
	// and whether or not the list is mounted to notice: a narrow window
	// unmounts the list when it closes.
	let docVisible = $state(typeof document === 'undefined' || document.visibilityState === 'visible');
	$effect(() => {
		const id = $activeSession.sessionId;
		showResult(id && docVisible && !viewOwnsPanel($activeView?.type) ? id : null);
	});

	/** A full page (Settings, Notes…) is in the card, not a chat. */
	const onPage = $derived(viewOwnsPanel($activeView?.type));
	/** Search brings a hidden panel out for as long as it is open. */
	const panelHidden = $derived($sidebarCollapsed && !sidePanel.searching);
	const showSidebar = $derived(carded || !panelHidden);
	/** What the panel holds. A window without room for it keeps a page's list in the card. */
	const panelView = $derived(sidePanel.searching ? 'search' : onPage && !narrow ? 'page' : 'chats');
	$effect.pre(() => { sidePanel.open = !$sidebarCollapsed && !narrow; });
	// Hiding the panel hides search with it.
	let wasCollapsed = untrack(() => $sidebarCollapsed);
	$effect(() => {
		const now = $sidebarCollapsed, was = wasCollapsed;
		wasCollapsed = now;
		if (now && !was) untrack(() => sidePanel.closeSearch?.());
	});
	/** Narrow window: the open sidebar floats over the main panel. */
	const sidebarFloating = $derived(!panelHidden && narrow);
	const slotWidth = $derived(panelHidden || narrow ? 0 : sidebarWidth);
	$effect(() => { if (viewportWidth) pageRoom.width = viewportWidth - slotWidth; });

	// --- the page menu ---------------------------------------------------------
	let menuAnchor = $state<HTMLElement | null>(null);
	let sidebar = $state<{ checkForUpdates: () => void }>();
	let canCheck = $state(false);
	let badge = $state<PanelBadge | null>(null);
	const openMenu = (button: HTMLElement) => { menuAnchor = button; };
	const closeMenu = () => { menuAnchor = null; };

	// "Message all active chats" lives in the sidebar: show it when the
	// command palette asks for the dialog while the sidebar is collapsed.
	$effect(() => {
		if (broadcastDialog.open && broadcastDialog.hosts === 0) layout.setSidebarCollapsed(false);
	});

	// --- opening and closing the list ------------------------------------------
	// Docked: the card's edge slides over the list. Narrow window: the list
	// slides in from the window's edge. The list stays painted while it leaves;
	// nothing waits for that.
	let listLeaving = $state(false);
	let listWas: { collapsed: boolean; narrow: boolean; carded: boolean } | null = null;
	let cardBefore: CardSpot | null = null;
	let listMove = 0;
	$effect.pre(() => {
		const now = { collapsed: panelHidden, narrow, carded };
		untrack(() => {
			const was = listWas;
			listWas = now;
			cardBefore = null;
			if (was && was.collapsed !== now.collapsed) keepFocus(now.collapsed);
			if (!was || !was.carded || !now.carded || was.narrow !== now.narrow || was.collapsed === now.collapsed) return;
			cardBefore = cardSpot(bodyEl);
			listLeaving = now.collapsed;
			void tick().then(() => moveList(now.narrow, now.collapsed));
		});
	});
	/** The button that hid or showed the panel goes with it: its counterpart takes the focus. */
	function keepFocus(hiding: boolean) {
		const held = document.activeElement;
		// Search brought the panel out, and takes the caret itself.
		if (!hiding && sidePanel.searching) return;
		if (!held || !bodyEl?.querySelector(hiding ? '.sidebar-slot' : '[data-panel-control]')?.contains(held)) return;
		void tick().then(() => bodyEl?.querySelector<HTMLElement>(hiding ? '[data-show-panel]' : '[data-hide-panel]')?.focus({ preventScroll: true }));
	}
	async function moveList(floats: boolean, leaving: boolean) {
		const move = ++listMove;
		if (!bodyEl) return;
		if (floats) {
			const plane = bodyEl.querySelector('.sidebar-slot .panel-plane');
			const away = { transform: 'translateX(-100%)' }, home = { transform: 'none' };
			await settled(play(plane, leaving ? [home, away] : [away, home]));
		} else await slideCard(bodyEl, cardBefore);
		if (move === listMove) listLeaving = false;
	}

	function closeFloatingSidebar() {
		sidePanel.closeSearch?.();
		if (sidebarFloating) layout.setSidebarCollapsed(true);
	}

	// --- skip link -------------------------------------------------------------
	// The first Tab stop: jumps past every sidebar row to the chat
	// composer, or to the main panel when a page other than the chat is open.
	let bodyEl = $state<HTMLDivElement>();
	function focusComposer(): boolean {
		const composer = bodyEl?.querySelector<HTMLElement>('.chat-row [data-message-editor] .ProseMirror');
		composer?.focus();
		return !!composer && document.activeElement === composer;
	}
	/** A new chat asked for here takes the caret once its page is there, unless the user has gone elsewhere. */
	function startWriting() {
		const from = document.activeElement;
		let frames = 40;
		const look = () => {
			const held = document.activeElement;
			if (held !== from && held !== document.body) return;
			if (onPage || $activeSession.sessionId || !focusComposer()) { if (frames-- > 0) requestAnimationFrame(look); }
		};
		requestAnimationFrame(look);
	}
	async function skipToMain(e: MouseEvent) {
		e.preventDefault();
		// A floating drawer would cover where focus lands.
		if (sidebarFloating) {
			closeFloatingSidebar();
			await tick();
		}
		if (focusComposer()) return;
		// No composer to type in (a page other than the chat, or a chat that
		// cannot take a message): land at the start of the main panel instead.
		const main = bodyEl?.querySelector<HTMLElement>('.main-panel');
		if (!main) return;
		if (!main.hasAttribute('tabindex')) main.tabIndex = -1;
		main.focus();
	}
	// Navigating from a floating sidebar dismisses it.
	const sidebarNav = $derived({
		onNewSession: () => { onNewSession(); closeFloatingSidebar(); startWriting(); },
		onSettledOpenSession: () => { onSettledOpenSession(); closeFloatingSidebar(); },
		onOpenSession: (id: string) => { onOpenSession(id); closeFloatingSidebar(); },
		onOpenFeature: (type: ViewType, itemId?: string | null) => { onOpenFeature(type, itemId); closeFloatingSidebar(); },
		onOpenSpotlight: onOpenSpotlight ? () => { if (sidePanel.searching) sidePanel.closeSearch?.(); else onOpenSpotlight?.(); } : undefined
	});
</script>

<svelte:document onvisibilitychange={() => (docVisible = document.visibilityState === 'visible')} />

<div class="app-shell" class:narrow class:carded class:panel-hidden={!sidebarFloating && panelHidden}>
	<a class="skip-link" href="#main-content" onclick={skipToMain}>Skip to main content</a>
	<CredentialStorageBanner />
	<ClaudeReloginBanner />
	<PeerTerminalRequestBanner />

	<!-- Start Tab at Workspace after transcript completion, without making empty space clickable. -->
	<div class="sr-only pointer-events-none" role="group" aria-label="Start of workspace" tabindex="-1" bind:this={workspaceStart}></div>
	<div class="app-body" bind:this={bodyEl}>
		{#if sidebarFloating}
			<!-- svelte-ignore a11y_no_static_element_interactions, a11y_click_events_have_key_events -->
			<div class="sidebar-scrim" onclick={closeFloatingSidebar}></div>
		{/if}
		{#if showSidebar}
			<div
				class="sidebar-slot"
				class:floating={narrow}
				class:tucked={panelHidden}
				class:leaving={listLeaving}
				style:--panel-width={`${sidebarWidth}px`}
				style:width={`${slotWidth}px`}
			>
				<Sidebar
					bind:this={sidebar}
					bind:badge
					bind:canCheck
					{isAdmin}
					onNewSession={sidebarNav.onNewSession}
					onSettledOpenSession={sidebarNav.onSettledOpenSession}
					onOpenSession={sidebarNav.onOpenSession}
					onOpenSpotlight={sidebarNav.onOpenSpotlight}
					menuOpen={menuAnchor !== null}
					onMenu={openMenu}
					onMenuClose={closeMenu}
					view={panelView}
					holdsLists={carded && !narrow}
					onBack={() => (sidePanel.searching ? sidePanel.closeSearch?.() : backToChats())}
				/>
				{#if !sidebarFloating && !panelHidden}
					<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
					<div
						class="resize-handle"
						class:active={resizing}
						role="separator"
						aria-orientation="vertical"
						aria-label="Resize sidebar"
						title="Drag to resize · double-click to reset"
						onpointerdown={startResize}
						ondblclick={resetWidth}
					></div>
				{/if}
			</div>
		{/if}

		{#if onPage && !sidebarFloating}
			<!-- A page without a top bar: the desktop window drags by its blank strip. Before
			     the page's own controls, since the later region wins (app.css); gone while
			     the list floats over it. -->
			<div class="drag-strip" aria-hidden="true" style:left={`${slotWidth + 1}px`}></div>
		{/if}
		<MainPanel {onOpenSession} hideTopBar={onPage} />
		{#if panelHidden}
			<!-- After the main panel: its top bar drags the desktop window, and the later region wins.
			     Without room for its index beside the card, Settings has its own way back there. -->
			<PanelControl
				badge={carded ? badge : null}
				page={onPage && !narrow ? VIEW_TITLES[$activeView!.type] ?? null : null}
				onBack={onPage && !(narrow && $activeView?.type === 'settings') ? backToChats : null}
				menuOpen={menuAnchor !== null}
				onShow={() => layout.setSidebarCollapsed(false)}
				onMenu={openMenu}
				onMenuClose={closeMenu}
				onNew={sidebarNav.onNewSession}
				onSearch={sidebarNav.onOpenSpotlight}
			/>
		{/if}
		<DeskMenu
			anchor={menuAnchor}
			{isAdmin}
			onClose={closeMenu}
			onOpen={(type) => sidebarNav.onOpenFeature(type)}
			onCheckUpdates={isAdmin && canCheck ? () => sidebar?.checkForUpdates() : null}
		/>
	</div>
	<!-- The minimized transcript chip takes its own space below the chat controls. -->
	<FirstCopyBanner completionFocusTarget={workspaceStart} />
</div>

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

	/* From 768px: one base plane fills the window and the main panel is a card
	   on it. Banners lie on the base above and below the card. */
	.app-shell.carded {
		--card-gap: 8px;
		--card-radius: min(14px, calc(var(--radius) * 1.7));
		--card-edge: var(--float-edge), 0 1px 3px color-mix(in oklch, black 5%, transparent);
		background: var(--sidebar);
	}
	.carded > .app-body > :global(.main-panel) {
		height: auto;
		/* The hairline lies outside the box. 1px keeps its left side clear of the
		   side panel, which would cover all of it but the corners; the right side
		   gives the pixel back, so a centred column stays on whole pixels. */
		margin: var(--card-gap) calc(var(--card-gap) - 1px) var(--card-gap) 1px;
		border-radius: var(--card-radius);
		box-shadow: var(--card-edge);
	}
	.carded .sidebar-slot { border-right: 0; }
	/* No panel beside it: the card has the plane's margin on every side. */
	.carded > .app-body > .sidebar-slot:is(.tucked, .floating) ~ :global(.main-panel) { margin-left: var(--card-gap); }
	/* In the desktop app the OS paints its window buttons as an opaque block in
	   the window's top right corner. The card runs to the window's edges, so that
	   block (desktop.ts gives it the card's colour) lies on the card and not across
	   its corner; with the list away, the card is the window. */
	:global(html.desktop) .carded > .app-body > :global(.main-panel) { margin: 0 -1px 0 1px; border-radius: var(--card-radius) 0 0 var(--card-radius); }
	:global(html.desktop) .carded > .app-body > .sidebar-slot:is(.tucked, .floating) ~ :global(.main-panel) { margin-left: 0; border-radius: 0; }
	:global(html.desktop) .carded > .app-body > :global(.main-panel.no-bar)::before { content: ''; flex: none; height: var(--titlebar-height); }
	:global(html.desktop) .drag-strip { position: absolute; top: 0; right: 0; height: var(--titlebar-height); pointer-events: none; -webkit-app-region: drag; }

	/* While the edge slides, the skin is the card's surface and the card is
	   clipped to it (shell-motion.ts). */
	.app-body > :global(.card-skin) { position: absolute; z-index: 1; background: var(--background); box-shadow: var(--card-edge); pointer-events: none; }
	/* The top bar's rule, for the part of the card the bar does not reach while the list opens. */
	.app-body > :global(.card-skin.ruled)::before { content: ''; position: absolute; inset: 51px 0 auto; height: 1px; background: var(--border); }
	:global(html.desktop) .app-body > :global(.card-skin.ruled)::before { top: var(--titlebar-height); }
	.app-body:global(.card-sliding) > :global(.main-panel) { position: relative; z-index: 2; overflow: visible; box-shadow: none; }
	/* The chat starts from where it stood, past the edge the card will have: only
	   the card's own edge may cut it. Its scrollbar, which belongs at the card's
	   end, is not drawn on the way. */
	.app-body:global(.card-sliding) :global(.main-content) { overflow: visible; }
	.app-body:global(.card-sliding) :global(.msg-scroll) { scrollbar-color: transparent transparent; }
	.app-body:global(.card-sliding) :global(.msg-scroll::-webkit-scrollbar-thumb) { background: transparent; }

	/* Off screen until it takes keyboard focus; the global focus ring marks it. */
	.skip-link {
		position: fixed;
		top: 8px;
		left: 8px;
		/* Above the floating sidebar (42) and modal dialogs (50) while focused. */
		z-index: 60;
		padding: 6px 12px;
		border: 1px solid var(--border);
		border-radius: var(--radius-control);
		background: var(--popover);
		color: var(--popover-foreground);
		font-size: var(--fs-small);
		font-weight: 500;
		text-decoration: none;
		transform: translateY(calc(-100% - 16px));
	}
	/* The shadow only while shown: it reaches past the box, so a hidden link
	   would leave a faint band across the top of every page. */
	.skip-link:focus { transform: none; box-shadow: var(--shadow-m); }

	.app-body {
		position: relative;
		flex: 1;
		min-height: 0;
		min-width: 0;
		display: flex;
		overflow: hidden;
	}

	/* The panel keeps its width whatever its slot has, so nothing in it reflows
	   while it leaves, and the card slides over it. */
	.sidebar-slot { position: relative; flex: none; min-height: 0; border-right: 1px solid var(--sidebar-border); }
	.sidebar-slot > :global(.sidebar) { position: absolute; inset: 0 auto 0 0; width: var(--panel-width); max-width: 100vw; }
	.sidebar-slot.tucked { border-right: 0; }
	.sidebar-slot.tucked:not(.leaving) > :global(.sidebar) { width: 0; }
	.sidebar-slot.tucked:not(.leaving) :global(.panel-plane > .col) { display: none; }

	/* Narrow window: the panel floats over the main panel instead of squeezing it. */
	.sidebar-slot.floating {
		position: absolute;
		inset: 0 auto 0 0;
		/* Above the top bar (40), below modal dialogs (50). */
		z-index: 42;
		border-right: 0;
	}
	.sidebar-slot.floating > :global(.sidebar) { background: none; }
	.sidebar-slot.floating :global(.panel-plane) { background: var(--sidebar); }
	.carded .sidebar-slot.floating :global(.panel-plane) { border-radius: 0 var(--card-radius) var(--card-radius) 0; }
	.sidebar-slot.floating:is(:not(.tucked), .leaving) :global(.panel-plane) { box-shadow: var(--float-edge), var(--float-shadow); }

	/* The hidden panel's control: over the card's corner, with the page's own
	   header kept clear of it: where a line beside it may start, where a page may
	   start under it, and the middle of a line beside it. */
	.app-shell { --shell-left: 8px; }
	.app-shell.panel-hidden { --shell-lead: calc(var(--shell-left) + 152px); --shell-top: 56px; --shell-line: 27px; }
	.app-body > :global(.panel-control) { top: 8px; left: var(--shell-left); }
	.carded > .app-body > :global(.panel-control) { top: calc(var(--card-gap) + 6px); left: calc(var(--card-gap) + var(--shell-left)); }
	:global(html.desktop) .carded > .app-body > :global(.panel-control) { top: 6px; left: var(--shell-left); }
	.panel-hidden :global(.main-panel > .topbar) { padding-left: var(--shell-lead); }
	/* A chat's large title starts below it where the column lies under it: the
	   column (740px) is centred, so in a chat narrower than about 1060px. */
	.panel-hidden :global(.msg-scroll.framed > .chat-column) { padding-top: clamp(0px, (var(--shell-lead) - (100% - var(--column-width)) / 2) * 99, 18px); }

	.sidebar-scrim {
		position: absolute;
		inset: 0;
		z-index: 41;
		background: var(--modal-overlay);
		animation: scrim-in 180ms ease-out;
	}
	@keyframes scrim-in { from { opacity: 0; } }
	@media (prefers-reduced-motion: reduce) { .sidebar-scrim { animation: none; } }

	/* Drag handle on the card's left edge, in the gap beside the list. */
	.resize-handle {
		position: absolute;
		top: 16px;
		bottom: 16px;
		right: -1px;
		width: 6px;
		border-radius: 3px;
		cursor: col-resize;
		z-index: 20;
		touch-action: none;
	}
	.resize-handle:hover,
	.resize-handle.active {
		background: color-mix(in oklch, var(--primary) 35%, transparent);
	}
</style>
