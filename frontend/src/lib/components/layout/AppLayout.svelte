<script lang="ts">
	/**
	 * AppLayout - the desktop app shell (Studio Noir)
	 *
	 * The worker-served web UI renders this shell in every browser, at any
	 * window width: one base plane (`--sidebar`) carries the page rail and the
	 * chat list, and the main panel is a card lying on it (from 768px; below
	 * that the page is full-bleed). The main panel carries its own top
	 * bar (StudioTopBar, rendered by MainPanel so it can host the existing git
	 * actions). The sidebar collapses from that top bar and its collapsed state
	 * persists via the layout store. In a narrow window (≤1080px) the same
	 * shell stays, but the sidebar becomes an overlay that starts collapsed, so
	 * the main panel keeps the full width.
	 *
	 * The mobile shell (compact app bar + slide-in drawer) is not part of this
	 * build: it is the mobile app's own layout in `mobile/src/shell`, which
	 * wraps the same MainPanel. See docs/mobile-desktop-ui-split.md.
	 */
	import { onMount, onDestroy, tick, untrack } from 'svelte';
	import { activeView, layout, sidebarCollapsed, viewOwnsPanel, viewPanelTitles } from '$lib/stores/layout.svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { PanelLeft } from 'lucide-svelte';
	import { backToChats } from '$lib/services/session-navigation';
	import { activeSession } from '$lib/stores/active-session';
	import { showResult } from '$lib/stores/session/unread-results';
	import MainPanel from './MainPanel.svelte';
	import Sidebar from './Sidebar.svelte';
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
	let rail = $state(false);
	let viewportWidth = $state(0);
	let workspaceStart = $state<HTMLDivElement>();

	// --- resizable sidebar ---------------------------------------------------
	// Matches the layout store's clamp: the icon rail takes 56px of this.
	const WIDTH_MIN = 280;
	const WIDTH_MAX = 440;
	const WIDTH_DEFAULT = 320;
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
		rail = viewportWidth >= 768;
		narrow = !rail || viewportWidth - sidebarWidth < 480;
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

	/** Every rail destination owns the same resizable column; Chats is preserved behind it. */
	const panelOwned = $derived(rail && viewOwnsPanel($activeView?.type));
	/** Names the hidden list on its reopen control, so a narrow window that
	 *  opens straight on a detail still says where the list went. */
	const panelTitle = $derived(panelOwned ? viewPanelTitles[$activeView!.type as keyof typeof viewPanelTitles] : '');
	const showSidebar = $derived(rail || !$sidebarCollapsed);
	/** Narrow window: the open sidebar floats over the main panel. */
	const sidebarFloating = $derived(!$sidebarCollapsed && narrow);
	const slotWidth = $derived(rail && ($sidebarCollapsed || narrow) ? 56 : sidebarWidth);

	// "Message all active chats" lives in the sidebar: show it when the
	// command palette asks for the dialog while the sidebar is collapsed.
	$effect(() => {
		if (broadcastDialog.open && broadcastDialog.hosts === 0) layout.setSidebarCollapsed(false);
	});

	// --- opening and closing the list ------------------------------------------
	// Docked: the card's edge slides over the list. Narrow window: the list
	// slides out from behind the rail. The list stays painted while it leaves;
	// nothing waits for that.
	let listLeaving = $state(false);
	let listWas: { collapsed: boolean; narrow: boolean; rail: boolean } | null = null;
	let cardBefore: CardSpot | null = null;
	let listMove = 0;
	$effect.pre(() => {
		const now = { collapsed: $sidebarCollapsed, narrow, rail };
		untrack(() => {
			const was = listWas;
			listWas = now;
			cardBefore = null;
			if (!was || !was.rail || !now.rail || was.narrow !== now.narrow || was.collapsed === now.collapsed) return;
			cardBefore = cardSpot(bodyEl);
			listLeaving = now.collapsed;
			void tick().then(() => moveList(now.narrow, now.collapsed));
		});
	});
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
		if (sidebarFloating) layout.setSidebarCollapsed(true);
	}

	// --- skip link -------------------------------------------------------------
	// The first Tab stop: jumps past the rail and every sidebar row to the chat
	// composer, or to the main panel when a page other than the chat is open.
	let bodyEl = $state<HTMLDivElement>();
	async function skipToMain(e: MouseEvent) {
		e.preventDefault();
		// A floating drawer would cover where focus lands.
		if (sidebarFloating) {
			closeFloatingSidebar();
			await tick();
		}
		const composer = bodyEl?.querySelector<HTMLElement>('.chat-row [data-message-editor] .ProseMirror');
		composer?.focus();
		if (composer && document.activeElement === composer) return;
		// No composer to type in (a page other than the chat, or a chat that
		// cannot take a message): land at the start of the main panel instead.
		const main = bodyEl?.querySelector<HTMLElement>('.main-panel');
		if (!main) return;
		if (!main.hasAttribute('tabindex')) main.tabIndex = -1;
		main.focus();
	}
	// Navigating from a floating sidebar dismisses it.
	const sidebarNav = $derived({
		onNewSession: () => { onNewSession(); closeFloatingSidebar(); },
		onSettledOpenSession: () => { onSettledOpenSession(); closeFloatingSidebar(); },
		onOpenSession: (id: string) => { onOpenSession(id); closeFloatingSidebar(); },
		onOpenFeature: (type: ViewType, itemId?: string | null) => { onOpenFeature(type, itemId); if (rail) layout.setSidebarCollapsed(false); else closeFloatingSidebar(); },
		onOpenSpotlight: onOpenSpotlight ? () => { onOpenSpotlight?.(); closeFloatingSidebar(); } : undefined
	});
