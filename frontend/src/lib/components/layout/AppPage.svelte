<script lang="ts">
	import { watchResources } from '$lib/services/watch-resources';
	import { resourceSync } from '$lib/services/resource-sync';
	/**
	 * AppPage - the authenticated workspace: data bootstrap, keyboard
	 * shortcuts, deep links, the global modals — and a `shell` snippet that
	 * decides which chrome wraps MainPanel. The worker web UI renders the
	 * desktop AppLayout there; the mobile app (mobile/) renders its own
	 * layout with the chat list as its home. Everything else on this page is shared.
	 *
	 * Codex-style layout with:
	 * - Collapsible sidebar with session list and navigation
	 * - Single active view in the main panel (chat or feature page)
	 * - SpotlightSearch (Cmd+K) for quick navigation
	 * - Full keyboard shortcut support
	 *
	 * Session modes still determine tool capabilities, not separate histories.
	 * Text and calls share existing sessions. Sidebar owns the new-conversation
	 * capability picker; ordinary navigation continues through handleOpenSession.
	 */
	import { onMount, onDestroy, untrack } from 'svelte';
	import { page } from '$app/state';
	import { beginJourney, cancelJourney, claimNavigationOrigin, finishJourneyAfterPaint } from '$lib/services/journey-timing';
	import { auth, isAuthenticated, isAdmin } from '$lib/stores/auth.svelte';
	import { memoryHealth } from '$lib/stores/memory-health.svelte';
	import { ownerAgent } from '$lib/stores/agent.svelte';
	import { needsYou } from '$lib/stores/needs-you.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { agentActions } from '$lib/stores/agentActions.svelte';
	import { activeSession, backgroundPermissions, streamingSessions } from '$lib/stores/active-session';
	import { observeSessionRows, proseQuestionDismissals, proseQuestionSessions } from '$lib/stores/session/prose-questions';
	import { openProseSetAside, waitingProseSessions } from '$lib/stores/session/prose-waits';
	import { vaultPending } from '$lib/stores/vault';
	import { needsYouCount as countNeedsYou, isSnoozeDue, isVisibleSidebarSession, liveProjectKeys, openSessionNeeds, rowStatus, sessionNeedsInput, sidebarGroup, snoozeUntilMs, attentionTitle } from './session-card-data';
	import { agentNeedsYou } from './sidebar/agent-row';
	import { chatPreferences } from '$lib/stores/chatPreferences.svelte';
	import { appMode } from '$lib/stores/sessionMode.svelte';
	import { recoveringOpening, keepOpening, finishOpening, pendingOpening } from '$lib/stores/session/worktree-opening';
	import { hasComposerDraft } from '$lib/stores/session/composer-suggestion';
	import { followChatHistory, openSession as handleOpenSession, openSessionFromList, pushNewChatHistory, visitSession } from '$lib/services/session-navigation';
	import { followOverlays } from '$lib/navigation/app-history.svelte';
	import { phoneHome } from '$lib/navigation/phone-home.svelte';
	import { installOverlayHistory, openSettingsAddress } from '$lib/navigation/overlay-history.svelte';
	import { appData, clusterCatalogIncomplete, clusterProjects, projectCatalogReady, projects, sessions, sessionsTagFilter } from '$lib/stores/app-data.svelte';

	import { layout, activeView, sidebarCollapsed, sidebarOverlay } from '$lib/stores/layout.svelte';
	import type { ViewType } from '$lib/stores/layout.svelte';
	import { createdChatToFollow } from './follow-created-chat';
	import { chatChangedDuringBoot } from './boot-landing';
	import { finishBootReconciliation, getInitGeneration, hasBootProjectPick, hasBootSendClaim } from '$lib/stores/session/session-init';
	import { NOT_HANDLED, registerShortcut, type ShortcutRegistration } from '$lib/services/keyboard';
	import { PROJECT_PICKER_SHORTCUT, isProjectPickerKey, openProjectPicker } from '$lib/services/project-picker';
	import { isMessageEditorKey } from '$lib/services/message-editor-key';
	import { registerSearchShortcut } from '$lib/services/search-shortcut';
	import { settingsNav, encodeTarget } from '$lib/settings/navigation.svelte';
	import type { SettingsTarget } from '$lib/settings/types';
	import { closeModalShortcut } from './close-modal-shortcut';
	import { getTags, type Tag } from '$lib/api/client';

	// Layout components
	import type { Snippet } from 'svelte';
	import type { AppShellProps } from './app-shell';
	import VoiceIsland from '$lib/components/voice/VoiceIsland.svelte';

	// Modals
	import KeyboardShortcutsModal from '$lib/components/KeyboardShortcutsModal.svelte';
	import ImportSessionModal from '$lib/components/ImportSessionModal.svelte';
	import TagManager from '$lib/components/TagManager.svelte';
	import SpotlightSearch from '$lib/components/SpotlightSearch.svelte';
	import { openBroadcastDialog } from '$lib/stores/broadcast-dialog.svelte';
	import { initGlobalStt } from '$lib/services/globalStt';
	import { pendingDeepLink, deepLinkSessionId as deepLinkSessionIdFrom } from '$lib/stores/pending-deep-link';
	import { pendingFocus, deepLinkFocus, validPostId } from '$lib/stores/deep-link-focus';

	interface Props {
		/** Renders the app shell (sidebar/top bar chrome) around MainPanel. */
		shell: Snippet<[AppShellProps]>;
	}
	let { shell }: Props = $props();

	// ============================================
	// State: Modals
	// ============================================
	let showKeyboardShortcuts = $state(false);
	let showImportModal = $state(false);
	let showTagManager = $state(false);
	let showSpotlight = $state(false);
	/** Closes what search was opened from (a narrow window's sidebar) once a result is picked. */
	let onSpotlightPicked: (() => void) | undefined;

	// Tag state
	let allTags: Tag[] = $state([]);

	// Shortcut registrations for cleanup
	let shortcutRegistrations: ShortcutRegistration[] = [];

	// Git repository loading is handled by MainPanel's $effect, which supports
	// both project mode and worktree mode. No duplicate load needed here.

	// ============================================
	// Navigation Handlers
	// ============================================

	/**
	 * Create a new chat session and navigate to it
	 */
	let navigationClaimed = false;
	// Set once boot has reconciled the restored session with the layout's view;
	// until then the two may disagree on purpose (see onMount).
	let bootReconciled = $state(false);
	// A new chat whose first send created its session: the layout's view follows
	// it, so a reload reopens that chat (createdChatToFollow).
	$effect(() => {
		// Track adoption even while boot is waiting. Only an admitted send in
		// the CURRENT navigation generation may follow early, including after
		// New Chat resets during boot. Init cannot restore under that claim;
		// authenticated adoption rejects receipts from before the navigation.
		const follow = createdChatToFollow($activeView, $activeSession?.sessionId ?? null);
		if (!bootReconciled && !hasBootSendClaim(getInitGeneration())) return;
		if (follow) layout.openChat(follow);
	});
	// However a chat was opened (reload, notification, Back), an older API user's
	// chat is in neither list. Derived: the store also changes with every token.
	const openChatId = $derived($activeSession?.sessionId ?? null);
	$effect(() => {
		if (bootReconciled && openChatId) untrack(() => void appData.listOpenApiUserSession());
	});
	// Settings and the web sidebar drawer are history entries of their own, in
	// both shells (navigation/overlay-history).
	onDestroy(installOverlayHistory());
	// Back/Forward off an overlay's entry closes it; onto a chat link's entry
	// (sidebar pick, breadcrumb, transcript link) reopens that chat. The first
	// run is the page's initial state, not a step.
	let firstChatHistory = true;
	$effect(() => {
		const state = page.state;
		void (state as { chatSession?: string })?.chatSession;
		if (firstChatHistory) {
			firstChatHistory = false;
			return;
		}
		untrack(() => {
			followOverlays(state as Record<string, unknown>);
			followChatHistory(state);
		});
	});
	function handleNewSession() {
		navigationClaimed = true;
		activeSession.newChat();

		if ($sidebarOverlay && !$sidebarCollapsed) {
			layout.setSidebarCollapsed(true);
			requestAnimationFrame(() => layout.openChat(null));
		} else {
			layout.openChat(null);
		}
	}

	/** A chat picked from the sidebar or the phone's home: one Back step (#953), and during boot it outranks the address the app loaded on. */
	function handlePickSession(sessionId: string) {
		navigationClaimed = true;
		openSessionFromList(sessionId);
	}

	/**
	 * Open a session in response to the in-app notification bell's
	 * `open-session` event. Skip the switch when the session is already on screen so
	 * the click doesn't trigger a needless reload/flash. `postId`: the Android app
	 * names the agent post of a notification tapped during a call, as `&focus=` does.
	 */
	function handleNotificationOpenSession(sessionId: string | null | undefined, postId?: unknown) {
		if (!sessionId) return;
		const alreadyOpen = !phoneHome.open &&
			$activeView?.type === 'session' &&
			$activeView.sessionId === sessionId &&
			$activeSession?.sessionId === sessionId;
		// It outranks the address the app loaded on, open already or not. Only a
		// link to this same chat stays boot's to finish (the reopen in onMount).
		if (!alreadyOpen || $pendingDeepLink !== sessionId) navigationClaimed = true;
		if (!alreadyOpen) visitSession(sessionId);
		// Once the open has bound the chat (a frame later when the sidebar closes first).
		if (validPostId(postId)) requestAnimationFrame(() => pendingFocus.set({ sessionId, postId }));
	}

	/**
	 * Open a feature page (settings, files, plugins, etc.)
	 */
	function handleOpenFeature(type: ViewType, itemId?: string | null) {
		navigationClaimed = true;
		if (type === 'session') {
			handleNewSession();
			return;
		}

		if ($sidebarOverlay && !$sidebarCollapsed) {
			layout.setSidebarCollapsed(true);
			requestAnimationFrame(() => {
				layout.openFeaturePage(type as Exclude<ViewType, 'session'>, itemId);
			});
		} else {
			layout.openFeaturePage(type as Exclude<ViewType, 'session'>, itemId);
		}
	}


	// ============================================
	// Lifecycle
	// ============================================

	let visibilityChangeHandler: (() => void) | null = null;
	let focusHandler: (() => void) | null = null;
	let cleanupGlobalStt: (() => void) | null = null;
	let openSessionEventHandler: ((event: Event) => void) | null = null;

	// Cross-install freshness: active-state changes (and other mutations) land in
	// the shared DB from OTHER installs, but our board only reloads on mount +
	// local mutations — so an open board goes stale. Refresh it when the board
	// becomes visible / the window regains focus. Debounced so rapid focus flaps
	// (alt-tabbing) don't stampede the API.
	let _lastBoardRefresh = 0;
	const BOARD_REFRESH_MIN_INTERVAL_MS = 4000;
	function _refreshBoard() {
		const now = Date.now();
		if (now - _lastBoardRefresh < BOARD_REFRESH_MIN_INTERVAL_MS) return;
		_lastBoardRefresh = now;
		// Join the root visibility/reconnect queue instead of racing its load.
		resourceSync.invalidate(['sessions']);
	}
	function refreshBoardIfVisible() {
		// The sidebar session list is always on screen on desktop, so refresh on
		// every visibility/focus return (still debounced by _refreshBoard).
		_refreshBoard();
	}

	function registerShortcuts() {
		shortcutRegistrations = [
			// Ctrl+K: Spotlight, or Settings search while Settings is on screen.
			registerSearchShortcut({
				isSpotlightOpen: () => showSpotlight,
				setSpotlightOpen: (open) => { showSpotlight = open; }
			}),
			registerShortcut({
				id: 'new-chat',
				description: 'New chat session',
				key: 'n',
				cmdOrCtrl: true,
				category: 'chat',
				// Ctrl/Cmd+N types nothing, so it also works from the message
				// editor, where the cursor usually is. Other fields keep it off.
				allowInInput: isMessageEditorKey,
				action: () => {
					if (phoneHome.open) pushNewChatHistory();
					handleNewSession();
				}
			}),
			registerShortcut({
				id: 'pick-project',
				description: 'Pick a project (new session)',
				...PROJECT_PICKER_SHORTCUT,
				category: 'chat',
				// From the message editor too, like Ctrl/Cmd+N, and inside the
				// open picker. Anywhere but the new-session screen it declines,
				// so the browser's own Cmd/Ctrl+P (print) is untouched.
				allowInInput: (e) => isMessageEditorKey(e) || isProjectPickerKey(e),
				action: () => (openProjectPicker() ? undefined : NOT_HANDLED)
			}),
			registerShortcut({
				id: 'show-shortcuts',
				description: 'Show keyboard shortcuts',
				key: '/',
				cmdOrCtrl: true,
				category: 'general',
				action: () => { showKeyboardShortcuts = !showKeyboardShortcuts; }
			}),
			registerShortcut({
				id: 'show-shortcuts-question',
				description: 'Show keyboard shortcuts',
				key: '?',
				category: 'general',
				action: () => { showKeyboardShortcuts = true; }
			}),
			registerShortcut(closeModalShortcut([
				{ isOpen: () => showKeyboardShortcuts, close: () => { showKeyboardShortcuts = false; } },
				{ isOpen: () => showSpotlight, close: () => { showSpotlight = false; } },
				{ isOpen: () => showImportModal, close: () => { showImportModal = false; } },
				{ isOpen: () => showTagManager, close: () => { showTagManager = false; } }
			])),
			registerShortcut({
				id: 'open-settings',
				description: 'Open settings',
				key: ',',
				cmdOrCtrl: true,
				category: 'navigation',
				action: () => handleOpenFeature('settings')
			}),
			registerShortcut({
				id: 'open-profiles',
				description: 'Open agents',
				key: 'p',
				cmdOrCtrl: true,
				shift: true,
				category: 'navigation',
				action: () => handleOpenFeature('profile')
			}),
			registerShortcut({
				id: 'advanced-search',
				description: 'Search everything',
				key: 'f',
				cmdOrCtrl: true,
				shift: true,
				category: 'navigation',
				action: () => { showSpotlight = !showSpotlight; }
			})
		];
	}

	const bootstrapKey = $props.id();
	let cancelBootstrapPaint = () => {};
	let stopNotingTraversal = () => {};
	// Sign-out can take the page down while onMount still waits: it must stop there,
	// or this page's keys and listeners would outlive it and win over the next page's.
	let destroyed = false;
	onDestroy(() => { destroyed = true; stopNotingTraversal(); cancelBootstrapPaint(); cancelJourney('app.bootstrap', bootstrapKey); });
	onMount(async () => {
		// The root layout owns auth routing and delays this mount until verified.
		if (!$isAuthenticated) return;
		// Navigation origin includes auth + JS loading. This is bootstrap settled,
		// not proof that a restored transcript or all feature panels are ready.
		// Bounded, content-free milestones cover boots whose paint sample is
		// discarded after user activation/visibility changes: init vs reconcile.
		performance.clearMarks?.('shuffle:boot.init.end');
		performance.clearMarks?.('shuffle:boot.reconciled');
		const bootstrapOrigin = claimNavigationOrigin();
		if (bootstrapOrigin !== null) beginJourney('app.bootstrap', bootstrapKey, bootstrapOrigin);

		// Read a deep link before anything awaits: the chat surface shows its
		// loading state until the linked session opens below, instead of the
		// New Chat hero for the length of init and the first loads.
		const bootSearch = window.location.search;
		// Back or Forward while boot runs (a reader who reloaded and at once went
		// back) leaves the entry `bootSearch` was read on: that address is stale
		// by the time Settings is matched to it below.
		let traversedDuringBoot = false;
		const noteTraversal = () => { traversedDuringBoot = true; };
		window.addEventListener('popstate', noteTraversal);
		stopNotingTraversal = () => window.removeEventListener('popstate', noteTraversal);
		const deepLinkSessionId = deepLinkSessionIdFrom(bootSearch);
		const note = pendingOpening();
		const opening = !deepLinkSessionId && note?.generation === getInitGeneration() ? note : null;
		if (!opening) recoveringOpening.set(null);
		if (deepLinkSessionId) {
			pendingDeepLink.set(deepLinkSessionId);
			// A tapped agent notification also names the card to show (#2261).
			pendingFocus.set(deepLinkFocus(bootSearch, deepLinkSessionId));
			// Never a permanent spinner: if boot fails before the open, let go.
			setTimeout(() => pendingDeepLink.update((id) => (id === deepLinkSessionId ? null : id)), 20_000);
			// Show the linked chat from the first frame. The view saved by the
			// last visit (often another chat) must not render meanwhile.
			layout.openChat(deepLinkSessionId);
		}

		// The project catalog loads alongside init: a new chat's remembered
		// project and branch resolve against it, and the composer holds a send
		// until it has answered (#1636).
		const catalogLoad = Promise.all([appData.loadProjects(), appData.loadClusterProjects()]);
		// These reads do not depend on the restored selection. Start them while
		// preferences load, but keep ALL reconciliation below init's intent guard.
		// Short-lived build-time kill switch for the performance sprint.
		const loadIndependentData = () => Promise.all([
			appData.loadProfiles(), appData.loadSessions(), appData.loadApiUserSessions(), loadAllTags()
		]);
		const earlyData = import.meta.env.VITE_PERF_PARALLEL_BOOTSTRAP !== '0'
			? loadIndependentData() : null;

		// Initialize data. A deep link is bound here, before init awaits, in
		// place of the chat this tab last had open: that chat never shows and a
		// send never reaches it while the first loads run.
		const initializing = activeSession.init({ deepLinkSessionId });
		const initGeneration = getInitGeneration();
		await initializing;
		if (destroyed) return;
		performance.mark?.('shuffle:boot.init.end');
		// The layout's explicit New Chat wins over an older backend session
		// snapshot (see below). Settle that now, not after the loads: until then
		// the composer was bound to the old session, so a send went there and the
		// late newChat then wiped it from view (#1636).
		const layoutNewChatWon = !navigationClaimed && !hasBootSendClaim(getInitGeneration()) && !!$activeSession?.sessionId &&
			$activeView?.type === 'session' && ($activeView.sessionId ?? null) === null;
		if (layoutNewChatWon) activeSession.newChat();
		// What init left open. The composer works during the loads below, so a
		// different chat after them is one the user created or opened meanwhile,
		// and the reconcile must not close it (#811).
		const sessionAfterInit = $activeSession?.sessionId ?? null;
		// Keys and notification taps open chats, so they start once init has
		// restored this tab's chat and connected: moving on before that cancels
		// both. They do not wait for the loads below (#1859).
		registerShortcuts();
		openSessionEventHandler = (event: Event) => {
			const detail = (event as CustomEvent).detail;
			handleNotificationOpenSession(detail?.sessionId, detail?.focus);
		};
		window.addEventListener('open-session', openSessionEventHandler);
		// Finish the New Chat's remembered project and branch as soon as the
		// catalog is in, even under text typed while it loaded.
		const catalogLoaded = catalogLoad.then(() => activeSession.resolveComposerDefaultsAfterCatalog());
		await Promise.all([earlyData ?? loadIndependentData(), catalogLoaded]);
		if (destroyed) return;
		// Sessions were just loaded — seed the board-refresh debounce so the first
		// board render / focus event doesn't immediately refetch the same list.
		_lastBoardRefresh = Date.now();

		// Persisted profile may point to an ID that no longer exists
		// (deleted on another device / tab). Reconcile against the freshly
		// loaded profiles list before any new session is created, with the
		// composer's rule: a lone agent is chosen, several are left to the user.
		// A list that failed to load says nothing about the pick.
		if (appData.current.profilesLoaded) activeSession.reconcileDraftAgent(appData.current.profiles);

		// Same reconciliation for the restored session's LANE. init() adopts a
		// sessionId from a per-tab snapshot before any row exists, so this is the
		// first moment the row — the authority for which lane a session belongs
		// to — can be consulted.
		const restoredMode = activeSession.reconcileSessionMode(appData.current.sessions);

		// Sync layout.activeView with the restored session from activeSession.init().
		// These two stores persist independently (localStorage vs backend API) and can
		// diverge. Generally the backend-persisted session is authoritative, EXCEPT
		// when the layout explicitly says "new chat" (sessionId: null). The layout
		// uses synchronous localStorage, while the backend uses an async PUT that
		// may not complete before a page reload. When the user clicks "New Chat",
		// the layout immediately persists null, but the backend may still have the
		// old session. In that case, the layout's explicit "new chat" intent wins.
		const restoredSessionId = $activeSession?.sessionId ?? null;
		const currentViewSessionId = $activeView?.type === 'session' ? ($activeView.sessionId ?? null) : null;

		// Pull the sidepanel over to the restored session's lane, so a reload never
		// leaves the open session missing from the list beside it (the alignment
		// handleOpenSession does for a click). Only on the branches that actually
		// OPEN it: where the layout's explicit New Chat wins below, the lane the
		// user last chose is the one that compose belongs in.
		const followRestoredLane = () => { if (restoredMode) appMode.set(restoredMode, false); };

		// An empty landing is the new-session composer (handleNewSession below);
		// a surviving draft keeps the composer it was typed in.
		const hasDraft = hasComposerDraft($activeSession.draft);
		// A first message typed and sent during the loads: its chat (or the send
		// still creating it) is what the user is looking at now (#811).
		const changedDuringLoads = hasBootSendClaim(getInitGeneration()) || chatChangedDuringBoot(sessionAfterInit, $activeSession);
		if (!$activeView) {
			if (restoredSessionId) {
				followRestoredLane();
				layout.openChat(restoredSessionId);
			} else if (hasDraft || changedDuringLoads || hasBootProjectPick(initGeneration)) {
				// Do not clear a surviving draft, a first send still creating its
				// chat, or a project picked on the new-session screen during the
				// loads (#930), just because the layout snapshot is absent.
				layout.openChat(null);
			} else {
				// This is the initial landing, not a user navigation. Keep a phone
				// drawer or header popover opened during the loads (#975, #1188).
				activeSession.newChat({ initialLanding: true });
				layout.openChat(null);
			}
		} else if ($activeView.type === 'session' && currentViewSessionId === null && (restoredSessionId || layoutNewChatWon)) {
			// Layout says "new chat" but backend has a session — the user explicitly
			// clicked New Chat (layout persists synchronously) but the async backend
			// persist may not have completed. Respect the layout's explicit intent.
			// A session that appeared after init is not that stale one: a send
			// made it during the loads (the boot-send claim lets the layout
			// follow it early, createdChatToFollow), so it stays.
			if (!layoutNewChatWon && !changedDuringLoads) activeSession.newChat();
		} else if ($activeView.type === 'session' && currentViewSessionId !== restoredSessionId) {
			// Layout view and active session disagree — backend is authoritative
			followRestoredLane();
			layout.openChat(restoredSessionId);
		} else {
			// Layout and the restored session already agree (the ordinary reload).
			followRestoredLane();
		}
		bootReconciled = true;
		performance.mark?.('shuffle:boot.reconciled');
		finishBootReconciliation(initGeneration);

		// Deep-link: the Android shell opens `/?session=<id>` when a notification
		// is tapped. Open that session explicitly — it outranks the restored
		// session above (it's a fresh user intent) — then strip the param so a
		// refresh doesn't re-trigger it. Shared-DB cluster sessions appear in
		// $sessions on every install, so handleOpenSession resolves them and (when
		// the session is owned by another device) relays exactly like a click in
		// the Sessions board.
		if (deepLinkSessionId) {
			// Re-open with the row now loaded (lane, worktree). Skip it when the
			// linked chat already left: the server said it does not exist (the
			// "chat not found" notice is up) or the user went elsewhere meanwhile.
			// The chat has been open (and taking sends) since init, so this is a
			// reopen, not navigation: a send still waiting on it goes out (#1350).
			if (!navigationClaimed && $activeSession.sessionId === deepLinkSessionId) {
				handleOpenSession(deepLinkSessionId, undefined, { reopen: true });
			}
			const url = new URL(window.location.href);
			url.searchParams.delete('session');
			url.searchParams.delete('focus');
			history.replaceState(history.state, '', url.pathname + url.search + url.hash);
			// The open has bound the session (or will on the next frame when the
			// sidebar overlay closes first); its own loading state takes over.
			requestAnimationFrame(() => pendingDeepLink.set(null));
		}
		// A Settings address (`?settings=<page>`) opens that page; a chat link
		// outranks it and only clears it from the address bar. After a Back or
		// Forward during boot the entry now on screen says what to show.
		stopNotingTraversal();
		const settingsSearch = deepLinkSessionId ? '' : traversedDuringBoot ? window.location.search : bootSearch;
		openSettingsAddress(settingsSearch, navigationClaimed);

		cancelBootstrapPaint = finishJourneyAfterPaint('app.bootstrap', bootstrapKey);

		if (opening) {
			const place = activeSession.current;
			if (!navigationClaimed && pendingOpening()?.id === opening.id && initGeneration === getInitGeneration()
				&& !place.sessionId && !place.isCreatingWorktree && place.project === opening.project && place.projectV2Id === opening.shared) {
				if (opening.dispatched) {
					// init advanced the epoch. Adopt only the pre-init attempt whose
					// account, navigation and project still matched after the loads.
					const adopted = { ...opening, generation: initGeneration };
					keepOpening(adopted);
					recoveringOpening.set({ note: adopted, ready: true });
				} else {
					activeSession.setPendingRestorePrompt(opening.prompt, opening.paths);
					finishOpening(opening.id);
				}
			} else recoveringOpening.set(null);
		}

		// Sync from server when window regains focus / the tab becomes visible.
		// Keeps the sessions board fresh with cross-install mutations (e.g. a
		// session marked active on another install) that our board otherwise never
		// picks up until a manual reload.
		visibilityChangeHandler = () => {
			if (document.visibilityState === 'visible') {
				refreshBoardIfVisible();
			}
		};
		document.addEventListener('visibilitychange', visibilityChangeHandler);
		focusHandler = () => refreshBoardIfVisible();
		window.addEventListener('focus', focusHandler);

		// Initialize global STT
		cleanupGlobalStt = initGlobalStt();
	});

	onDestroy(() => {
		if (typeof window !== 'undefined') {
			if (visibilityChangeHandler) {
				document.removeEventListener('visibilitychange', visibilityChangeHandler);
			}
			if (focusHandler) {
				window.removeEventListener('focus', focusHandler);
			}
			if (openSessionEventHandler) {
				window.removeEventListener('open-session', openSessionEventHandler);
			}
		}
		shortcutRegistrations.forEach((reg) => reg.unregister());
		shortcutRegistrations = [];
		activeSession.destroy();
		if (cleanupGlobalStt) cleanupGlobalStt();
	});

	// ============================================
	// Data Loading
	// ============================================
	async function loadAllTags() {
		try {
			allTags = await getTags();
		} catch (e) {
			console.error('Failed to load tags:', e);
		}
	}

	// ============================================
	// Spotlight Search Handlers
	// ============================================
	function handleSpotlightSelectSession(session: { id: string }) {
		navigationClaimed = true;
		// The phone's Back returns to the chat search was opened over.
		visitSession(session.id);
		showSpotlight = false;
	}

	function handleSpotlightSelectAgent(id: string) {
		handleOpenFeature('profile', id);
		showSpotlight = false;
	}

	function handleSpotlightNewChat() {
		// The phone's Back returns to the chat search was opened over.
		if (platform.isMobile && $activeView?.type === 'session') pushNewChatHistory();
		handleNewSession();
		showSpotlight = false;
	}

	function handleSpotlightOpenSettings() {
		handleOpenFeature('settings');
		showSpotlight = false;
	}

	/** A Settings hit: land on that setting's row (it scrolls into view and flashes). */
	function handleSpotlightOpenSetting(target: SettingsTarget) {
		showSpotlight = false;
		if (settingsNav.mounted > 0 && $activeView?.type === 'settings') settingsNav.go(target);
		else handleOpenFeature('settings', encodeTarget(target));
	}

	// ============================================
	// Import Session Handlers
	// ============================================
	async function handleImportSuccess(data: { sessionId: string; title: string; messageCount: number }) {
		const { sessionId } = data;
		await appData.loadSessions();
		visitSession(sessionId);
		showImportModal = false;
	}

	// ============================================
	// Tag Manager Handlers
	// ============================================
	async function handleTagManagerClose() {
		showTagManager = false;
		await loadAllTags();
		await appData.loadSessions($sessionsTagFilter);
	}
	watchResources(["tags"], () => loadAllTags());

	// Everything waiting on you (spec §5: prompts, Vault and the open
	// session's prose question), shown in the tab title so a backgrounded tab
	// still says when an agent is blocked on you.
	// Other sessions count a prose question this tab saw when it left them.
	// A list refresh carrying a newer user-message revision than the one seen
	// when this tab left a questioning session means the user answered from
	// elsewhere (the WS frame path is in ws-message-handlers).
	$effect(() => observeSessionRows($sessions));
	// Settings > Memory's memory health answer is the owner's only: signing out
	// (also the way to another account) or losing owner rights forgets it. The
	// reset is the cleanup, not a branch for the signed-out state: signing out
	// unmounts this page before an effect could see that state.
	$effect(() => {
		if (!$isAuthenticated || !$isAdmin) return;
		return () => untrack(() => memoryHealth.reset());
	});
	// The owner's agent (#2261): the pinned row, the start entry and the
	// agent chat's greeting read it. Watched here, not in the sidebar, because
	// a narrow window mounts the sidebar only while it is open. Signing out
	// or losing owner rights forgets it, and its actions with it (same cleanup
	// rule as above): no email body or recipient outlives the session.
	const accountKey = $derived.by(() => {
		const who = $auth.status?.preference_identity;
		return who ? `${who.user_type}:${who.user_id}` : null;
	});
	$effect(() => {
		if (!$isAuthenticated || !$isAdmin) return;
		const owner = accountKey;
		const stop = untrack(() => ownerAgent.watch(owner));
		return () => untrack(() => { stop(); ownerAgent.reset(); agentActions.reset(); });
	});
	const groupToolCalls = $derived(chatPreferences.current?.groupToolCalls !== false);
	const openId = $derived($activeSession?.sessionId ?? null);
	const proseWaits = $derived(waitingProseSessions($proseQuestionSessions));
	const openNeeds = $derived(openSessionNeeds(
		$activeSession ?? {},
		groupToolCalls,
		!!openId && proseWaits.has(openId),
		openProseSetAside($proseQuestionDismissals, openId, $activeSession?.messages)
	));
	const openInput = (id: string) => sessionNeedsInput(id === openId, openNeeds, groupToolCalls && proseWaits.has(id));
	// The owner's agent counts once while its pinned row says "Needs you", as in
	// the Chats badge, whatever is waiting there: a card, an action, a post.
	const agent = $derived($isAdmin ? ownerAgent.current : null);
	const agentChatId = $derived(agent?.conversation_session_id ?? null);
	const agentNeeds = $derived.by(() => {
		if (!agent || !agentChatId) return false;
		const session = $sessions.find((s) => s.id === agentChatId && isVisibleSidebarSession(s, null));
		return agentNeedsYou(agent, session ? {
			session,
			attention: $backgroundPermissions.get(session.id) ?? null,
			vault: ($vaultPending.get(session.id) ?? 0) > 0,
			open: openInput(session.id)
		} : null);
	});
	const needsYouBySession = $derived.by(() => {
		const counts = new Map<string, number>();
		if (agentNeeds && agentChatId) counts.set(agentChatId, 1);
		for (const s of $sessions) {
			if (s.hidden || s.id === agentChatId) continue;
			const count = countNeedsYou(s, $backgroundPermissions.get(s.id), $vaultPending.get(s.id), openInput(s.id));
			if (count > 0) counts.set(s.id, count);
		}
		return counts;
	});
	const needsYouCount = $derived([...needsYouBySession.values()].reduce((total, count) => total + count, 0));
	// The phone's app bar, search and new-chat screen show which chats wait while
	// the drawer is closed. They follow the sidebar's lane (`sidebarGroup`): no
	// settled or unlisted chat, and a failed one counts.
	const phone = $derived(platform.isMobile);
	const liveKeys = $derived(phone && $projectCatalogReady ? liveProjectKeys($projects, $clusterProjects) : null);
	/** As in the sidebar: only a send of this tab's bridges the wait for the server's run start. */
	const sendingId = $derived($activeSession?.optimisticStreaming ? openId : null);
	// A snooze that has run out counts as Active at once, as in the drawer; the
	// server's wake lands a moment later.
	let now = $state(Date.now());
	$effect(() => {
		if (!phone) return;
		const soonest = Math.min(...$sessions.map((s) => snoozeUntilMs(s) ?? Infinity).filter((at) => at > now));
		if (!Number.isFinite(soonest)) return;
		const timer = setTimeout(() => (now = Date.now()), Math.min(Math.max(soonest - Date.now() + 50, 0), 2 ** 31 - 1));
		return () => clearTimeout(timer);
	});
	/** "waiting ids|failed ids": one string, so a change that moves no chat stops here. */
	const phoneLane = $derived.by(() => {
		if (!phone) return '|';
		const waiting = agentNeeds && agentChatId ? [agentChatId] : [];
		const failed: string[] = [];
		for (const s of $sessions) {
			const active = !!s.is_active || isSnoozeDue(s, now);
			if (!active || s.id === agentChatId || !isVisibleSidebarSession(s, liveKeys, $clusterCatalogIncomplete)) continue;
			const status = rowStatus(s, {
				streaming: $streamingSessions.has(s.id) || s.id === sendingId,
				optimisticStreaming: s.id === sendingId,
				attention: $backgroundPermissions.get(s.id),
				vaultPending: $vaultPending.get(s.id),
				isActive: active,
				open: openInput(s.id)
			});
			if (sidebarGroup(status, active) === 'needs') (status === 'failed' ? failed : waiting).push(s.id);
		}
		return `${waiting.join(' ')}|${failed.join(' ')}`;
	});
	$effect(() => {
		const [waiting, failed] = phoneLane.split('|').map((ids) => (ids ? ids.split(' ') : []));
		needsYou.failed = failed;
		needsYou.ids = [...waiting, ...failed];
	});
	$effect(() => () => { needsYou.ids = []; needsYou.failed = []; });
