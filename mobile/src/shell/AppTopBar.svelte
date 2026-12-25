<script lang="ts">
	/**
	 * AppTopBar - the phone's one bar (56px) + navigation drawer.
	 *
	 * Rendered by MobileAppLayout; the mobile shell is selected by build
	 * (VITE_SHUFFLE_SHELL), never a viewport width, so a narrow desktop browser
	 * keeps the desktop shell. Every navigation destination lives in the
	 * slide-in drawer, which hosts the same Sidebar component the desktop shell
	 * shows beside the main panel.
	 *
	 * One row carries everything the phone used to stack in three:
	 *   ☰ | page or chat title ⌄ | parent | ◆ 1 | actions (Git) | mic | new chat
	 *     | ● worker             |
	 * The second line is the "Connected to" worker (which also tells the Android
	 * app to hide its own worker bar). In a chat both lines are one button that
	 * opens the chat-actions sheet (SessionTitleMenu variant="sheet"); on a page
	 * and on a new chat the worker is a button of its own. A subagent's chat adds
	 * the link to its parent. Project and branch live in the line under the
	 * composer. `actions` is MainPanel's header cluster: the compact Git button.
	 * The Vault is with the composer (its chip in the quick bar).
	 *
	 * Chats waiting on the reader show as an amber pill that opens the one
	 * waiting or, for several, the drawer. Below 360px, where the pill has no
	 * room, the count sits on the ☰ instead.
	 *
	 * Away for all chats and the notification bell live in that sidebar's header,
	 * so this bar carries neither. The ☰ shows a dot for unread notifications.
	 *
	 * On desktop the sidebar itself replaces this bar's old tab row, and the main
	 * panel's StudioTopBar carries the breadcrumbs and actions.
	 */
	import { tick, type Snippet } from 'svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { overlayEntry } from '$lib/navigation/app-history.svelte';
	import { DRAWER_ENTRY } from '$lib/navigation/overlay-history.svelte';
	import { ChevronLeft, Menu, Mic, SquarePen, X } from 'lucide-svelte';
	import { phonePanelActions } from '$lib/components/layout/view/ViewPanel.svelte';
	import { phoneBack } from '$lib/components/settings/shell/BackRow.svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { hotkeyPreferences } from '$lib/stores/hotkeyPreferences.svelte';
	import { globalSttState, triggerToggle } from '$lib/services/globalStt';
	import { activeView } from '$lib/stores/layout.svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { unreadCount } from '$lib/stores/notifications';
	import { needsYouElsewhere } from '$lib/stores/needs-you.svelte';
	import Sidebar from '$lib/components/layout/Sidebar.svelte';
	import { broadcastDialog } from '$lib/stores/broadcast-dialog.svelte';
	import SessionBreadcrumbs from '$lib/components/layout/SessionBreadcrumbs.svelte';
	import SessionTitleMenu from '$lib/components/layout/SessionTitleMenu.svelte';
	import ConnectedWorkerBar from './ConnectedWorkerBar.svelte';
	import { projects } from '$lib/stores/app-data.svelte';
	import { backToChats, pushNewChatHistory } from '$lib/services/session-navigation';
	import { chatHeaderTitle, NEW_CHAT_LABEL } from '$lib/components/layout/chat-empty-state';
	import { shieldTaps } from '$lib/components/ui/tap-shield';
	import { whenEscapeUnclaimed } from '$lib/utils/escape-layers';
	import { canStartDrawerSwipe, completes, dragOffset, lockAxis, type DrawerSwipe } from './drawer-gesture';

	interface Props {
		isAdmin?: boolean;
		onNewSession: () => void;
		onSettledOpenSession: () => void;
		onOpenSession: (sessionId: string) => void;
		onOpenFeature: (type: ViewType, itemId?: string | null) => void;
		onOpenSpotlight?: (onPicked?: () => void) => void;
		hideGlobalStt?: boolean;
		/** Out: the actual phone drawer, independent of desktop sidebar preferences. */
		drawerOpen?: boolean;
		/** Chat actions on the bar's right (Git); omit off-chat. */
		actions?: Snippet;
	}

	let {
		isAdmin = false,
		onNewSession,
		onSettledOpenSession,
		onOpenSession,
		onOpenFeature,
		onOpenSpotlight,
		hideGlobalStt = false,
		drawerOpen = $bindable(false),
		actions
	}: Props = $props();

	const phoneHost = Symbol('native-bar');
	$effect(() => { phoneBack.host = phoneHost; return () => { if (phoneBack.host === phoneHost) phoneBack.host = null; }; });
	const BUILD_MEMBERS: ViewType[] = ['build', 'profile'];
	const currentType = $derived($activeView?.type ?? null);
	const buildActive = $derived(currentType ? BUILD_MEMBERS.includes(currentType) : false);

	// Current-page title shown beside the ☰ on the mobile bar.
	const TITLES: Record<string, string> = {
		'file-browser': 'Files',
		notes: 'Notes',
		automations: 'Automations',
		project: 'Projects',
		docs: 'Docs',
		stats: 'Stats',
		prs: 'Pull requests',
		terminal: 'Terminal',
		settings: 'Settings',
		// Plugins, MCP servers and Hooks all live in Settings.
		plugins: 'Settings',
		mcp: 'Settings',
		hooks: 'Settings'
	};
	// In a chat, the bar's first line is the chat name. Mirrors MainPanel's
	// headerTitle derivation.
	const boundChatId = $derived(
		currentType === 'session' ? ($activeSession.sessionId ?? null) : null
	);
	const chatTitle = $derived.by(() => {
		const s = $activeSession;
		return chatHeaderTitle({
			sessionId: s?.sessionId,
			title: s?.title,
			messageCount: s?.messages?.length ?? 0
		});
	});
	// Settings below the index uses its category title; every destination keeps
	// its visible in-page Back control and the same global menu in this bar.
	const settingsSubPage = $derived(
		!!currentType && !!TITLES[currentType] && TITLES[currentType] === 'Settings'
			&& settingsNav.stacked && settingsNav.view !== 'index'
	);
	const mobileTitle = $derived.by(() => {
		if (settingsSubPage) return 'Settings';
		if (currentType === 'session') return chatTitle;
		if (currentType === 'board') return 'Chats';
		if (buildActive) return 'Agents';
		return (currentType && TITLES[currentType]) || 'AI Shuffle';
	});
	const projectLabel = $derived(
		$activeSession.project ? ($projects.find((p) => p.id === $activeSession.project)?.name ?? null) : 'No project'
	);

	/** An unstarted new chat, which offers no New chat of its own. */
	const emptyNewChat = $derived(currentType === 'session' && !boundChatId && !$activeSession.messages?.length);
	let workerSheetOpen = $state(false);
	let workerLabel = $state('');
	const workerLabelId = $props.id();

	/** New chat over an open one: Android Back returns to it. */
	function newChat() {
		if (currentType === 'session') pushNewChatHistory();
		onNewSession();
	}

	/** Settling the chat was undone: go back to it, unless the reader moved on. */
	function returnToChat(sessionId: string) {
		if (emptyNewChat) onOpenSession(sessionId);
	}

	// --- Waiting chats ----------------------------------------------------------
	const waiting = $derived(needsYouElsewhere(boundChatId));
	const waitingLabel = $derived(waiting.length === 1 ? '1 chat needs you' : `${waiting.length} chats need you`);
	const menuLabel = $derived.by(() => {
		const facts = [
			waiting.length ? waitingLabel : '',
			$unreadCount > 0 ? `${$unreadCount} unread notifications` : ''
		].filter(Boolean);
		return facts.length ? `Open menu (${facts.join(', ')})` : 'Open menu';
	});
	async function openWaiting() {
		if (waiting.length === 1) {
			onOpenSession(waiting[0]);
			return;
		}
		await openDrawer();
		// The list keeps its place between openings; Needs you is at its top.
		drawerRef?.querySelector('[data-group="needs-you"]')?.closest('.list')?.scrollTo({ top: 0 });
	}

	// --- Navigation drawer ------------------------------------------------------
	// The drawer mounts on first use and then stays mounted (inert while
	// closed), so reopening it is instant and keeps the list where it was.
	let mounted = $state(false);
	let hamburgerRef = $state<HTMLButtonElement | null>(null);
	let drawerRef = $state<HTMLElement | null>(null);
	// "Message all active chats" lives in the drawer's sidebar: mount it (still
	// closed) when the command palette asks for the dialog before first use.
	$effect(() => {
		if (broadcastDialog.open) mounted = true;
	});

	// Opening moves focus into the drawer (it covers the whole screen), and a
	// dismissal hands it back to the ☰ instead of dropping it on <body>.
	async function openDrawer() {
		mounted = true;
		if (!drawerOpen) {
			drawerOpen = true;
			drawerEntry.opened();
		}
		await tick();
		drawerRef?.querySelector<HTMLElement>('.drawer-close')?.focus({ preventScroll: true });
	}

	function closeDrawer() {
		const focusWasInside = !!drawerRef?.contains(document.activeElement);
		drawerOpen = false;
		if (focusWasInside) hamburgerRef?.focus({ preventScroll: true });
	}

	function dismissDrawer() {
		if (!drawerOpen) return;
		closeDrawer();
		drawerEntry.dismissed();
	}

	// --- Android Back ---------------------------------------------------------
	// Opening adds one history entry (the shared queue in app-history), so the
	// system Back closes the drawer instead of leaving the app. Closing it any
	// other way pops that entry again, so Back never needs a second press. A
	// navigation from the drawer queues its own entry after that pop. Forward
	// onto the entry Back left opens the drawer again.
	const drawerEntry = overlayEntry(
		DRAWER_ENTRY,
		() => {
			if (drawerOpen) closeDrawer();
		},
		{
			reopen: () => {
				void openDrawer();
				return true;
			}
		}
	);

	// The Sidebar's own Escape (a drag, a sheet, a selection) comes first, and its
	// listener is attached after this one.
	let cancelEscape = () => {};
	function handleWindowKeydown(e: KeyboardEvent) {
		cancelEscape();
		cancelEscape = whenEscapeUnclaimed(e, dismissDrawer);
	}
	$effect(() => () => cancelEscape());

	// Navigation that does not go through the Sidebar's callbacks — a tapped
	// notification in the drawer's bell, a system notification — arrives as the
	// shared `open-session` event. The full-screen drawer must not stay over it.
	// Focus goes back to the ☰ like any dismissal; the opened view may take it.
	$effect(() => {
		const close = () => dismissDrawer();
		window.addEventListener('open-session', close);
		return () => window.removeEventListener('open-session', close);
	});

	// Run a drawer action and dismiss the drawer in one step. The dismissal
	// comes first, so an action that moves focus (into a chat) still wins.
	// The drawer then slides away over the view the action opened.
	function drawerGo<T extends unknown[]>(action: (...args: T) => void) {
		return (...args: T) => {
			dismissDrawer();
			action(...args);
		};
	}

	// A Settings target (a deep link into one setting) pushes its own history
	// steps. They queue behind the drawer's pop, so they land after it.
	function drawerOpenFeature(type: ViewType, itemId?: string | null) {
		dismissDrawer();
		if (itemId) onOpenFeature(type, itemId);
		else onOpenFeature(type);
	}
	$effect(() => () => {
		// The bar goes away with the drawer open: its entry goes too.
		if (drawerOpen) drawerEntry.dismissed();
		drawerEntry.release();
	});

	// --- Swipe ----------------------------------------------------------------
	// A right swipe on the main screen pulls the drawer open; a left swipe
	// inside it pushes it closed. The drawer follows the finger, and on release
	// it finishes the move if it went far enough or was flicked.
	interface Swipe {
		kind: DrawerSwipe;
		id: number;
		x0: number;
		y0: number;
		locked: boolean;
		lastX: number;
		lastT: number;
		velocity: number;
	}
	let swipe: Swipe | null = null;
	/** The drawer's offset while a finger drags it; null otherwise. */
	let dragX = $state<number | null>(null);
	let viewportW = $state(typeof window === 'undefined' ? 400 : window.innerWidth);

	function touchStart(e: TouchEvent) {
		if (e.touches.length !== 1) { endSwipe(false); return; }
		if (swipe) return;
		const touch = e.touches[0];
		const target = e.target;
		let kind: DrawerSwipe = 'open';
		if (drawerOpen) {
			if (!(target instanceof Node) || !drawerRef?.contains(target)) return;
			// A sheet or Customize over the list owns its own gestures.
			if (drawerRef.querySelector('.sheet.open, .cust')) return;
			kind = 'close';
		}
		if (!canStartDrawerSwipe(target, kind)) return;
		viewportW = window.innerWidth || viewportW;
		swipe = {
			kind,
			id: touch.identifier,
			x0: touch.clientX,
			y0: touch.clientY,
			locked: false,
			lastX: touch.clientX,
			lastT: e.timeStamp || performance.now(),
			velocity: 0
		};
	}

	function touchMove(e: TouchEvent) {
		const current = swipe;
		if (!current) return;
		const touch = Array.from(e.touches).find((t) => t.identifier === current.id);
		if (!touch || e.touches.length !== 1) { endSwipe(false); return; }
		const dx = touch.clientX - current.x0;
		if (!current.locked) {
			const lock = lockAxis(dx, touch.clientY - current.y0, current.kind);
			if (lock === null) return;
			if (!lock || !e.cancelable) { swipe = null; return; }
			current.locked = true;
			mounted = true;
		}
		e.preventDefault();
		const now = e.timeStamp || performance.now();
		const dt = now - current.lastT;
		if (dt > 0) current.velocity = 0.7 * ((touch.clientX - current.lastX) / dt) + 0.3 * current.velocity;
		current.lastX = touch.clientX;
		current.lastT = now;
		dragX = dragOffset(dx, viewportW, current.kind);
	}

	function touchEnd(e: TouchEvent) {
		if (!swipe) return;
		endSwipe(e.touches.length === 0);
	}

	function endSwipe(release: boolean) {
		const current = swipe;
		swipe = null;
		if (!current?.locked) return;
		const done = release && dragX !== null && completes(dragX, current.velocity, viewportW, current.kind);
		dragX = null;
		if (!done) return;
		if (current.kind === 'open') void openDrawer();
		else dismissDrawer();
	}

	$effect(() => {
		const cancel = () => endSwipe(false);
		window.addEventListener('touchstart', touchStart, { capture: true, passive: true });
		window.addEventListener('touchmove', touchMove, { passive: false });
		window.addEventListener('touchend', touchEnd);
		window.addEventListener('touchcancel', cancel);
		return () => {
			window.removeEventListener('touchstart', touchStart, true);
			window.removeEventListener('touchmove', touchMove);
			window.removeEventListener('touchend', touchEnd);
			window.removeEventListener('touchcancel', cancel);
		};
	});

	/** Where the drawer sits right now, as a translateX value. */
	const drawerShift = $derived(
		dragX === null
			? drawerOpen ? '0px' : '-100%'
			: drawerOpen ? `${dragX}px` : `calc(-100% + ${dragX}px)`
	);
	/** 0 closed, 1 open: the scrim fades with the drawer. */
	const drawerProgress = $derived(
		dragX === null
			? drawerOpen ? 1 : 0
			: drawerOpen ? 1 + dragX / viewportW : dragX / viewportW
	);