</script>

<svelte:document onvisibilitychange={() => (docVisible = document.visibilityState === 'visible')} />

<div class="app-shell" class:narrow class:with-rail={rail}>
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
				class:floating={sidebarFloating && !rail}
				class:rail-only={rail && $sidebarCollapsed}
				class:leaving={listLeaving}
				class:panel-overlay={rail && narrow}
				style:--panel-width={`${sidebarWidth - 56}px`}
				style:width={`${slotWidth}px`}
			>
				<Sidebar
					{isAdmin}
					panelHost={rail}
					onBackToChats={() => { backToChats(); if (rail) layout.setSidebarCollapsed(false); else closeFloatingSidebar(); }}
					onNewSession={sidebarNav.onNewSession}
					onSettledOpenSession={sidebarNav.onSettledOpenSession}
					onOpenSession={sidebarNav.onOpenSession}
					onOpenFeature={sidebarNav.onOpenFeature}
					onOpenSpotlight={sidebarNav.onOpenSpotlight}
				/>
				{#if !sidebarFloating && !$sidebarCollapsed}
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

		{#if panelOwned && !sidebarFloating}
			<!-- A page without a top bar: the desktop window drags by its blank strip. Before
			     the reopen button, since the later region wins (app.css); gone while the
			     list floats over it. -->
			<div class="drag-strip" aria-hidden="true" style:left={`${slotWidth + 1}px`}></div>
		{/if}
		{#if panelOwned && $sidebarCollapsed}
			<button class="reopen-panel" type="button" aria-label={`Show sidebar, ${panelTitle} list`} title="Show sidebar" onclick={() => layout.setSidebarCollapsed(false)}><PanelLeft size={17} aria-hidden="true" /><span>{panelTitle}</span></button>
		{/if}
		<MainPanel
			{onOpenSession}
			hideTopBar={panelOwned}
			sidebarCollapsed={$sidebarCollapsed}
			onToggleSidebar={() => layout.toggleSidebar()}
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
	.app-shell.with-rail {
		--card-gap: 8px;
		--card-radius: min(14px, calc(var(--radius) * 1.7));
		--card-edge: 0 0 0 1px color-mix(in oklab, var(--foreground) 11%, transparent), 0 1px 3px color-mix(in oklch, black 5%, transparent);
		background: var(--sidebar);
	}
	.with-rail > .app-body > :global(.main-panel) {
		height: auto;
		/* The hairline lies outside the box. 1px keeps its left side clear of the
		   rail, which would cover all of it but the corners; the right side gives
		   the pixel back, so a centred column stays on whole pixels. */
		margin: var(--card-gap) calc(var(--card-gap) - 1px) var(--card-gap) 1px;
		border-radius: var(--card-radius);
		box-shadow: var(--card-edge);
	}
	.with-rail .sidebar-slot { --rail-seam: transparent; border-right: 0; }
	/* In the desktop app the OS paints its window buttons as an opaque block in
	   the window's top right corner. The card runs to the window's edges, so that
	   block (desktop.ts gives it the card's colour) lies on the card and not across
	   its corner; with the list away, the rail meets it in one straight edge. */
	:global(html.desktop) .with-rail > .app-body > :global(.main-panel) { margin: 0 -1px 0 1px; border-radius: var(--card-radius) 0 0 var(--card-radius); }
	:global(html.desktop) .with-rail > .app-body > .sidebar-slot:is(.rail-only, .panel-overlay) ~ :global(.main-panel) { border-radius: 0; }
	:global(html.desktop) .with-rail > .app-body > :global(.main-panel.no-bar)::before { content: ''; flex: none; height: var(--titlebar-height); }
	:global(html.desktop) .drag-strip { position: absolute; top: 0; right: 0; height: var(--titlebar-height); pointer-events: none; -webkit-app-region: drag; }

	/* While the edge slides, the skin is the card's surface and the card is
	   clipped to it (shell-motion.ts). The rail (10) stays above both. */
	.app-body > :global(.card-skin) { position: absolute; z-index: 1; background: var(--background); box-shadow: var(--card-edge); pointer-events: none; }
	/* The top bar's rule, for the part of the card the bar does not reach while the list opens. */
	.app-body > :global(.card-skin.ruled)::before { content: ''; position: absolute; inset: 51px 0 auto; height: 1px; background: var(--border); }
	:global(html.desktop) .app-body > :global(.card-skin.ruled)::before { top: var(--titlebar-height); }
	.app-body:global(.card-sliding) > :global(.main-panel) { position: relative; z-index: 2; overflow: visible; box-shadow: none; }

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

	.sidebar-slot {
		position: relative;
		flex: none;
		min-height: 0;
		border-right: 1px solid var(--sidebar-border);
	}

	/* Narrow window: the sidebar floats over the main panel instead of
	   squeezing it, and never grows past the viewport. */
	.sidebar-slot.floating {
		position: absolute;
		inset: 0 auto 0 0;
		/* Above the top bar (40), below modal dialogs (50). */
		z-index: 42;
		max-width: min(100%, 100vw);
		background: var(--sidebar);
		box-shadow: 8px 0 32px color-mix(in oklch, black 45%, transparent);
	}

	/* The rail owns More even while the list is collapsed. Hide only columns,
	   not the plane containing its overlays. */
	.sidebar-slot.rail-only :global(.panel-plane) { position: absolute; left: 56px; top: 0; width: var(--panel-width); height: 100%; pointer-events: none; }
	.sidebar-slot.rail-only:not(.leaving) :global(.panel-plane > .col) { display: none; }
	.sidebar-slot.panel-overlay { z-index: 42; }
	/* Rail and list together are one solid panel over the page: one surface,
	   one edge, one shadow. */
	.sidebar-slot.panel-overlay:is(:not(.rail-only), .leaving) :global(.panel-plane) { position: absolute; left: 56px; top: 0; width: var(--panel-width); height: 100%; background: var(--sidebar); border-radius: 0 var(--card-radius) var(--card-radius) 0; box-shadow: 1px 0 0 color-mix(in oklab, var(--foreground) 11%, transparent), 12px 0 32px -8px color-mix(in oklch, black 28%, transparent); }
	.with-rail .sidebar-scrim { left: 56px; }
	/* Icon where the bare toggle sat (x 71.5), then the list's name. */
	.reopen-panel { position: absolute; top: 10px; left: 66px; z-index: 40; display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 9px 0 5.5px; border: 0; border-radius: var(--radius-control); background: transparent; color: var(--muted-foreground); font: inherit; font-size: var(--fs-small); font-weight: 500; white-space: nowrap; cursor: pointer; }
	.reopen-panel :global(svg) { flex: none; }
	.reopen-panel:hover { background: var(--accent); color: var(--foreground); }
	.reopen-panel:active { background: var(--row-selected); }
	.reopen-panel:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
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