</script>

<svelte:head>
	<title>{attentionTitle('AI Shuffle', needsYouCount)}</title>
</svelte:head>

{#if !$isAuthenticated}
	<div class="flex items-center justify-center h-screen bg-background">
		<p class="text-muted-foreground">Checking connection...</p>
	</div>
{:else}
	<VoiceIsland onReturn={visitSession} />
	<!-- App shell (desktop AppLayout or the mobile app's layout) around MainPanel -->
	{@render shell({
		isAdmin: $isAdmin,
		onNewSession: handleNewSession,
		onSettledOpenSession: handleNewSession,
		onOpenSession: handlePickSession,
		onOpenFeature: handleOpenFeature,
		onOpenSpotlight: (onPicked) => { onSpotlightPicked = onPicked; showSpotlight = true; }
	})}

	<!-- ========================================== -->
	<!-- MODALS -->
	<!-- ========================================== -->

	<!-- Spotlight Search (Cmd+K) -->
	<SpotlightSearch
		visible={showSpotlight}
		sessions={$sessions}
		currentProjectId={$activeSession?.project}
		onClose={() => showSpotlight = false}
		onPicked={() => onSpotlightPicked?.()}
		onSelectSession={handleSpotlightSelectSession}
		onSelectAgent={handleSpotlightSelectAgent}
		onOpenFeature={handleOpenFeature}
		onNewChat={handleSpotlightNewChat}
		onOpenSettings={handleSpotlightOpenSettings}
		onOpenSetting={handleSpotlightOpenSetting}
		onImportSession={() => { showSpotlight = false; showImportModal = true; }}
		onManageTags={() => { showSpotlight = false; showTagManager = true; }}
		onMessageAllActive={() => {
			showSpotlight = false;
			openBroadcastDialog();
		}}
	/>

	<!-- Keyboard Shortcuts Modal -->
	<KeyboardShortcutsModal open={showKeyboardShortcuts} onClose={() => showKeyboardShortcuts = false} />

	<!-- Import Session Modal -->
	<ImportSessionModal
		bind:show={showImportModal}
		onclose={() => showImportModal = false}
		onimported={handleImportSuccess}
	/>

	<!-- Tag Manager Modal -->
	{#if showTagManager}
		<TagManager
			onclose={handleTagManagerClose}
			ontagsupdated={() => loadAllTags()}
		/>
	{/if}
{/if}