</script>

<svelte:window onkeydown={handleWindowKeydown} />

<header class="topbar topbar-mobile" class:no-rule={currentType === 'session' && chatTitle === NEW_CHAT_LABEL}>
		{#if phoneBack.onclick}
			<button class="tb-back" onclick={phoneBack.onclick} aria-label={`Back to ${phoneBack.label}`}><ChevronLeft size={20} /><span>{phoneBack.label}</span></button>
		{:else}
		<button
			bind:this={hamburgerRef}
			class="tb-hamburger"
			onclick={openDrawer}
			aria-controls="mobile-nav-drawer"
			aria-label={menuLabel}
			aria-expanded={drawerOpen}
		>
			<Menu size={20} strokeWidth={1.8} />
			{#if waiting.length}
				<span class="tb-badge" aria-hidden="true">{waiting.length > 9 ? '9+' : waiting.length}</span>
			{:else if $unreadCount > 0}
				<span class="tb-dot" aria-hidden="true"></span>
			{/if}
		</button>

	{/if}
	<div class="tb-context" class:back-context={!!phoneBack.onclick}>
		{#if boundChatId}
			<div class="tb-chat">
				<SessionTitleMenu
					variant="sheet"
					title={mobileTitle}
					sessionId={boundChatId}
					{projectLabel}
					worker={{ label: workerLabel, onOpen: () => (workerSheetOpen = true) }}
					describedBy={workerLabelId}
					onLeave={newChat}
					onReturn={returnToChat}
				/>
			</div>
		{:else}
			<span class="tb-title" class:new-chat={currentType === 'session'} title={mobileTitle}>{mobileTitle}</span>
		{/if}
		<div class="tb-sub" class:plain={!!boundChatId}>
			<ConnectedWorkerBar plain={!!boundChatId} labelId={workerLabelId} bind:open={workerSheetOpen} bind:label={workerLabel} />
		</div>
	</div>
	{#if boundChatId}
		<SessionBreadcrumbs title={mobileTitle} sessionId={boundChatId} mobile />
	{/if}

	<div class="tb-actions">
		{#if waiting.length}
			<button class="tb-waiting" onclick={openWaiting} aria-label={waitingLabel}>
				<span class="pill" aria-hidden="true"><span class="mark"></span>{waiting.length > 9 ? '9+' : waiting.length}</span>
			</button>
		{/if}
		{#if phoneBack.onclick}{@render phoneBack.status?.()}{:else if phonePanelActions.label === mobileTitle}{@render phonePanelActions.content?.()}{/if}
		{#if phoneBack.onclick}{@render phoneBack.actions?.()}{/if}
		{@render actions?.()}
		{#if $hotkeyPreferences.globalSttEnabled && !hideGlobalStt}
			<button class="tb-hamburger" class:recording={$globalSttState.isRecording}
				onclick={triggerToggle}
				aria-label={$globalSttState.isRecording ? 'Stop recording' : 'Start voice input'}>
				<Mic size={18} />
			</button>
		{/if}
		{#if currentType === 'session' && !emptyNewChat}
			<button class="tb-hamburger" onclick={newChat} aria-label="New chat">
				<SquarePen size={20} strokeWidth={1.8} />
			</button>
		{:else if currentType === 'session' && waiting.length}
			<!-- Holds New chat's place, so the pill never slides under the thumb that just tapped it. -->
			<span class="tb-slot" aria-hidden="true"></span>
		{/if}
	</div>
</header>

<!-- Slide-in navigation drawer: hosts the full sidebar. Mounted on first
     use, then kept (inert while closed) so it reopens where it was. -->
{#if mounted}
	{#if drawerOpen || dragX !== null}
		<div
			class="drawer-overlay"
			role="button"
			tabindex="-1"
			aria-label="Close menu"
			style:opacity={drawerProgress}
			onclick={dismissDrawer}
			onkeydown={(e) => { if (e.key === 'Enter' || e.key === ' ') dismissDrawer(); }}
		></div>
	{/if}
	<aside
		id="mobile-nav-drawer"
		class="drawer"
		class:open={drawerOpen}
		class:dragging={dragX !== null}
		aria-label="Navigation"
		aria-hidden={drawerOpen || dragX !== null ? undefined : 'true'}
		inert={!drawerOpen}
		style:transform="translateX({drawerShift})"
		bind:this={drawerRef}
		use:obscuresTranscript={drawerOpen || dragX !== null}
	>
		<Sidebar
			{isAdmin}
			{drawerOpen}
			onNewSession={drawerGo(newChat)}
			onSettledOpenSession={drawerGo(onSettledOpenSession)}
			onOpenSession={drawerGo(onOpenSession)}
			onOpenFeature={drawerOpenFeature}
			onBackToChats={drawerGo(backToChats)}
			onOpenSpotlight={onOpenSpotlight ? () => onOpenSpotlight(dismissDrawer) : undefined}
		>
			{#snippet headerAction()}
				<button class="drawer-close" onclick={() => { shieldTaps(); dismissDrawer(); }} aria-label="Close menu">
					<X size={20} strokeWidth={1.8} />
				</button>
			{/snippet}
		</Sidebar>
	</aside>
{/if}

<style>
	.tb-back { display: flex; align-items: center; gap: 8px; min-height: 44px; border: 0; border-radius: 8px; padding: 0 12px; background: none; color: var(--foreground); font-size: 15px; }
	.tb-back:hover { background: var(--accent); }
	.tb-back:active { background: var(--row-selected); }
	.tb-context.back-context { visibility: hidden; }
	.topbar {
		display: flex;
		align-items: center;
		gap: 0;
		height: 56px;
		box-sizing: border-box;
		flex-shrink: 0;
		padding: 0 4px;
		background: var(--background);
		border-bottom: 1px solid var(--border);
		position: relative;
		z-index: 40;
	}
	/* No rule until the chat has a title. */
	.topbar.no-rule {
		border-bottom-color: transparent;
	}

	.tb-hamburger {
		position: relative;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		width: 44px;
		height: 48px;
		flex-shrink: 0;
		background: transparent;
		border: none;
		border-radius: 8px;
		color: var(--foreground);
		cursor: pointer;
		transition: color 120ms ease, background-color 120ms ease;
		-webkit-tap-highlight-color: transparent;
	}
	.tb-hamburger:hover { color: var(--foreground); background: var(--hover-overlay, var(--accent)); }
	.tb-hamburger:active { background: var(--active-overlay, var(--hover-overlay)); }

	/* Never put popovers in an overflow rail: unfolded phones are wider than
	   the phone breakpoint and their anchored dialogs would be clipped. */
	.tb-actions {
		display: flex;
		align-items: center;
		gap: 0;
		flex: none;
		margin-left: auto;
	}
	/* A page with no actions of its own leaves no gap at the bar's edge. */
	.tb-actions :global(.native-panel-actions:empty) { display: none; }
	/* Nor does the "Saved" tick's reserved width until it has something to say. */
	.tb-actions :global(.st-saved:not(:has(*))) { min-width: 0; }
	/* The pill alone at the bar's edge lines up with the page's 16px margin. */
	.tb-actions:not(:has(.tb-waiting ~ :global(button), .tb-waiting ~ :global(* button), .tb-slot)) .tb-waiting { margin-right: 10px; }
	.tb-slot { flex: none; width: 44px; }
	.tb-actions .tb-hamburger { color: var(--muted-foreground); }
	.tb-actions .tb-hamburger:hover { color: var(--foreground); }

	.tb-badge, .tb-dot {
		position: absolute;
		border-radius: 999px;
		box-shadow: 0 0 0 2px var(--background);
		pointer-events: none;
	}
	.tb-badge {
		top: 1px; /* Above the icon's top line, so its three lines stay readable. */
		right: 4px; /* From the right, so "9+" grows over the icon, not the title. */
		min-width: 16px;
		height: 16px;
		box-sizing: border-box;
		padding: 0 3px;
		background: var(--warning);
		color: var(--warning-foreground);
		font-size: 10.5px;
		font-weight: 700;
		line-height: 16px;
		text-align: center;
		font-variant-numeric: tabular-nums;
	}
	.tb-dot { top: 12px; left: 29px; width: 7px; height: 7px; background: var(--muted-foreground); }

	/* A 28px pill in a 44px target. The count on the ☰ is all a narrower bar has room for. */
	.tb-waiting {
		display: none;
		place-items: center;
		min-width: 44px;
		height: 48px;
		padding: 0 2px;
		border: 0;
		background: none;
		color: var(--foreground);
		font: inherit;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	@media (min-width: 360px) {
		.tb-waiting { display: grid; }
		.tb-badge { display: none; } /* The pill says it once. */
	}
	.tb-waiting .pill {
		display: flex;
		align-items: center;
		gap: 7px;
		height: 28px;
		padding: 0 10px;
		border-radius: 999px;
		background: color-mix(in oklab, var(--warning) 20%, var(--background));
		font-size: 13px;
		font-weight: 650;
		font-variant-numeric: tabular-nums;
	}
	.tb-waiting:active .pill { background: color-mix(in oklab, var(--warning) 34%, var(--background)); }
	/* The rows' own mark (SessionCard). */
	.tb-waiting .mark { width: 8px; height: 8px; border-radius: 1.5px; background: var(--warning); transform: rotate(45deg); }
	.recording, .tb-actions .recording { color: var(--destructive); }

	/* Title on line 1; the worker on line 2, laid over the bottom of the same
	   56px column. In a chat the title's button is the whole column. */
	.tb-context {
		position: relative;
		flex: 1 1 auto;
		align-self: stretch;
		min-width: 0;
	}
	.tb-chat { height: 100%; font-size: 15px; font-weight: 600; line-height: 21px; letter-spacing: -0.018em; }
	.tb-title {
		display: block;
		padding: 8px 2px 0 4px;
		font-size: 17px;
		line-height: 21px;
		font-weight: 600;
		letter-spacing: -0.02em;
		color: var(--foreground);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	/* An empty new chat has no name of its own: the title is a label. */
	.tb-title.new-chat { font-size: 15px; font-weight: 500; letter-spacing: -0.018em; }
	.tb-sub {
		position: absolute;
		left: 4px;
		right: 2px;
		bottom: 0;
		/* 44px so the chip is a full tap target; its text sits 7px above the
		   bar's bottom edge either way. */
		height: 44px;
		display: flex;
		align-items: flex-end;
		min-width: 0;
		color: var(--muted-foreground);
		font-size: 11.5px;
		line-height: 16px;
		/* Only the chip takes taps; the gap beside it falls through. */
		pointer-events: none;
	}
	.tb-sub:not(.plain) > :global(*) { pointer-events: auto; }

	/* Drawer */
	.drawer-overlay {
		position: fixed;
		inset: 0;
		background: var(--modal-overlay);
		backdrop-filter: blur(var(--modal-blur, 2px));
		-webkit-backdrop-filter: blur(var(--modal-blur, 2px));
		z-index: 90;
		transition: opacity 200ms ease;
	}

	.drawer {
		position: fixed;
		top: 0;
		left: 0;
		right: 0;
		bottom: 0;
		width: 100%;
		display: flex;
		flex-direction: column;
		background: var(--sidebar);
		border-right: none;
		box-shadow: none;
		z-index: 100;
		overflow: hidden;
		touch-action: pan-y;
		will-change: transform;
		/* Closing slides out over the view it opened; visibility flips at the
		   end so a closed drawer is never painted or hit-tested. */
		visibility: hidden;
		transition:
			transform 220ms cubic-bezier(0.16, 1, 0.3, 1),
			visibility 0s linear 220ms;
	}
	.drawer.open,
	.drawer.dragging {
		visibility: visible;
		transition: transform 220ms cubic-bezier(0.16, 1, 0.3, 1), visibility 0s;
	}
	.drawer.dragging { transition: none; }

	.drawer-close {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		width: 44px;
		height: 44px;
		flex: none;
		background: transparent;
		border: none;
		border-radius: 8px;
		color: var(--sidebar-muted);
		cursor: pointer;
		transition: color 120ms ease, background-color 120ms ease;
	}
	.drawer-close:hover { color: var(--foreground); background: var(--sidebar-accent); }


	:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }

	@media (prefers-reduced-motion: reduce) {
		.drawer,
		.drawer.open,
		.drawer-overlay { transition: none; }
	}
</style>
