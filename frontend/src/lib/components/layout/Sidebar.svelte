<script module lang="ts">
	import type { Lane } from './sidebar/lanes';
	import { activeSession as openSession } from '$lib/stores/active-session';
	import { activeView as shownView, viewOwnsPanel } from '$lib/stores/layout.svelte';

	/** The section each row was last shown in. While the list is mounted it
	 *  covers every row on screen. When a narrow window's drawer (or the
	 *  phone's) unmounts the list, only the open chat's entry is kept, so the
	 *  chat the user stayed on is where they left it when the drawer opens
	 *  again; every other row was out of sight and goes where it belongs. */
	let lastShownLanes = new Map<string, Lane>();
	// A prompt and a failed retry share a lane but not the same hold on it.
	let shownPrompts = new Set<string>();
	/** The open chat whose lane outlives an unmounted list, if any. */
	let keptFor: string | null = null;

	function keepOnly(id: string | null): void {
		const lane = id ? lastShownLanes.get(id) : undefined;
		lastShownLanes = id && lane ? new Map([[id, lane]]) : new Map();
		shownPrompts = id && lane && shownPrompts.has(id) ? new Set([id]) : new Set();
		keptFor = id && lane ? id : null;
	}

	// Leaving that chat while the list is unmounted ends its hold: the user
	// is no longer on it, even if they come back before the drawer opens.
	// A full page (Settings, Notes…) leaves the chat's id in place, so
	// opening one counts as leaving too.
	openSession.subscribe((s) => {
		if (keptFor !== null && s?.sessionId !== keptFor) keepOnly(null);
	});
	shownView.subscribe((v) => {
		if (keptFor !== null && viewOwnsPanel(v?.type)) keepOnly(null);
	});

	/** Tests only: start from a list that has shown nothing. */
	export function forgetShownLanes(): void {
		keepOnly(null);
	}
</script>

<script lang="ts">
	import { sidebarGroups } from '$lib/stores/expansion-preferences';
	/**
	 * Sidebar — the inbox: every chat, on every page.
	 *
	 * Desktop: a top row (hide, what the list shows, Away, notifications), the
	 * owner's agent on its own card, then a headline that counts and the rows:
	 * needs you, working, new replies, the rest, with a gap between them and no
	 * headers, then Snoozed and Settled, held just above the Ask bar. The bar holds the menu, New chat and
	 * search. Rows carry no button that answers a chat.
	 *
	 * Rows follow the inbox model. Swipe left settles an active session (or
	 * brings a settled or snoozed one back); swipe right opens the snooze
	 * picker for that row, which snoozes it once a time is picked. A long press starts a
	 * multi-select whose bar offers the same moves in bulk. On desktop the
	 * same moves sit in each row's hover actions.
	 *
	 * A chat can be moved among the chats it stands with (the phone: its project's):
	 * drag it with a mouse, hold then drag it on touch, or press Alt and an
	 * arrow key. The order is kept with the account.
	 *
	 * Overlays (the filter, the snooze picker) live inside the panel, so on
	 * desktop they never cover the chat. On the phone they are bottom sheets.
	 *
	 * On the phone this is the home screen, full size: a large headline that says
	 * how many chats need you and how many work, then plain rows (needs you,
	 * working, the rest), then Snoozed and Settled. It has no rail: the shell's
	 * bar at the thumb (`homeBar`) holds the menu, New chat and search. A long
	 * press opens Chat actions with the row selected; tapping more rows then
	 * selects them too.
	 */
	import { onDestroy, onMount, tick, untrack, type Snippet } from 'svelte';
	import type { AnimationConfig } from 'svelte/animate';
	import { cubicOut } from 'svelte/easing';
	import {
		ChevronDown,
		ChevronRight,
		ChevronLeft,
		Loader2,
		X,
		Check,
		Undo2,
		AlarmClock,
		Folder,
		Ellipsis,
		Megaphone
	} from 'lucide-svelte';
	import type { Session } from '$lib/api/client';
	import { getPullRequests, type PullRequest } from '$lib/api/github';
	import {
		appData,
		sessions,
		projects,
		clusterProjects,
		projectCatalogReady,
		clusterCatalogIncomplete,
		sessionsHasMore,
		settledTotal,
		sessionListStatus
	} from '$lib/stores/app-data.svelte';
	import { groups as userGroups, organizeByGroups } from '$lib/stores/groups.svelte';
	import { activeSession, streamingSessions, compactingSessions, backgroundPermissions } from '$lib/stores/active-session';
	import { vaultPending } from '$lib/stores/vault';
	import { proseQuestionDismissals, proseQuestionSessions, withoutSession } from '$lib/stores/session/prose-questions';
	import { openProseSetAside, waitingProseSessions } from '$lib/stores/session/prose-waits';
	import { chatPreferences } from '$lib/stores/chatPreferences.svelte';
	import { activeView, layout } from '$lib/stores/layout.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { notify } from '$lib/stores/notifications';
	import NotificationCenter from '$lib/components/NotificationCenter.svelte';
	import AwayAllChatsSwitch from './AwayAllChatsSwitch.svelte';
	import DesktopUpdateButton from './sidebar/DesktopUpdateButton.svelte';
	import SessionCard from './SessionCard.svelte';
	import SessionContextMenu from './SessionContextMenu.svelte';
	import AskBar from './sidebar/AskBar.svelte';
	import { openChatLine } from './sidebar/open-chat-line';
	import type { PanelBadge } from './PanelControl.svelte';
	import PanelToggle from './view/PanelToggle.svelte';
	import SidebarSheet from './sidebar/SidebarSheet.svelte';
	import ChatActionsSheet from './sidebar/ChatActionsSheet.svelte';
	import SnoozePicker from './sidebar/SnoozePicker.svelte';
	import { startChatIn } from './sidebar/start-chat-in';
	import BroadcastDialog, { type BroadcastCandidate } from './sidebar/BroadcastDialog.svelte';
	import { broadcastDialog, hostBroadcastDialog, openBroadcastDialog, closeBroadcastDialog } from '$lib/stores/broadcast-dialog.svelte';
	import type { SheetAnchor } from './sidebar/sheet-anchor';
	import { reducedMotion, springs } from '$lib/motion/spring';
	import { play } from '$lib/motion/move';
	import { sidePanel } from '$lib/stores/view-panel.svelte';
	import { byPlace, placeRows } from './sidebar/lanes';
	import { movedPlaces } from './sidebar/chat-order';
	import { glideRows, reordered, RowMove } from './sidebar/row-move.svelte';
	import { endGlide, glideFrom, placesIn, SelectionGlide } from './sidebar/list-glide';
	import { sidebarChatPlaces } from '$lib/stores/sidebar-chat-places';
	import AgentRow from './sidebar/AgentRow.svelte';
	import { agentRowState } from './sidebar/agent-row';
	import { ownerAgent } from '$lib/stores/agent.svelte';
	import { rowKeyTarget } from './sidebar/row-keys';
	import { overlayEntry } from '$lib/navigation/app-history.svelte';
	import { buildWorkspacePickerItems, selectedPickerId } from './workspace-catalog';
	import {
		branchLabel,
		rowStatus,
		sessionStartedAt,
		projectIdentity,
		sessionTimestamp,
		sessionDeviceId,
		foldedProjectKeys,
		formatAgo,
		groupedProjectKey,
		isVisibleSidebarSession,
		isAttentionStatus,
		isFinishedStatus,
		sidebarGroup,
		snoozeUntilMs,
		openSessionNeeds,
		sessionNeedsInput,
		liveProjectKeys,
		workloadCounts,
		workloadSummary,
		UNGROUPED_PROJECT,
		WORKLOAD_KEYS,
		type SessionCardStatus
	} from './session-card-data';
	import { observeResults, seeResult, stopObservingResults, unreadResults } from '$lib/stores/session/unread-results';

	interface Props {
		isAdmin?: boolean;
		onNewSession: () => void;
		/** Settled the session currently open in the main panel — same as New Session. */
		onSettledOpenSession: () => void;
		onOpenSession: (sessionId: string) => void;
		onOpenSpotlight?: () => void;
		/** The phone keeps home mounted under a chat or page: whether home is on screen. */
		drawerOpen?: boolean;
		/** Phone: the bar at the thumb. `ask` starts a chat, in the project the list is filtered to. */
		homeBar?: Snippet<[{ ask: () => void; askLabel: string }]>;
		/** Phone: one line under the headline (the connected worker). */
		homeNote?: Snippet;
		/** Phone: where an update's state and choices are (the Workers sheet). */
		onOpenUpdates?: () => void;
		/** Desktop: the page menu (DeskMenu), which the shell owns. */
		menuOpen?: boolean;
		onMenu?: (button: HTMLElement) => void;
		onMenuClose?: () => void;
		/** Out: what the chats are doing, for the control that stands in for a hidden panel. */
		badge?: PanelBadge | null;
		/** Desktop: what stands over the bar. The chats stay mounted under a page's list and search. */
		view?: 'chats' | 'page' | 'search';
		/** The panel has room beside the card, so pages keep their lists here. */
		holdsLists?: boolean;
		onBack?: () => void;
		/** Out: whether the menu may offer a manual update check. */
		canCheck?: boolean;
	}

	let {
		isAdmin = false,
		onNewSession,
		onSettledOpenSession,
		onOpenSession,
		onOpenSpotlight,
		drawerOpen = true,
		homeBar,
		homeNote,
		onOpenUpdates,
		menuOpen = false,
		onMenu = () => {},
		onMenuClose = () => {},
		badge = $bindable(null),
		view = 'chats',
		holdsLists = false,
		onBack = () => {},
		canCheck = $bindable(false)
	}: Props = $props();

	// Statuses whose elapsed timer ticks live (1s) rather than showing a coarse age.
	// A parked session's total keeps counting while its background work runs.
	const LIVE_TICK_STATUSES: ReadonlySet<string> = new Set([
		'working',
		'parked',
		'needs_permission',
		'has_question',
		'await'
	]);

	// The list starts capped; "All sessions" grows it in place (the board is gone).
	const SETTLED_LIMIT = 30;
	const SHOW_MORE_STEP = 50;
	// Pages one "Load older sessions" click may fetch while looking for a row
	// this list can show. Rows from removed projects or devices, or outside the
	// project/device filter, are dropped here, so one page can add nothing.
	const OLDER_PAGES_PER_CLICK = 5;
	// "Show fewer" can appear under the pointer the moment the last page lands.
	// A click that fast belongs to the load, not to a request to collapse.
	const SHELF_SETTLE_MS = 500;

	// Needs you and Active have no header, so a fold saved when they did would
	// hide their rows with nothing to open them.
	const collapsedGroups: Record<string, boolean> = $derived({ settled: true, ...$sidebarGroups, needs: false, active: false });
	/** Desktop: rows stand under their project's name. Off, a row names its own. */
	const GROUPED = 'by-project';
	const groupedByProject = $derived(!platform.isMobile && !!collapsedGroups[GROUPED]);
	/** A project's fold key inside a lane. */
	const projectFold = (lane: string, key: string) => `project:${lane}:${key}`;
	let snoozedFoot = $state<HTMLElement>();
	let settledFoot = $state<HTMLElement>();
	/** How far the rows fade out above a held line (`.foot::before`). */
	const FOOT_FADE_PX = 16;
	/** Snoozed and Settled wait above the bar while their rows lie below the fold:
	 *  opening one brings them up, and so does a click when it is open down there already. */
	async function toggleFoot(key: 'snoozed' | 'settled') {
		const foot = key === 'snoozed' ? snoozedFoot : settledFoot;
		/** How far the first thing in the lane (a chat, a folded project, or only the button that
		 *  loads older ones) reaches behind what is held below it: the Settled line, or the bar. */
		const hidden = () => {
			const first = listRef?.querySelector(`[data-group="${key}"] :is([data-session-card], .proj-head.closed), .${key}-foot + .shelf`);
			if (!listRef || !first) return 0;
			const edge = key === 'snoozed' && settledFoot
				? settledFoot.getBoundingClientRect().top - FOOT_FADE_PX
				: listRef.getBoundingClientRect().bottom - (parseFloat(getComputedStyle(listRef).paddingBottom) || 0);
			return first.getBoundingClientRect().bottom - edge;
		};
		if (collapsedGroups[key]) {
			toggleGroup(key);
			await tick();
		} else if (hidden() < 1) {
			toggleGroup(key);
			return;
		}
		const rows = foot?.nextElementSibling;
		if (!listRef || !foot || !rows || hidden() < 1) return;
		// Where the line itself lies in the list, which is not where it is held.
		const at = rows.getBoundingClientRect().top - foot.offsetHeight - listRef.getBoundingClientRect().top;
		listRef.scrollBy({ top: Math.max(hidden(), at - listRef.clientHeight * 0.25), behavior: reducedMotion() ? 'auto' : 'smooth' });
	}

	function toggleGroup(name: string) {
		sidebarGroups.set({ ...collapsedGroups, [name]: !collapsedGroups[name] });
	}
	// Opening or closing a group at the bottom of the panel moves its header out
	// from under the pointer, and a row can take its place. A second click that
	// fast on the same spot is the other half of a double-click on the header,
	// not a wish to open that row. A click anywhere else goes through.
	const GROUP_SETTLE_MS = 500;
	const SAME_SPOT_PX = 10;
	let headerClick = { at: 0, x: 0, y: 0 };
	function dropStrayClick(event: MouseEvent) {
		// Keyboard activation has no position and never follows a moving header.
		if (event.detail === 0) return;
		if (event.target instanceof Element && event.target.closest('.sect, .proj-head')) {
			headerClick = { at: Date.now(), x: event.clientX, y: event.clientY };
			return;
		}
		if (Date.now() - headerClick.at >= GROUP_SETTLE_MS) return;
		if (Math.hypot(event.clientX - headerClick.x, event.clientY - headerClick.y) > SAME_SPOT_PX) return;
		event.preventDefault();
		event.stopPropagation();
	}

	// ---------------------------------------------------------------- clock
	// One shared ticker drives every card's timer: 1s while something is live,
	// a lazy 30s otherwise (settled cards only show coarse ages).
	let now = $state(Date.now());
	let tickTimer: ReturnType<typeof setInterval> | null = null;
	let tickFast = false;

	function retick(fast: boolean) {
		if (tickTimer && tickFast === fast) return;
		if (tickTimer) clearInterval(tickTimer);
		tickFast = fast;
		tickTimer = setInterval(() => { now = Date.now(); }, fast ? 1000 : 30000);
	}

	onDestroy(() => {
		if (tickTimer) clearInterval(tickTimer);
		if (prRefreshTimer) clearTimeout(prRefreshTimer);
		keepOnly(openChatId);
		rowMove.destroy();
		stopObservingResults();
	});

	// ---------------------------------------------------------------- data
	const activeId = $derived($activeSession.sessionId);
	const projectsById = $derived(new Map($projects.map((p) => [p.id, p])));
	// Null until the catalog has answered: no project can be proven removed
	// before then, so the first paint already lists every row it will (#804).
	const liveKeys = $derived($projectCatalogReady ? liveProjectKeys($projects, $clusterProjects) : null);
	// Every session, with or without a project, is listed together. This is
	// the one place rows are excluded (hidden rows): the
	// filter options, `rows`, the three groups and the PR-branch fetch set all
	// derive from `sidebarSessions`. A catalog that left out a slow worker
	// cannot prove another worker's project removed.
	const sidebarSessions = $derived(
		$sessions.filter((s) => isVisibleSidebarSession(s, liveKeys, $clusterCatalogIncomplete))
	);
	// The project and device filters offer what the lanes can show: the
	// always-on agent's conversation is its own pinned row, never in a lane, so
	// it adds no "No project" or worker option of its own (#2261).
	const filterSessions = $derived.by(() =>
		agentChatId ? sidebarSessions.filter((s) => s.id !== agentChatId) : sidebarSessions
	);

	// A row's right-click menu. It reads the live row, so a chat deleted or
	// hidden while its menu is open takes the menu with it.
	let rowMenu = $state<{ id: string; x: number; y: number } | null>(null);
	const rowMenuSession = $derived(rowMenu ? (sidebarSessions.find((s) => s.id === rowMenu?.id) ?? null) : null);
	function openRowMenu(id: string, x: number, y: number) {
		rowMenu = { id, x, y };
	}
	// The menu floats in <body>: it goes with the list when the list is hidden
	// (Ctrl+B collapses it, or the phone leaves home). So does the row held under the mouse: a hidden list gets no
	// pointerleave. Only these flags: the layout object is replaced each time the
	// account's settings are read again, and the phone's always says collapsed.
	$effect(() => {
		if (phone ? drawerOpen : !listHidden) return;
		rowMenu = null;
		hoveredRowId = null;
		untrack(() => rowMove.cancel());
	});

	// User-wide run and task updates own sidebar state, not transcript replay.
	// A cached turn/task can be out of date when a session is selected. Only a
	// local send bridges the wait for the server's run-start broadcast. The open
	// chat's own feed can confirm the turn first: the bridge holds until the
	// broadcast is here, or the row would leave Working and come straight back.
	let sentTo: string | null = null;
	const activeStreamingId = $derived.by(() => {
		const { sessionId, optimisticStreaming, isStreaming: running } = $activeSession;
		if (optimisticStreaming) sentTo = sessionId;
		else if (sentTo !== sessionId || !running || (sentTo && $streamingSessions.has(sentTo))) sentTo = null;
		return sentTo;
	});
	// The open session's own prompts and prose question (spec §5). The answer
	// object is reference-stable, so a streaming fold that changes none of it
	// leaves the rows be.
	const groupToolCalls = $derived(chatPreferences.current?.groupToolCalls !== false);
	const proseWaits = $derived(waitingProseSessions($proseQuestionSessions));
	const openNeedsNow = $derived(openSessionNeeds(
		$activeSession,
		groupToolCalls,
		!!activeId && proseWaits.has(activeId),
		openProseSetAside($proseQuestionDismissals, activeId, $activeSession.messages)
	));
	// Null while the open session waits on nothing, so switching sessions does
	// not re-derive every row.
	const openNeedsId = $derived(
		openNeedsNow.permissions > 0 || openNeedsNow.questions > 0 || openNeedsNow.proseQuestion ? activeId : null
	);
	// Prose questions remembered for sessions that are not open; the open one
	// reads its own transcript instead.
	const rememberedProse = $derived(withoutSession(proseWaits, activeId));
	const streamingMap = $derived($streamingSessions);
	// The open chat reads its compaction from its own feed; every other chat
	// from the server's compaction frames.
	const activeCompacting = $derived($activeSession.liveCompaction?.phase === 'running');

	function isStreaming(id: string): boolean {
		return streamingMap.has(id) || activeStreamingId === id;
	}

	function isCompacting(id: string): boolean {
		return id === activeId ? activeCompacting : $compactingSessions.has(id);
	}

	function projectLabel(s: Session): string {
		if (s.project_name) return s.project_name;
		if (s.project_id) return projectsById.get(s.project_id)?.name || 'No project';
		return 'No project';
	}

	// --- open-PR detection ---------------------------------------------------
	// A session whose logical branch has an open PR shows "PR Opened" instead of
	// Done. Open PRs are fetched per project and cached until the session list
	// changes; a failed fetch just means no PR badge (never an error surface).
	let openPrBranches = $state<Map<string, Set<string>>>(new Map());
	let prFetchToken = 0;

	const prProjects = $derived.by((): { projectId: string; branches: Set<string> }[] => {
		const wanted = new Map<string, Set<string>>();
		for (const s of sidebarSessions) {
			// Persisted PR state is the source of truth; only poll GitHub for
			// rows that have never been written (pre-migration / never reconciled).
			if (s.pr_state) continue;
			const branch = branchLabel(s);
			if (!branch || !s.project_id) continue;
			let set = wanted.get(s.project_id);
			if (!set) wanted.set(s.project_id, (set = new Set()));
			set.add(branch);
		}
		return [...wanted.entries()].map(([projectId, branches]) => ({ projectId, branches }));
	});

	/** Identity of the (project, branch) set the PR badges depend on. */
	const prProjectsKey = $derived(
		prProjects.map((p) => `${p.projectId}\u0000${[...p.branches].sort().join('\u0001')}`).join('\u0002')
	);

	function prMapsEqual(a: Map<string, Set<string>>, b: Map<string, Set<string>>): boolean {
		if (a.size !== b.size) return false;
		for (const [key, branches] of a) {
			const other = b.get(key);
			if (!other || other.size !== branches.size) return false;
			for (const branch of branches) if (!other.has(branch)) return false;
		}
		return true;
	}

	async function refreshOpenPrs() {
		const token = ++prFetchToken;
		const projectIds = prProjects.map((p) => p.projectId);
		const previous = openPrBranches;
		const next = new Map<string, Set<string>>();
		await Promise.all(
			projectIds.map(async (projectId) => {
				try {
					const prs: PullRequest[] = await getPullRequests(projectId, 'open', 100);
					if (token !== prFetchToken) return;
					next.set(projectId, new Set(prs.map((pr) => pr.head_branch)));
				} catch {
					// A transient failure (auth blip, rate limit, offline) must not
					// blank a badge that is already on screen — carry the last known
					// set for this project instead of dropping to "no PR".
					const known = previous.get(projectId);
					if (known) next.set(projectId, known);
				}
			})
		);
		if (token !== prFetchToken) return;
		// Only publish a genuinely different result: a new Map identity would
		// re-derive every card row for nothing.
		if (!prMapsEqual(previous, next)) openPrBranches = next;
	}

	// Refetch only when the set of (project, branch) pairs actually changes.
	//
	// R8: the dedupe key used to be computed and never compared, so this effect
	// re-ran on every $sessions emission (the filter above hands it a new array
	// identity each time) and fired getPullRequests(…, 100) for EVERY project —
	// a GitHub call burst per turn completion. The key is now actually the gate,
	// and changes after the first fetch are debounced.
	const PR_REFRESH_DEBOUNCE_MS = 2000;
	let lastPrKey: string | null = null;
	let prFetchedOnce = false;
	let prRefreshTimer: ReturnType<typeof setTimeout> | null = null;

	$effect(() => {
		const key = prProjectsKey;
		if (key === lastPrKey) return;
		lastPrKey = key;
		if (prRefreshTimer) {
			clearTimeout(prRefreshTimer);
			prRefreshTimer = null;
		}
		// First real project set: fetch straight away so the badge is not held
		// back by the debounce on first paint. Everything after that trails.
		if (key && !prFetchedOnce) {
			prFetchedOnce = true;
			untrack(() => void refreshOpenPrs());
			return;
		}
		prRefreshTimer = setTimeout(() => {
			prRefreshTimer = null;
			void refreshOpenPrs();
		}, PR_REFRESH_DEBOUNCE_MS);
	});

	// --- filters -----------------------------------------------------------
	let projectFilter = $state<string | null>(null);
	let deviceFilter = $state<string | null>(null);

	interface FilterOption { id: string; label: string }
	/** A project option with the local project ids its group may be saved under. */
	interface ProjectFilterOption extends FilterOption { ids: string[] }

	// One name per project, so the name (and the project's place, which goes by
	// it) never depends on which of its chats a lane holds or which history
	// pages have loaded: chats of one linked project can carry different names
	// from different workers. This worker's own project list names it first (a
	// rename there is the owner's word), then the shared catalog for projects
	// that live only elsewhere; only a project in neither goes by its oldest
	// chat in the list. Only a link group is shared: an unlinked `local:<id>`
	// key names a project on whichever worker owns the chat, so a local project
	// names it only when the group holds one of this worker's own chats (a
	// peer's chat may merely share the slug).
	const catalogNames = $derived.by(() => {
		const shared = new Map<string, string>();
		const unlinked = new Map<string, string>();
		// An unlinked catalog row is as ambiguous as any `local:<id>` key, and
		// this worker's own unlinked projects are named from its list below.
		for (const c of $clusterProjects) {
			if (c.origin && c.name && !c.origin.startsWith('local:')) shared.set(c.origin, c.name);
		}
		const local = new Set<string>();
		for (const p of $projects) {
			const key = projectIdentity({ link_group_id: p.link_group_id, id: p.id });
			if (!key || !p.name || local.has(key)) continue;
			local.add(key);
			// A copied folder can carry a `local:` link group: still not shared.
			(key.startsWith('local:') ? unlinked : shared).set(key, p.name);
		}
		return { shared, unlinked };
	});
	// A duplicate folded into another project groups with that project.
	const foldedKeys = $derived(foldedProjectKeys($clusterProjects));
	const groupKey = (s: Session) => groupedProjectKey(s, foldedKeys);
	const projectNames = $derived.by(() => {
		const oldest = new Map<string, { at: number; id: string; name: string }>();
		const ownHere = new Set<string>();
		for (const s of filterSessions) {
			const key = groupKey(s);
			if (!s.is_remote) ownHere.add(key);
			const at = sessionStartedAt(s);
			const seen = oldest.get(key);
			if (seen && (seen.at < at || (seen.at === at && seen.id < s.id))) continue;
			oldest.set(key, { at, id: s.id, name: key === UNGROUPED_PROJECT ? 'No project' : projectLabel(s) });
		}
		const { shared, unlinked } = catalogNames;
		return new Map([...oldest].map(([key, { name }]) => [
			key,
			(ownHere.has(key) ? unlinked.get(key) : undefined) ?? shared.get(key) ?? name,
		]));
	});

	const projectOptions = $derived.by((): ProjectFilterOption[] => {
		const map = new Map<string, ProjectFilterOption>();
		for (const s of filterSessions) {
			const key = groupKey(s);
			let option = map.get(key);
			if (!option) {
				option = { id: key, label: projectNames.get(key) ?? (key === UNGROUPED_PROJECT ? 'No project' : projectLabel(s)), ids: [] };
				map.set(key, option);
			}
			// Only this worker's chats carry a local project id; a peer's id names
			// a project on that worker and can collide with an unrelated one here.
			// A chat started here from a peer may carry only its `local:<id>` origin.
			const localId = s.is_remote ? null : s.project_id || (key.startsWith('local:') ? key.slice('local:'.length) : null);
			if (localId && !option.ids.includes(localId)) option.ids.push(localId);
		}
		// A peer's chat reaches its local clones only through an explicit link
		// group; an unlinked `local:<id>` key names a project on that worker.
		for (const p of $projects) {
			const option = p.link_group_id ? map.get(p.link_group_id) : undefined;
			if (option && !option.ids.includes(p.id)) option.ids.push(p.id);
		}
		return [...map.values()].sort((a, b) => a.label.localeCompare(b.label));
	});
	// The user's project groups are folders here too: a group chip opens its
	// projects, the Back chip returns.
	let filterGroup = $state<string | null>(null);
	const projectFilterGroups = $derived.by(() => {
		const organized = organizeByGroups(projectOptions, 'projects', $userGroups, (o) => o.ids);
		const rows = organized.groupOrder
			.map((g) => ({ name: g.name, options: organized.grouped.get(g.name) ?? [] }))
			.filter((g) => g.options.length > 0);
		return { rows, ungrouped: rows.length ? organized.ungrouped : projectOptions };
	});
	const openFilterGroup = $derived(projectFilterGroups.rows.find((g) => g.name === filterGroup) ?? null);
	let filterOpts = $state<HTMLElement | null>(null);
	// The chip that held focus is removed on drill-in and on Back: move focus to
	// its counterpart so a keyboard user is not dropped to the page.
	async function showFilterGroup(name: string | null) {
		const leaving = filterGroup;
		filterGroup = name;
		await tick();
		const target = name
			? filterOpts?.querySelector<HTMLElement>('[data-filter-back]')
			: [...(filterOpts?.querySelectorAll<HTMLElement>('[data-filter-group]') ?? [])].find((el) => el.dataset.filterGroup === leaving);
		target?.focus();
	}
	$effect(() => {
		if (sheet !== 'filter') filterGroup = null;
	});
	// Desktop: what is open over the list belongs to the page it was opened on.
	$effect(() => {
		void openChatId;
		void $activeView?.type;
		untrack(() => { if (!platform.isMobile) sheet = null; });
	});

	const deviceOptions = $derived.by((): FilterOption[] => {
		const map = new Map<string, string>();
		for (const s of filterSessions) {
			const id = sessionDeviceId(s);
			if (!map.has(id)) {
				map.set(id, id === '__local__' ? 'This device' : s.device_name || 'Unknown device');
			}
		}
		return [...map.entries()]
			.map(([id, label]) => ({ id, label }))
			.sort((a, b) => a.label.localeCompare(b.label));
	});

	const projectFilterLabel = $derived(
		projectFilter ? projectOptions.find((p) => p.id === projectFilter)?.label ?? 'All projects' : 'All projects'
	);
	const deviceFilterLabel = $derived(
		deviceFilter ? deviceOptions.find((d) => d.id === deviceFilter)?.label ?? 'All devices' : 'All devices'
	);

	// Drop a filter whose target disappeared so the list can never look empty
	// with no visible way back.
	$effect(() => {
		if (projectFilter && !projectOptions.some((p) => p.id === projectFilter)) projectFilter = null;
	});
	// Conversation type no longer filters history. Project scope is explicit.
	$effect(() => {
		if (deviceFilter && !deviceOptions.some((d) => d.id === deviceFilter)) deviceFilter = null;
	});

	const passesFilters = (s: Session) =>
		(!projectFilter || groupKey(s) === projectFilter) && (!deviceFilter || sessionDeviceId(s) === deviceFilter);
	const visibleSessions = $derived(sidebarSessions.filter(passesFilters));

	// --- grouping ----------------------------------------------------------
	// `ts` is the row's last-activity time, resolved ONCE per row (R2). The
	// comparator used to call sessionTimestamp() — a `Date` parse — on every
	// comparison, i.e. O(n log n) date parses per recompute.
	// `place` is the row's place in Needs you and Active (see sidebar/lanes.ts):
	// when the chat was started, unless the user moved it. `ts` stays the card's
	// timer and the order of Settled, which is history paged by last activity.
	interface CardRow { session: Session; status: SessionCardStatus; openPr: boolean; ts: number; place: number }
	const movedTo = $derived(new Map($sidebarChatPlaces));

	// Snoozes whose time has passed count as Active at once: the server's wake
	// lands a moment later and changes nothing on screen. Keyed by a string so
	// the shared ticker only rebuilds the rows when a snooze actually runs out.
	const snoozeDueKey = $derived(
		sidebarSessions
			.filter((s) => {
				const until = snoozeUntilMs(s);
				return until !== null && until <= now;
			})
			.map((s) => s.id)
			.join(',')
	);
	const snoozeDue = $derived(new Set(snoozeDueKey ? snoozeDueKey.split(',') : []));
	const rowActive = (s: Session) => !!s.is_active || snoozeDue.has(s.id);
	const rowSnoozed = (s: Session) => !rowActive(s) && snoozeUntilMs(s) !== null;

	// The shared ticker can be 30s apart, so wake the list at the soonest snooze
	// time itself, to the second.
	$effect(() => {
		const soonest = Math.min(
			...visibleSessions.map((s) => snoozeUntilMs(s) ?? Infinity).filter((at) => at > now)
		);
		if (!Number.isFinite(soonest)) return;
		// setTimeout's ceiling is ~24.8 days; a later wake re-arms on the next tick.
		const timer = setTimeout(() => (now = Date.now()), Math.min(soonest - Date.now() + 50, 2 ** 31 - 1));
		return () => clearTimeout(timer);
	});

	// Every chat's row, the agent's conversation included.
	const everyRow = $derived.by((): CardRow[] =>
		sidebarSessions
			.map((s) => {
				const branch = branchLabel(s);
				const prSet = branch && s.project_id ? openPrBranches.get(s.project_id) : undefined;
				const openPr = !!(branch && prSet?.has(branch));
				return {
					session: s,
					openPr,
					status: rowStatus(s, {
						streaming: isStreaming(s.id),
						optimisticStreaming: activeStreamingId === s.id,
						attention: $backgroundPermissions.get(s.id),
						vaultPending: $vaultPending.get(s.id),
						openPr,
						isActive: rowActive(s),
						open: sessionNeedsInput(
							s.id === openNeedsId,
							openNeedsNow,
							groupToolCalls && rememberedProse.has(s.id)
						)
					}),
					ts: sessionTimestamp(s),
					place: movedTo.get(s.id) ?? sessionStartedAt(s)
				};
			})
			.sort((a, b) => b.ts - a.ts)
	);
	// The owner's agent (#2261) is pinned above the lanes, never in them: its
	// conversation cannot be settled, snoozed, selected or messaged in bulk.
	// AppPage keeps the answer fresh (ownerAgent.watch).
	const agent = $derived(isAdmin ? ownerAgent.current : null);
	const agentChatId = $derived(agent?.conversation_session_id ?? null);
	const agentRow = $derived(
		agent && agentChatId
			? agentRowState(agent, everyRow.find((r) => r.session.id === agentChatId)?.status)
			: null
	);
	const agentLastAt = $derived(agentChatId ? (everyRow.find((r) => r.session.id === agentChatId)?.ts ?? null) : null);
	// A turn moves the conversation's row: re-read the agent's status then,
	// rather than at the next minute's poll. (A post or a decided action
	// announces itself: the `owner_agent` live-sync name.)
	let agentChatTs: number | null = null;
	$effect(() => {
		const ts = agentLastAt;
		if (ts !== null && agentChatTs !== null && ts !== agentChatTs) untrack(() => void ownerAgent.refresh());
		agentChatTs = ts;
	});
	// Every other chat's row, filters or not: "Message all active chats" reaches
	// the chats a project or device filter hides too.
	const allRows = $derived(agentChatId ? everyRow.filter((r) => r.session.id !== agentChatId) : everyRow);
	const rows = $derived(allRows.filter((r) => passesFilters(r.session)));

	// "Needs you" lifts every ACTIVE row parked on a prompt out of Active, so an
	// active row moves when it starts or stops waiting on the user — never on
	// unrelated activity. Settling is the user saying "not
	// now" (#2324): a settled row always lands in Settled, keeping its amber badge
	// if the server still reports a wait.
	// A snoozed row has its own lane, soonest wake first, until its time passes.
	// On the desktop, Active is three lanes: what works, new replies, the rest.
	// Changing lane is the only way a row moves: inside the lane it sits by when
	// it was started, or where the user put it. A row under the pointer or the
	// keyboard waits; the open chat waits only between the quiet lanes, so one
	// that needs the user is counted and moved up at once (sidebar/lanes.ts).
	const WORKING: ReadonlySet<string> = new Set(['working', 'parked']);
	const wideLaneOf = (r: CardRow) => sidebarGroup(r.status, rowActive(r.session), rowSnoozed(r.session));
	const laneOf = (r: CardRow): Lane => {
		const lane = wideLaneOf(r);
		if (platform.isMobile || lane !== 'active') return lane;
		if (WORKING.has(r.status)) return 'working';
		return unread.has(r.session.id) && isFinishedStatus(r.status) ? 'fresh' : 'active';
	};
	/** The lane a project's fold is kept under. */
	const foldLane = (lane: Lane) => (lane === 'working' || lane === 'fresh' ? 'active' : lane);
	// A lane with no project headers still needs its rows to say where they
	// belong, unless the whole list is one project and it goes without saying.
	const spansProjects = $derived(new Set(rows.map((r) => groupKey(r.session))).size > 1);
	/** Whether a project's fold hides its rows in a lane. A fold only bites
	 *  under a header (see byProject): one shows whenever the list spans
	 *  projects, and a lone named project keeps its header while folded. A
	 *  lone "No project" group has none, so its saved fold is ignored, and
	 *  a list that is not grouped has none at all. */
	const projectFolded = (lane: string, key: string) =>
		groupedByProject && (spansProjects || key !== UNGROUPED_PROJECT) && !!collapsedGroups[projectFold(lane, key)];
	let hoveredRowId = $state<string | null>(null);
	let focusedRowId = $state<string | null>(null);
	/** Whether the focus that entered a row came from the keyboard. */
	let rowFocusVisible = false;
	/** Which overlay is up: the filter, the snooze picker, the phone's sheet for
	 *  the one selected chat, or none. */
	let sheet = $state<'filter' | 'snooze' | 'chat' | null>(null);
	/** The row whose own Snooze button opened the picker: held while the
	 *  picker is open, so Escape hands focus back to a button still there. */
	let snoozePickerRow = $state<string | null>(null);
	// Dismissing the picker (Escape, the scrim, Close) hands focus back in the
	// same update that closes it; the hold lasts one tick longer so the button
	// is still in place, and from then on focus in the row holds it. Picking a
	// time releases it at once (applySnooze), since that row moves anyway.
	$effect(() => {
		const id = snoozePickerRow;
		if (!id || sheet === 'snooze') return;
		void tick().then(() => {
			if (snoozePickerRow === id && sheet !== 'snooze') snoozePickerRow = null;
		});
	});
	// The open chat holds its row only while the chat is what the user sees:
	// another page keeps the chat's id but the user has left it.
	const openChatId = $derived(viewOwnsPanel($activeView?.type) || (platform.isMobile && drawerOpen) ? null : activeId);
	const loadingChat = $derived($activeSession.isLoadingSession);
	// `lastShownLanes` (module scope, plain, not $state) is the derived value's
	// own memory, read and written only inside it (and narrowed on unmount).
	// Mounted, the list tracks every row itself.
	keptFor = null;
	// The list is mounted but out of sight while the desktop sidebar is
	// collapsed. (The phone's drawer and a small window's drawer unmount it.)
	const listHidden = $derived(!platform.isMobile && layout.current.sidebarCollapsed);
	const placed = $derived.by(() => {
		const sessionOf = new Map(rows.map((r) => [r.session.id, r.session]));
		// The row whose menu or picker is up, or that is being dragged.
		const inHand = [rowMenu?.id, snoozePickerRow, rowMove.id];
		const heldRowIds = new Set([hoveredRowId, focusedRowId, ...inHand].filter((id): id is string => !!id));
		// Opening a chat clears background attention before its own queues load.
		// That handoff is not an answer.
		if (openChatId && (loadingChat || (platform.isMobile && !shownPrompts.has(openChatId)))) heldRowIds.add(openChatId);
		const out = placeRows(rows, {
			laneOf,
			snoozeUntil: (r) => snoozeUntilMs(r.session),
			held: heldRowIds,
			shown: lastShownLanes,
			open: platform.isMobile || loadingChat || inHand.includes(openChatId ?? undefined) ? null : openChatId,
			// A hidden list, folded lane or folded project shows nothing to hold.
			visible: (id, lane) => {
				if (listHidden || collapsedGroups[lane]) return false;
				const session = sessionOf.get(id);
				return !(session && projectFolded(foldLane(lane), groupKey(session)));
			}
		});
		lastShownLanes = out.shown;
		// Keep the reason through a temporary hold (loading, hover, focus or menu).
		const prompts = new Set<string>();
		for (const { session: { id }, status } of out.needs) {
			if (out.shown.has(id) && (isAttentionStatus(status) || (status !== 'failed' && shownPrompts.has(id)))) {
				prompts.add(id);
			}
		}
		shownPrompts = prompts;
		return out;
	});
	const needsYouRows = $derived(placed.needs);
	const workingRows = $derived(platform.isMobile ? placed.active.filter((r) => WORKING.has(r.status)) : placed.working);
	const freshRows = $derived(placed.fresh);
	const restRows = $derived(platform.isMobile ? placed.active.filter((r) => !WORKING.has(r.status)) : placed.active);
	const activeRows = $derived(platform.isMobile ? placed.active : [...workingRows, ...freshRows, ...restRows]);
	const snoozedRows = $derived(placed.snoozed);
	const settledRows = $derived(placed.settled);

	// --- workload --------------------------------------------------------------
	// What the chats are doing, counted by the same status each row shows, so
	// the two cannot disagree: on a folded project's header, and on the control
	// that stands in for a hidden panel. The pinned agent has its own row.
	let docVisible = $state(typeof document === 'undefined' || document.visibilityState === 'visible');
	const unread = $derived($unreadResults);
	// A result is seen while its chat is the one on screen in a visible window.
	// The marks are read here so a mark another tab set for the chat this one
	// is showing is cleared at once. Before the list is drawn, so a chat that
	// finishes moves once, straight to the new replies.
	$effect.pre(() => {
		void unread;
		const seen = docVisible ? openChatId : null;
		const observed = everyRow.map((r) => ({ id: r.session.id, status: r.status, active: rowActive(r.session) }));
		untrack(() => observeResults(observed, seen, Date.now()));
	});
	// The hidden panel's control keeps the same signal with the list out of sight: every chat counts there, whatever the filters hide, and so
	// does the agent when it waits on the owner.
	const workload = $derived.by(() => {
		const counts = workloadCounts(allRows.filter((r) => rowActive(r.session)), unread);
		if (agentRow?.kind === 'needs') counts.needs += 1;
		return counts;
	});
	$effect(() => {
		badge = {
			needs: workload.needs,
			live: workload.working + workload.background > 0,
			fresh: workload.fresh > 0,
			summary: workloadSummary(workload) ?? ''
		};
	});

	// --- one panel, one thing at a time -----------------------------------------
	let listHost = $state<HTMLElement | null>(null);
	let searchHost = $state<HTMLElement | null>(null);
	$effect.pre(() => { sidePanel.list = holdsLists ? listHost : null; });
	$effect.pre(() => { sidePanel.search = searchHost; });
	onDestroy(() => { sidePanel.list = null; sidePanel.search = null; });
	let lastView = untrack(() => view);
	$effect(() => {
		const now = view, was = lastView;
		lastView = now;
		if (now === was) return;
		untrack(() => { sheet = null; cancelSelection(); });
		// Out from the chats comes in from the right; the way back from the left.
		const x = now === 'chats' || (now === 'page' && was === 'search') ? -20 : 20;
		play(now === 'chats' ? listRef : now === 'page' ? listHost : searchHost, [{ opacity: 0, transform: `translateX(${x}px)` }, { opacity: 1, transform: 'none' }], { spring: springs.quick });
	});

	/** The row an event happened in, if any. */
	const rowIdOf = (target: EventTarget | null) =>
		(target instanceof Element ? target.closest<HTMLElement>('[data-session-card]')?.dataset.sessionCard : undefined) ?? null;
	function trackHover(event: PointerEvent) {
		// Touch and pen have no hover; their tap is a press, not a stay.
		if (event.pointerType !== 'mouse') return;
		hoveredRowId = rowIdOf(event.target);
	}
	function trackFocus(event: FocusEvent) {
		focusedRowId = rowIdOf(event.target);
		rowFocusVisible = event.target instanceof Element && event.target.matches(':focus-visible');
		if (focusedRowId) rovingRowId = focusedRowId;
	}
	function dropFocus(event: FocusEvent) {
		// Focus moving to another row (or another control of the same row)
		// arrives as its own focusin; only leaving the list clears it.
		const next = event.relatedTarget;
		if (next instanceof Node && listRef?.contains(next)) return;
		const left = event.target;
		if (next === null && left instanceof Node) {
			// Going nowhere may be the focused control being removed (Settle
			// moved its row): wait for the list to settle and decide then.
			setTimeout(() => {
				if (left.isConnected || !refocusRow(focusedRowId)) {
					if (!listRef?.contains(document.activeElement)) focusedRowId = null;
				}
			});
			return;
		}
		focusedRowId = null;
	}
	/** The row's own button. */
	const rowFrame = (id: string) =>
		[...(listRef?.querySelectorAll<HTMLElement>('[data-session-card]') ?? [])]
			.find((el) => el.dataset.sessionCard === id)
			?.querySelector<HTMLElement>(':scope > .scard') ?? null;
	/**
	 * Put focus back in the list when the control holding it went away (a row
	 * action moved its row): on that row if it is still listed, else on the
	 * list's tab stop, else (no row left in sight) the first lane header. Does
	 * nothing once the user has put focus somewhere.
	 */
	function refocusRow(preferId: string | null): boolean {
		const current = document.activeElement;
		if (current && current !== document.body && current.isConnected) return false;
		const id = preferId && listedRowIds.has(preferId) ? preferId : tabStopId;
		const target = (id ? rowFrame(id) : null) ?? listRef?.querySelector<HTMLElement>('button.sect') ?? null;
		target?.focus();
		return !!target;
	}
	// Browsers that drop focus silently when the focused control is removed
	// send no focusout: catch it when the rows change.
	$effect(() => {
		void listedRowIds;
		const id = focusedRowId;
		if (id) untrack(() => refocusRow(id));
	});

	// "Message all active chats": every chat in Needs you and Active, parked
	// ones included, on every worker, whatever the filters show. Needs you first,
	// in the lanes' own order.
	onMount(hostBroadcastDialog);
	const broadcastCandidates = $derived.by((): BroadcastCandidate[] => {
		const lane = (key: 'needs' | 'active') => allRows.filter((r) => wideLaneOf(r) === key).sort(byPlace);
		const state = (r: CardRow, needs: boolean): BroadcastCandidate['state'] =>
			r.status === 'offline' ? 'offline'
				: needs ? 'needs'
				: r.status === 'working' || r.status === 'queued' ? 'working'
				: r.status === 'parked' ? 'parked'
				: 'idle';
		const toCandidate = (needs: boolean) => (r: CardRow): BroadcastCandidate => ({
			id: r.session.id,
			title: r.session.title?.trim() || 'Untitled',
			state: state(r, needs),
			worker: r.session.is_remote ? r.session.device_name || 'Another worker' : null
		});
		return [...lane('needs').map(toCandidate(true)), ...lane('active').map(toCandidate(false))];
	});
	let settledLimit = $state(SETTLED_LIMIT);
	const visibleSettledRows = $derived(settledRows.slice(0, settledLimit));
	const hiddenSettled = $derived(Math.max(0, settledRows.length - visibleSettledRows.length));
	// Only offer "Show fewer" when collapsing would actually hide something.
	const fullyExpanded = $derived(
		hiddenSettled === 0 && settledLimit > SETTLED_LIMIT && settledRows.length > SETTLED_LIMIT
	);
	// One older-sessions load at a time, covering every page a click fetches,
	// so the shelf reads "Loading" for the whole run instead of flickering.
	let loadingOlder = $state(false);
	let shelfSettledAt = 0;

	// Archived chats are browsed in Settings, not in the session sidebar.

	// Each lane names its own nothing-here state; "No sessions yet" under a
	// voice-only list reads as though the whole app were empty.
	const emptyLabel = 'No chats yet';
	// An empty Settled lane says nothing the Active lane does not. It stays only
	// while older chats are one click away, because its shelf is how you get them.
	const settledLaneShown = $derived(settledRows.length > 0 || ($settledTotal ?? 0) > 0 || loadingOlder || $sessionsHasMore);
	// Keep the ticker in step with what's actually on screen. The prompt-parked
	// states keep their live timer too — a session blocked on you is still live.
	$effect(() => {
		retick([...needsYouRows, ...activeRows].some((row) => LIVE_TICK_STATUSES.has(row.status)));
	});

	const phone = $derived(platform.isMobile);
	let listRef = $state<HTMLElement | null>(null);

	/** Leave what is open over the list, then start a chat. */
	function startNew() {
		sheet = null;
		cancelSelection();
		onNewSession();
	}

	// "Ask anything" starts in the project the list is filtered to,
	// matched to the picker's own entry so both start the same chat. A project no
	// online worker can start in has none.
	const pickerItems = $derived(projectFilter ? buildWorkspacePickerItems($projects, $clusterProjects) : []);
	const askIn = $derived.by(() => {
		if (!projectFilter) return null;
		if (projectFilter === UNGROUPED_PROJECT) return { label: 'Ask anything', place: null };
		const localId = projectOptions.find((o) => o.id === projectFilter)?.ids[0] ?? null;
		const sharedId = rows.find((r) => r.session.project_v2_id)?.session.project_v2_id ?? null;
		const id = selectedPickerId(localId, sharedId, pickerItems);
		const place = pickerItems.find((i) => i.id === id);
		return place ? { label: `Ask in ${projectFilterLabel}`, place } : null;
	});
	const askLabel = $derived(askIn?.label ?? 'Ask anything');
	function ask() {
		if (askIn) startChatIn(startNew, askIn.place);
		else startNew();
	}

	// Dealt with a chat (approved, answered, retried): the bar offers the next one
	// that needs the owner, for as long as he stays on the chat he dealt with.
	let handled = $state<string | null>(null);
	let askedHere: string | null = null;
	$effect(() => {
		const id = openChatId;
		const row = id && !loadingChat ? allRows.find((r) => r.session.id === id) : undefined;
		const needs = !!row && laneOf(row) === 'needs';
		untrack(() => {
			if (handled !== null && handled !== id) handled = null;
			if (askedHere !== null && askedHere !== id) askedHere = null;
			if (!row) return;
			if (needs) { askedHere = id; handled = null; }
			else if (askedHere === id) { askedHere = null; handled = id; }
		});
	});
	const next = $derived.by(() => {
		if (!handled) return null;
		const row = [...needsYouRows, ...activeRows].find((r) => r.session.id !== handled && laneOf(r) === 'needs');
		if (!row) return null;
		const { id, title } = row.session;
		return {
			title: title?.trim() || 'Untitled',
			open: () => {
				seeResult(id);
				onOpenSession(id);
				// The line goes with the offer: its focus stays with the chat it opened.
				void tick().then(() => { if (!document.activeElement || document.activeElement === document.body) rowFrame(id)?.focus(); });
			},
			dismiss: () => { handled = null; }
		};
	});

	/** The open chat's row says what it asks or does; no other chat's is known here. */
	const openLine = $derived.by(() => {
		if (phone || !openChatId) return null;
		const row = allRows.find((r) => r.session.id === openChatId);
		return row ? openChatLine($activeSession, row.status) : null;
	});

	function toggleSheet(which: 'filter') {
		sheet = sheet === which ? null : which;
	}

	// --- DesktopUpdateButton bridge (#1623) -----------------------------------
	// The update button owns the update state; the menu only offers the manual
	// check while the button says one makes sense.
	let updater = $state<{ checkForUpdates: () => Promise<void> } | null>(null);
	export function checkForUpdates() {
		void updater?.checkForUpdates();
	}

	// --- filters (sheet) -----------------------------------------------------
	const filtersSet = $derived(!!projectFilter || !!deviceFilter);

	/** The filter, in words: what the list shows. */
	const filterWords = $derived([projectFilter ? projectFilterLabel : null, deviceFilter ? deviceFilterLabel : null].filter(Boolean).join(', ') || 'All projects');

	// --- settled day labels --------------------------------------------------
	const DAY = 86_400_000;
	function dayLabel(ts: number, nowMs: number): string {
		const start = new Date(nowMs);
		start.setHours(0, 0, 0, 0);
		const today = start.getTime();
		if (ts >= today) return 'Today';
		if (ts >= today - DAY) return 'Yesterday';
		if (ts >= today - 6 * DAY) return 'Earlier this week';
		// Older history is named by its month, so a long Settled lane has
		// landmarks instead of one pile. Another year's month says which year.
		const then = new Date(ts);
		const month = MONTHS[then.getMonth()];
		return then.getFullYear() === start.getFullYear() ? month : `${month} ${then.getFullYear()}`;
	}
	const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
	// Grouped by project, rows sit under their project when the list spans more
	// than one, so no row has to repeat it. Rows keep the lane's order inside it.
	// Projects go in alphabetical order by name, with chats that have no project
	// last. Nothing a chat does moves its project: not a reply, a new chat, a
	// chat settling or a page of history arriving. Only the name places it.
	type ProjectGroup = { key: string; label: string | null; rows: CardRow[] };
	type FoldLane = 'needs' | 'active' | 'settled';
	const byName = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });
	function byProject(lane: FoldLane, laneRows: CardRow[]): ProjectGroup[] {
		const groups = new Map<string, CardRow[]>();
		for (const row of laneRows) {
			const key = groupKey(row.session);
			const group = groups.get(key);
			if (group) group.push(row);
			else groups.set(key, [row]);
		}
		// Headers show whenever the list spans projects, even over a lane holding
		// just one: a header appearing as a second project joins would push every
		// row down. A folded project keeps its header even as the only project
		// left, or its rows would open again with nothing to fold them.
		// Keyed by its project even with no header, so a second project arriving
		// moves this group instead of rebuilding every row in it.
		const only = [...groups.keys()][0];
		const keepsFold = only !== undefined && only !== UNGROUPED_PROJECT && !!collapsedGroups[projectFold(lane, only)];
		if (!spansProjects && groups.size < 2 && !keepsFold) return [{ key: only ?? 'all', label: null, rows: laneRows }];
		return [...groups]
			.map(([key, rows]) => ({
				key,
				name: projectNames.get(key) ?? (key === UNGROUPED_PROJECT ? 'No project' : projectLabel(rows[0].session)),
				rows
			}))
			// Two projects with the same name fall to their key, never to which row
			// the lane happens to list first: that changes when a row leaves.
			.sort((a, b) =>
				Number(a.key === UNGROUPED_PROJECT) - Number(b.key === UNGROUPED_PROJECT) ||
				byName.compare(a.name, b.name) ||
				(a.key < b.key ? -1 : a.key > b.key ? 1 : 0)
			)
			// The phone's rows name their own project instead of standing under a
			// header, and still keep each project's chats together.
			.map(({ key, name, rows }) => ({ key, label: phone ? null : name, rows }));
	}
	// A project header folds its rows away. Each lane keeps its own choice, so
	// folding a project in Active never hides one of its chats waiting in Needs you.
	// A project joining a lane, or a new chat growing one, moves the groups below
	// it. That is rows changing place with nothing the user touched, so they
	// glide there. Position only: a group growing by a row must not stretch.
	/** How far through its easing a group sinking out of sight reaches the list's bottom edge. */
	const SINK_REACHES_EDGE_AT = 0.9;

	function slideGroup(node: HTMLElement, { from, to }: { from: DOMRect; to: DOMRect }): AnimationConfig {
		const reduced = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
		// Rows under no header glide by themselves (list-glide).
		if (from.top === to.top || reduced || !groupedByProject) return { duration: 0 };
		// In a long list a group can have thousands of pixels to travel, and the
		// glide would empty the panel on the way. A group rising from below the
		// list's bottom edge starts at that edge, out of sight either way.
		const edge = node.closest('.list')?.getBoundingClientRect().bottom ?? Infinity;
		const start = from.top > edge && to.top < edge ? edge : from.top;
		const travel = to.top - start;
		// A group sinking past that edge has to finish at its real place, because
		// the list can scroll during the glide and bring that place into view. So
		// it stays with the panel for most of the glide and covers the distance
		// out of sight at the end, on one curve that finishes at exactly zero.
		const sinksAway = to.top > edge && start < edge;
		const curve = sinksAway ? Math.max(1, Math.log((edge - start) / travel) / Math.log(SINK_REACHES_EDGE_AT)) : 1;
		// The rising group passes over the rest on the panel's own colour, so two
		// lists of rows never read through each other on the way.
		const over = travel < 0 ? ' z-index: 1; background: var(--sidebar);' : '';
		return {
			duration: 240,
			easing: cubicOut,
			css: (t) => `transform: translateY(${(t ** curve - 1) * travel}px);${over}`
		};
	}
	// The list reads top to bottom: who waits, what failed, what works, what is
	// new to read, the rest.
	const run = (key: string, groupRows: CardRow[]): ProjectGroup[] => (groupRows.length ? [{ key: `\u0000${key}`, label: null, rows: groupRows }] : []);
	const isRun = (group: ProjectGroup) => group.key.startsWith('\u0000');
	/** A run of the phone's list holds several projects' chats: nothing in it can be moved. */
	const mixed = (group: ProjectGroup) => phone && isRun(group);
	/** One group of the desktop's list, under project names when the owner wants them. */
	const deskGroup = (lane: FoldLane, key: string, laneRows: CardRow[]) => (groupedByProject ? byProject(lane, laneRows) : run(key, laneRows));
	const needsYouGroups = $derived(phone
		? [...run('asks', needsYouRows.filter((r) => r.status !== 'failed')), ...run('failed', needsYouRows.filter((r) => r.status === 'failed'))]
		: deskGroup('needs', 'needs', needsYouRows));
	const workingGroups = $derived(phone ? [] : deskGroup('active', 'working', workingRows));
	const freshGroups = $derived(phone ? [] : deskGroup('active', 'fresh', freshRows));
	const restGroups = $derived(phone ? [] : deskGroup('active', 'rest', restRows));
	const activeGroups = $derived(phone
		? [...run('working', workingRows), ...byProject('active', restRows)]
		: [...workingGroups, ...freshGroups, ...restGroups]);
	// Counted by what each chat says about itself: a row held in place under the
	// pointer still counts where it belongs.
	const countIn = (lane: Lane) => rows.reduce((n, r) => n + (laneOf(r) === lane ? 1 : 0), 0);
	const needsCount = $derived((phone ? needsYouRows.length : countIn('needs')) + (agentRow?.kind === 'needs' ? 1 : 0));
	const workingCount = $derived((phone ? workingRows.length : countIn('working')) + (agentRow?.kind === 'working' ? 1 : 0));
	const freshCount = $derived(phone ? 0 : countIn('fresh'));
	/** The headline: the one or two things that matter. */
	const headline = $derived.by((): string[] => {
		const lines = [
			needsCount ? `${needsCount} ${needsCount === 1 ? 'needs' : 'need'} you`
				: freshCount ? `${freshCount} new ${freshCount === 1 ? 'reply' : 'replies'}` : '',
			workingCount ? `${workingCount} working` : ''
		].filter(Boolean);
		if (lines.length) return lines;
		if (rows.length === 0 && $sessionListStatus !== 'ready') return ['Chats'];
		return [$sessionListStatus === 'ready' && !allRows.length && !settledLaneShown && !agentRow ? emptyLabel : 'All quiet'];
	});

	const settledDays = $derived.by(() => {
		const out: { label: string; rows: CardRow[] }[] = [];
		for (const row of visibleSettledRows) {
			const label = dayLabel(row.ts, now);
			const last = out[out.length - 1];
			if (last?.label === label) last.rows.push(row);
			else out.push({ label, rows: [row] });
		}
		return out.map((day) => ({ label: day.label, groups: phone ? byProject('settled', day.rows) : deskGroup('settled', 'settled', day.rows) }));
	});
	// Chats a folded project header hides, whichever lane folded them.
	const foldedIds = $derived.by(() => {
		const hidden = new Set<string>();
		const lanes: [FoldLane, ProjectGroup[]][] = [
			['needs', needsYouGroups],
			['active', activeGroups],
			...settledDays.map((day): ['settled', ProjectGroup[]] => ['settled', day.groups])
		];
		for (const [lane, groups] of lanes) {
			for (const group of groups) {
				if (projectFolded(lane, group.key)) {
					for (const row of group.rows) hidden.add(row.session.id);
				}
			}
		}
		return hidden;
	});

	// --- keyboard --------------------------------------------------------------
	// The rows are one Tab stop (see sidebar/row-keys.ts): the row last focused
	// while it is still listed, else the open chat's, else the first row.
	let rovingRowId = $state<string | null>(null);
	const listedRowIds = $derived.by(() => {
		const ids = new Set<string>();
		const add = (groups: ProjectGroup[]) => {
			for (const group of groups) for (const row of group.rows) if (!foldedIds.has(row.session.id)) ids.add(row.session.id);
		};
		if (!collapsedGroups.needs) add(needsYouGroups);
		if (!collapsedGroups.active) add(activeGroups);
		if (!collapsedGroups.snoozed) for (const row of snoozedRows) ids.add(row.session.id);
		if (settledLaneShown && !collapsedGroups.settled) for (const day of settledDays) add(day.groups);
		return ids;
	});
	const firstListedRowId = $derived.by(() => {
		for (const id of listedRowIds) return id;
		return null;
	});
	const tabStopId = $derived(
		rovingRowId && listedRowIds.has(rovingRowId) ? rovingRowId
			: activeId && listedRowIds.has(activeId) ? activeId
			: firstListedRowId
	);

	// --- moving a row ----------------------------------------------------------
	const rowMove = new RowMove();
	/** Read out after a move; the rows themselves only change place. */
	let moveSaid = $state('');

	/** Put a chat where `ids`, its group's new order, has it. */
	function saveMove(id: string, ids: string[]) {
		const row = allRows.find((r) => r.session.id === id);
		if (!row) return;
		const key = groupKey(row.session);
		const listed = new Set(ids);
		// Its project's other chats too (every chat, where the list is not by
		// project), whether a filter, a lane or a snooze keeps them out of this
		// group: each has a place to come back to.
		const peers = allRows.filter((r) =>
			(groupKey(r.session) === key || !(phone || groupedByProject)) && (listed.has(r.session.id) || rowActive(r.session) || rowSnoozed(r.session))
		);
		const at = ids.indexOf(id);
		const places = movedPlaces(peers, id, { after: ids[at - 1], before: ids[at + 1] });
		if (!places) return;
		// glideRows is already moving them.
		glideSkips = true;
		sidebarChatPlaces.save(places);
		moveSaid = `${row.session.title?.trim() || 'Untitled'} moved to ${at + 1} of ${ids.length}`;
	}

	const groupIds = (group: ProjectGroup) => group.rows.map((r) => r.session.id);
	/** The group a listed row can be moved in: not history, and not alone. */
	function moveGroup(id: string): string[] | null {
		if (selecting) return null;
		for (const group of [...needsYouGroups, ...activeGroups]) {
			if (!mixed(group) && group.rows.length > 1 && group.rows.some((r) => r.session.id === id)) return groupIds(group);
		}
		return null;
	}

	function startMove(id: string, event: PointerEvent, startY: number) {
		const ids = moveGroup(id);
		if (!ids || !listRef) return;
		rowMenu = null;
		rowMove.start({ id, ids, list: listRef, pointerId: event.pointerId, startY, clientY: event.clientY, onDrop: saveMove });
	}

	// A chat that joins or leaves the group mid-move (it settled, or a new one
	// started) makes the places being aimed at wrong: let go of the row.
	$effect(() => {
		const id = rowMove.id;
		if (!id) return;
		const now = moveGroup(id);
		const then = rowMove.ids;
		if (!now || now.length !== then.length || now.some((other, i) => other !== then[i])) untrack(() => rowMove.cancel());
	});

	// --- rows that change place ------------------------------------------------
	// A chat that settles, starts, asks or is answered changes the list. What it
	// moves glides to its new place; a list that just loaded, is out of sight or
	// is being scrolled only changes.
	const SCROLL_REST_MS = 150;
	let glideSkips = false;
	/** Where the rows were drawn before the change under way, which can take two passes. */
	let glideStart: ReturnType<typeof placesIn> = null;
	let scrolledAt = 0;
	let shownOrder = '';
	const onScreen = $derived(docVisible && (phone ? drawerOpen : !listHidden));
	const order = $derived(`${needsYouRows.length}|${activeRows.length}|${snoozedRows.length}|${[...listedRowIds].join(' ')}`);
	$effect.pre(() => {
		const next = order;
		untrack(() => {
			const loaded = shownOrder !== '' && !shownOrder.startsWith('0|0|0|');
			const changed = shownOrder !== next;
			shownOrder = next;
			const skip = glideSkips;
			glideSkips = false;
			if (!changed || !loaded || skip || !onScreen || !listRef || Date.now() - scrolledAt < SCROLL_REST_MS) return;
			const list = listRef;
			if (glideStart) return;
			glideStart = placesIn(list);
			if (glideStart) void tick().then(() => {
				const before = glideStart;
				glideStart = null;
				if (before && list.isConnected) glideFrom(list, before);
			});
		});
	});

	// Desktop: the highlight slides from the chat left to the chat picked.
	const highlight = new SelectionGlide();
	onDestroy(() => highlight.stop());
	let highlighted: string | null = null;
	$effect.pre(() => {
		const id = openChatId;
		untrack(() => {
			const left = highlighted;
			highlighted = id;
			if (phone || !left || !id || left === id || !onScreen || !listRef) return;
			const list = listRef;
			const from = rowFrame(left)?.getBoundingClientRect() ?? null;
			void tick().then(() => { if (list.isConnected && openChatId === id) highlight.slide(list, from, rowFrame(id)); });
		});
	});

	// Desktop: opening a chat brings its row into sight, once.
	let revealed: string | null = null;
	$effect(() => {
		const id = openChatId;
		const listed = !!id && onScreen && listedRowIds.has(id);
		untrack(() => {
			if (phone || !id) revealed = null;
			else if (listed && revealed !== id) {
				revealed = id;
				void tick().then(() => { if (openChatId === id) revealRow(id); });
			}
		});
	});
	/** Scroll a row into the part of the list nothing covers. */
	function revealRow(id: string) {
		const list = listRef;
		const row = rowFrame(id)?.parentElement;
		if (!list || !row || !list.clientHeight) return;
		// The Snoozed and Settled lines held over the rows above them, and their fade. With the
		// list's own bottom padding this is where `toggleFoot` counts a row as in view.
		const held = [snoozedFoot, settledFoot].reduce((sum, foot) =>
			foot?.offsetHeight && row.compareDocumentPosition(foot) & Node.DOCUMENT_POSITION_FOLLOWING ? sum + foot.offsetHeight : sum, 0);
		// Where it rests, not where a glide draws it.
		const above = row.offsetTop - 8 - list.scrollTop;
		const below = row.offsetTop + row.offsetHeight + (next ? 132 : 92) + (held && held + FOOT_FADE_PX) - list.clientHeight - list.scrollTop;
		const by = above < 0 ? above : Math.max(0, Math.min(below, above));
		if (by) list.scrollBy?.({ top: by, behavior: reducedMotion() ? 'instant' : 'smooth' });
	}

	/** Alt+Up and Alt+Down move the focused row one place. */
	function moveByKey(event: KeyboardEvent) {
		if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
		if (event.ctrlKey || event.metaKey || event.shiftKey || rowMove.id) return;
		if (!listRef || !(event.target instanceof HTMLElement) || !event.target.matches('.scard')) return;
		const id = rowIdOf(event.target);
		const ids = id ? moveGroup(id) : null;
		if (!id || !ids) return;
		event.preventDefault();
		const from = ids.indexOf(id);
		const to = from + (event.key === 'ArrowUp' ? -1 : 1);
		if (to < 0 || to >= ids.length) return;
		void glideRows(listRef, ids, id, () => saveMove(id, reordered(ids, from, to)), { reveal: true });
	}

	function handleListKeydown(event: KeyboardEvent) {
		if (event.altKey) return moveByKey(event);
		if (event.ctrlKey || event.metaKey || event.shiftKey) return;
		if (!listRef || !(event.target instanceof HTMLElement)) return;
		const next = rowKeyTarget(listRef, event.target, event.key);
		if (!next) return;
		event.preventDefault();
		next.focus();
		next.scrollIntoView?.({ block: 'nearest' });
	}

	// --- multi-select --------------------------------------------------------
	// A long press on a row starts selecting; tapping rows adds or removes
	// them; clearing the last one ends it.
	let selected = $state<Set<string>>(new Set());
	const selecting = $derived(selected.size > 0);
	const selectedRows = $derived(rows.filter((r) => selected.has(r.session.id)));
	const anySelectedSettled = $derived(selectedRows.some((r) => !rowActive(r.session)));
	// Settle and Snooze both take Active rows and snoozed ones (a new time, or
	// no snooze at all); a settled row only goes back to Active.
	const anySelectedSettleable = $derived(selectedRows.some((r) => rowActive(r.session) || rowSnoozed(r.session)));

	// Rows that left the list (archived elsewhere, filtered out, folded away
	// under their project) leave the selection too, so the count never names
	// rows the user cannot see and a bulk action never reaches one.
	$effect(() => {
		const present = new Set(rows.filter((r) => !foldedIds.has(r.session.id)).map((r) => r.session.id));
		const current = untrack(() => selected);
		if ([...current].some((id) => !present.has(id))) {
			selected = new Set([...current].filter((id) => present.has(id)));
		}
	});

	function toggleSelected(id: string) {
		const next = new Set(selected);
		if (next.has(id)) next.delete(id);
		else next.add(id);
		selected = next;
	}

	function startSelecting(id: string) {
		navigator.vibrate?.(10);
		selected = new Set([...selected, id]);
	}

	/** A long press. The phone opens Chat actions for the row it selects. */
	function holdRow(id: string) {
		startSelecting(id);
		if (!phone || selected.size !== 1) return;
		// The lift that ends the press leaves a click, which would land on the sheet.
		const swallow = (event: MouseEvent) => {
			if (event.detail === 0) return; // No finger made it.
			event.preventDefault();
			event.stopPropagation();
		};
		window.addEventListener('click', swallow, { capture: true, once: true });
		window.addEventListener('pointerdown', () => window.removeEventListener('click', swallow, true), { capture: true, once: true });
		// After the selection's own Back step, so Back closes the sheet first.
		void tick().then(() => { if (loneRow) sheet = 'chat'; });
	}

	function cancelSelection() {
		selected = new Set();
	}

	/** The one chat selected, for the phone bar's overflow. */
	const loneRow = $derived(selected.size === 1 ? (selectedRows[0] ?? null) : null);
	const loneSession = $derived(loneRow?.session ?? null);

	// Android Back ends a selection before it leaves home.
	const selectionEntry = overlayEntry('drawerSelection', cancelSelection);
	$effect(() => {
		if (!phone || !selecting) return;
		// Untracked: a sheet's own step over this one must not restart it.
		untrack(() => selectionEntry.opened());
		return () => untrack(() => selectionEntry.dismissed());
	});
	onDestroy(() => selectionEntry.release());

	// Home left with a selection up (a notification opened a chat): the selection
	// goes too, and any sheet over the list.
	$effect(() => {
		if (!phone || drawerOpen) return;
		untrack(() => {
			sheet = null;
			cancelSelection();
		});
	});

	// A chat opened from outside the list (a system notification) takes the
	// sheets over the list with it.
	$effect(() => {
		if (!phone) return;
		const leave = () => { sheet = null; };
		window.addEventListener('open-session', leave);
		return () => window.removeEventListener('open-session', leave);
	});

	function reportBulkFailure(failed: number, total: number) {
		notify(
			failed === total ? 'Failed to update the chats' : `Failed to update ${failed} of ${total} chats`,
			{ severity: 'error' }
		);
	}

	async function runBulk(kind: 'settle' | 'activate') {
		const targets = selectedRows.filter((r) =>
			kind === 'settle' ? rowActive(r.session) || rowSnoozed(r.session) : !rowActive(r.session)
		);
		cancelSelection();
		if (targets.length === 0) return;
		const ids = targets.map((r) => r.session.id);
		const apply = (id: string) => appData.setSessionActive(id, kind === 'activate');
		const results = await Promise.allSettled(ids.map(apply));
		const done = ids.filter((_, i) => results[i].status === 'fulfilled');
		const failed = ids.length - done.length;
		if (failed) reportBulkFailure(failed, ids.length);
		if (done.length === 0) return;
		if (kind === 'settle') {
			if (activeId && done.includes(activeId) && !phone) onSettledOpenSession();
		}
	}

	/** A row's settle finished. Move on only if that chat is still the open one:
	 *  the user may have picked another chat while the settle was in flight. */
	function leaveSettledRow(id: string) {
		if (id === activeId) void leaveOpenChat();
	}

	/**
	 * The open chat left Active from this list, so the shell opens a new chat.
	 * A sidebar laid over the chat closes with it, taking the keyboard focus it held to the page body. Carry
	 * that focus to the new chat's message box instead, as the skip link does.
	 * Only keyboard focus moves: a tap or click leaves the page as it was.
	 */
	async function leaveOpenChat() {
		const held = document.activeElement;
		const overlaid = !!listRef?.closest('.sidebar-slot.floating');
		// Focus is still in the list, or its control just went away with the
		// row and the list has not put it back yet.
		const keyboard = held instanceof HTMLElement && listRef?.contains(held)
			? held.matches(':focus-visible')
			: (!held || held === document.body) && focusedRowId !== null && rowFocusVisible;
		onSettledOpenSession();
		if (!overlaid || !keyboard) return;
		const lost = () => {
			const now = document.activeElement;
			return !now || now === document.body || (!!listRef?.contains(now) && now.getClientRects().length === 0);
		};
		// The new chat's box can mount a frame or two after the overlay closes.
		for (let frame = 0; frame < 30; frame++) {
			await new Promise((resolve) => requestAnimationFrame(resolve));
			const current = document.activeElement;
			if (current !== held && !lost()) return; // the user, or the shell, put focus somewhere
			const box = document.querySelector<HTMLElement>('[data-message-editor] [contenteditable="true"]');
			if (lost() && box && box.getClientRects().length > 0) {
				box.focus();
				return;
			}
		}
	}

	// --- snooze --------------------------------------------------------------
	// One picker for a row's Snooze button and the selection bar's.
	let snoozeTargets = $state<string[]>([]);
	let snoozeOpenedAt = $state(Date.now());
	/** What the phone's sheet says it snoozes, kept while the sheet slides away. */
	let snoozeSheet = $state({ count: 1, name: '' });
	let snoozeAnchor = $state<SheetAnchor | null>(null);
	/** The row whose own Snooze button opened the picker while focused. The
	 *  picker hands focus back to that button, which a snooze removes. */
	let snoozeFromRow: string | null = null;
	let colRef = $state<HTMLDivElement | null>(null);

	/** A row's edges in the column, so its picker opens beside it, not at the top. */
	function rowAnchor(id: string): SheetAnchor | null {
		const row = [...(listRef?.querySelectorAll<HTMLElement>('[data-session-card]') ?? [])].find((el) => el.dataset.sessionCard === id);
		if (!row || !colRef) return null;
		endGlide(row);
		const col = colRef.getBoundingClientRect();
		const r = row.getBoundingClientRect();
		return { top: r.top - col.top, bottom: r.bottom - col.top, height: col.height };
	}

	function openSnooze(ids: string[], fromRow = false) {
		if (ids.length === 0) return;
		snoozeTargets = ids;
		snoozeOpenedAt = Date.now();
		snoozeSheet = { count: ids.length, name: ids.length === 1 ? rows.find((r) => r.session.id === ids[0])?.session.title?.trim() || 'Untitled' : '' };
		snoozeAnchor = fromRow && ids.length === 1 ? rowAnchor(ids[0]) : null;
		snoozeFromRow = fromRow && ids.length === 1 && !!listRef?.contains(document.activeElement) ? ids[0] : null;
		snoozePickerRow = fromRow && ids.length === 1 ? ids[0] : null;
		sheet = 'snooze';
	}

	function snoozeSelected() {
		openSnooze(selectedRows.filter((r) => rowActive(r.session) || rowSnoozed(r.session)).map((r) => r.session.id));
	}

	async function applySnooze(at: Date) {
		const ids = snoozeTargets;
		const fromRow = snoozeFromRow;
		snoozeFromRow = null;
		snoozePickerRow = null;
		sheet = null;
		snoozeTargets = [];
		cancelSelection();
		const until = at.toISOString();
		const pending = Promise.allSettled(ids.map((id) => appData.setSessionActive(id, false, until)));
		// The row moves as soon as the picker closes; its Snooze button goes
		// with it, so the picker's hand-back finds nothing to focus.
		if (fromRow) void tick().then(() => refocusRow(fromRow));
		const results = await pending;
		if (fromRow) {
			await tick();
			refocusRow(fromRow);
		}
		const done = ids.filter((_, i) => results[i].status === 'fulfilled');
		const failed = ids.length - done.length;
		if (failed) {
			const reason = results.find((r): r is PromiseRejectedResult => r.status === 'rejected')?.reason as { detail?: unknown } | undefined;
			const detail = typeof reason?.detail === 'string' ? reason.detail.trim() : '';
			if (ids.length === 1 && detail) notify(`Failed to snooze: ${detail}`, { severity: 'error' });
			else reportBulkFailure(failed, ids.length);
		}
		// Like Settle, the open chat leaves Active; on desktop the shell moves on.
		if (activeId && done.includes(activeId) && !phone) void leaveOpenChat();
	}

	// --- keyboard ------------------------------------------------------------
	function handleWindowKeydown(e: KeyboardEvent) {
		// A phone sheet, and a dialog asked from it, answer their own Escape.
		if (e.key !== 'Escape' || (phone && (sheet || e.defaultPrevented))) return;
		// Innermost first: one Escape closes one layer.
		if (rowMove.id) rowMove.cancel();
		else if (sheet) sheet = null;
		else if (selecting) cancelSelection();
		else return;
		e.preventDefault();
		e.stopPropagation();
	}

	// The first list read failed: one retry at a time, without unmounting the button.
	let retryingList = $state(false);
	async function retryList() {
		if (retryingList) return;
		retryingList = true;
		try { await appData.loadSessions(); } finally { retryingList = false; }
	}

	/**
	 * Pull older pages until one adds a settled row this list shows, or the
	 * server runs out, then reveal the new rows in place. The visible limit only
	 * grows once rows actually arrived; growing it up front (the old behaviour)
	 * turned an empty page into a "Show fewer" that collapsed nothing. A page
	 * that failed, timed out or was superseded ends the run: the cursor did not
	 * move, so asking again would repeat the same read (the next click retries).
	 */
	async function loadMoreSessions() {
		if (loadingOlder) return;
		loadingOlder = true;
		const before = settledRows.length;
		try {
			for (let page = 0; page < OLDER_PAGES_PER_CLICK && $sessionsHasMore; page++) {
				if (!(await appData.loadMoreSessions())) break;
				if (settledRows.length > before) break;
			}
			if (settledRows.length > before) {
				settledLimit = Math.max(settledLimit, before + SHOW_MORE_STEP);
			}
		} finally {
			loadingOlder = false;
			shelfSettledAt = Date.now();
		}
	}

	function showFewerSettled() {
		if (Date.now() - shelfSettledAt < SHELF_SETTLE_MS) return;
		settledLimit = SETTLED_LIMIT;
	}
</script>

<svelte:window onkeydown={handleWindowKeydown} />
<svelte:document onvisibilitychange={() => (docVisible = document.visibilityState === 'visible')} />

{#snippet card(row: CardRow, compact = false, showProject = false, movable = false)}
	<SessionCard
		session={row.session}
		status={row.status}
		openPr={row.openPr}
		projectLabel={projectLabel(row.session)}
		active={!phone && row.session.id === openChatId}
		saying={row.session.id === openChatId ? openLine : null}
		compacting={isCompacting(row.session.id)}
		unread={unread.has(row.session.id)}
		{now}
		timestamp={row.ts}
		{compact}
		{showProject}
		{selecting}
		selected={selected.has(row.session.id)}
		onSelectToggle={toggleSelected}
		onLongPress={holdRow}
		movable={movable && !selecting}
		onMoveStart={startMove}
		moving={rowMove.id === row.session.id}
		shift={rowMove.shiftOf(row.session.id)}
		onOpen={(id: string) => { seeResult(id); onOpenSession(id); }}
		onSettled={leaveSettledRow}
		onSnooze={(id) => openSnooze([id], true)}
		onContextMenu={openRowMenu}
		tabStop={row.session.id === tabStopId}
	/>
{/snippet}

{#snippet laneRows(lane: FoldLane, groups: ProjectGroup[], compact = false, block: string = lane)}
	{#each groups as group (group.key)}
		{@const fold = projectFold(lane, group.key)}
		{@const folded = !!group.label && !!collapsedGroups[fold]}
		<div class="proj-group" class:run={isRun(group)} animate:slideGroup>
			{#if group.label}
				{@render projHead(lane, group, fold, folded, block)}
			{/if}
			{#if !folded}
				{#each group.rows as row (row.session.id)}
					{@render card(row, compact, !group.label && spansProjects, lane !== 'settled' && !mixed(group) && group.rows.length > 1)}
				{/each}
			{/if}
		</div>
	{/each}
{/snippet}

{#snippet projHead(lane: FoldLane, group: ProjectGroup, fold: string, folded: boolean, block: string)}
	<button
		data-glide={`${block}:${group.key}`}
		class="proj-head"
		class:closed={folded}
		title={group.label}
		aria-expanded={!folded}
		onclick={() => toggleGroup(fold)}
	>
		<span class="chev"><ChevronDown size={12} strokeWidth={2} /></span>
		<span class="name">{group.label}</span>
		{#if folded}
			<span class="n">{group.rows.length}</span>
			<!-- A folded project still says what its chats are doing. -->
			{#if lane !== 'settled'}{@render rollup(group.rows)}{/if}
		{/if}
	</button>
{/snippet}

{#snippet rollup(groupRows: CardRow[])}
	{@const counts = workloadCounts(groupRows, unread)}
	{@const summary = workloadSummary(counts)}
	{#if summary}
		<span class="rollup" role="img" aria-label={summary} title={summary}>
			{#each WORKLOAD_KEYS as key (key)}
				{#if counts[key] > 0}
					<span class="roll" aria-hidden="true"><span class="wmark {key}"></span>{counts[key]}</span>
				{/if}
			{/each}
		</span>
	{/if}
{/snippet}

{#snippet filterNote()}
	<p class="text-xs text-muted-foreground px-2 py-1">Filters apply to loaded chats only. Search reaches all history.</p>
{/snippet}

{#snippet sect(key: 'snoozed' | 'settled', label: string, count: number)}
	<button
		class="sect"
		data-glide={key}
		class:closed={collapsedGroups[key]}
		onclick={() => (phone ? toggleGroup(key) : void toggleFoot(key))}
		aria-expanded={!collapsedGroups[key]}
	>
		<span class="lbl">{label}</span> <span class="n">{phone ? count : count.toLocaleString()}</span>
		<span class="chev"><ChevronDown size={14} strokeWidth={2} /></span>
	</button>
{/snippet}

{#snippet globalControls()}
	<AwayAllChatsSwitch variant={phone ? 'drawer' : 'bar'} />
	<DesktopUpdateButton bar={!phone} panelBounds={phone ? null : colRef} onOpen={onOpenUpdates} bind:this={updater} bind:canCheck />
	<NotificationCenter bar={!phone} />
{/snippet}

{#snippet selectionBar()}
	<!-- Takes the bar's place while rows are selected. -->
	<div class="selbar" class:crowded={anySelectedSettled && anySelectedSettleable} inert={!selecting} aria-hidden={selecting ? undefined : 'true'}>
		<button class="icon-btn" type="button" aria-label="Cancel selection" onclick={cancelSelection}>
			<X size={18} strokeWidth={1.75} />
		</button>
		<span class="cnt" aria-live="polite">{selected.size}<span class="cnt-word">{' '}selected</span></span>
		{#if anySelectedSettled}
			<button class="act" type="button" aria-label="Active" onclick={() => runBulk('activate')}>
				<Undo2 size={15} strokeWidth={2} /><span class="lbl">Active</span>
			</button>
		{/if}
		{#if anySelectedSettleable}
			<button class="act snooze" type="button" aria-label="Snooze" aria-haspopup="dialog" onclick={snoozeSelected}>
				<AlarmClock size={15} strokeWidth={2} /><span class="lbl">Snooze</span>
			</button>
			<button class="act primary" type="button" aria-label="Settle" onclick={() => runBulk('settle')}>
				<Check size={15} strokeWidth={2.25} /><span class="lbl">Settle</span>
			</button>
		{/if}
		{#if phone && loneRow}
			<button class="icon-btn" type="button" aria-label="More actions" aria-haspopup="dialog" onclick={() => (sheet = 'chat')}>
				<Ellipsis size={20} strokeWidth={1.75} />
			</button>
		{/if}
	</div>
{/snippet}

{#snippet nothingActive()}
	{#if $sessionListStatus === 'ready'}
		<p class="empty">{!settledLaneShown ? emptyLabel : phone ? 'Nothing active. Swipe a settled chat left to bring it back.' : 'Nothing active.'}</p>
	{:else if $sessionListStatus === 'failed'}
		<!-- No list has arrived yet, so "No chats yet" would be a guess. -->
		<!-- Stays mounted through a retry so the button keeps keyboard focus;
		     a background refresh that fails again does not re-announce it. -->
		<div class="empty">
			<p class="empty-line" role="status">Couldn't load your chats.</p>
			<button type="button" class="shelf" aria-disabled={retryingList} aria-busy={retryingList} onclick={retryList}>
				{#if retryingList}<Loader2 class="shelf-spin" size={14} strokeWidth={2} />{/if}
				Try again
			</button>
		</div>
	{:else}
		<p class="empty" role="status">Loading chats…</p>
	{/if}
{/snippet}

{#snippet snoozedHead()}
	{@render sect('snoozed', 'Snoozed', snoozedRows.length)}
{/snippet}

{#snippet snoozedLane()}
	{#if snoozedRows.length > 0 && !collapsedGroups.snoozed}
		<!-- One list in wake order, so no project headers: each row names its own. -->
		<div class="cards" data-group="snoozed">
			{#each snoozedRows as row (row.session.id)}
				{@render card(row, true, spansProjects)}
			{/each}
		</div>
	{/if}
{/snippet}

{#snippet settledHead()}
	{#if settledLaneShown}
		{@render sect('settled', !phone && (filtersSet || $settledTotal === null) ? 'Settled · loaded' : 'Settled', filtersSet ? settledRows.length : ($settledTotal ?? settledRows.length))}
	{/if}
{/snippet}

{#snippet settledLane()}
	{#if settledLaneShown && !collapsedGroups.settled}
		{#each settledDays as day (day.label)}
			<div class="daylabel">{day.label}</div>
			<div class="cards" data-group="settled">
				{@render laneRows('settled', day.groups, true)}
			</div>
		{/each}

		{#if loadingOlder}
			<!-- Held for the whole multi-page run so the label cannot flip
			     between "Load older", "Show N more" and "Show fewer" mid-load. -->
			<button class="shelf" disabled aria-busy="true">
				<Loader2 class="shelf-spin" size={14} strokeWidth={2} />
				Loading older {phone ? 'chats' : 'sessions'}…
			</button>
		{:else if hiddenSettled > 0}
			<button class="shelf" onclick={() => (settledLimit += SHOW_MORE_STEP)}>
				Show {Math.min(hiddenSettled, SHOW_MORE_STEP)} more
				<ChevronDown size={14} strokeWidth={2} />
			</button>
		{:else if $sessionsHasMore}
			<!-- Everything loaded is on screen and the server holds more: the
			     initial load is capped at one page (W1), so fetch the next one
			     on demand instead of paging through the whole history up front.
			     `has_more` already excludes archived chats (server-side). -->
			<button class="shelf" onclick={loadMoreSessions}>
				Load older {phone ? 'chats' : 'sessions'}
				<ChevronDown size={14} strokeWidth={2} />
			</button>
		{:else if fullyExpanded}
			<button class="shelf" onclick={showFewerSettled}>
				Show fewer
				<ChevronRight size={14} strokeWidth={2} />
			</button>
		{/if}
	{/if}
{/snippet}

{#snippet listSheets()}
	<SidebarSheet open={sheet === 'filter'} label="Filter chats" marker="drawerFilter" {phone} placement="scope" onClose={() => (sheet = null)}>
		{#if !phone}{@render filterNote()}{/if}
		{#if projectOptions.length > 0}
			<h4>Project</h4>
			<div class="opts" class:touch={phone} bind:this={filterOpts}>
				{#if openFilterGroup}
					<button class="opt opt-back" type="button" data-filter-back onclick={() => showFilterGroup(null)}><ChevronLeft size={14} strokeWidth={2} aria-hidden="true" />{openFilterGroup.name}</button>
					{#each openFilterGroup.options as opt (opt.id)}
						<button class="opt" type="button" aria-pressed={projectFilter === opt.id} onclick={() => (projectFilter = opt.id)}>{opt.label}</button>
					{/each}
				{:else}
					<button class="opt" type="button" aria-pressed={!projectFilter} onclick={() => (projectFilter = null)}>All projects</button>
					{#each projectFilterGroups.rows as group (group.name)}
						{@const holdsFilter = group.options.some((o) => o.id === projectFilter)}
						<button class="opt opt-group" class:holds-filter={holdsFilter} type="button" aria-label="{group.name}, {group.options.length} {group.options.length === 1 ? 'project' : 'projects'}{holdsFilter ? ', has the active filter' : ''}" data-filter-group={group.name} onclick={() => showFilterGroup(group.name)}><Folder size={13} strokeWidth={2} aria-hidden="true" />{group.name}<span class="opt-count">{group.options.length}</span><ChevronRight size={13} strokeWidth={2} aria-hidden="true" /></button>
					{/each}
					{#each projectFilterGroups.ungrouped as opt (opt.id)}
						<button class="opt" type="button" aria-pressed={projectFilter === opt.id} onclick={() => (projectFilter = opt.id)}>{opt.label}</button>
					{/each}
				{/if}
			</div>
		{/if}
		<h4>Device</h4>
		<div class="opts" class:touch={phone}>
			<button class="opt" type="button" aria-pressed={!deviceFilter} onclick={() => (deviceFilter = null)}>All devices</button>
			{#each deviceOptions as opt (opt.id)}
				<button class="opt" type="button" aria-pressed={deviceFilter === opt.id} onclick={() => (deviceFilter = opt.id)}>{opt.label}</button>
			{/each}
		</div>
		{#if phone}{@render filterNote()}{:else}
			<div class="list-acts">
				<button type="button" class="list-act" role="switch" aria-checked={groupedByProject} onclick={() => toggleGroup(GROUPED)}>
					<Folder size={15} strokeWidth={1.75} aria-hidden="true" /><span>Group by project</span>
					{#if groupedByProject}<Check size={15} strokeWidth={2} aria-hidden="true" />{/if}
				</button>
			</div>
		{/if}
	</SidebarSheet>

	<SidebarSheet open={sheet === 'snooze'} label={(phone ? snoozeSheet.count : snoozeTargets.length) > 1 ? 'Snooze chats' : 'Snooze chat'} subtitle={snoozeSheet.name} marker="drawerSnooze" {phone} placement="dock" anchor={snoozeAnchor} onClose={() => (sheet = null)}>
		{#if phone || sheet === 'snooze'}
			<SnoozePicker now={snoozeOpenedAt} count={phone ? snoozeSheet.count : snoozeTargets.length} {phone} onPick={applySnooze} />
		{/if}
	</SidebarSheet>
	{#if phone}
		<ChatActionsSheet
			open={sheet === 'chat' && !!loneRow}
			session={loneSession}
			onDone={() => { sheet = null; cancelSelection(); }}
			onClose={() => (sheet = null)}
		/>
	{/if}
	{#if rowMenu && rowMenuSession}
		<!-- A fresh menu per right-click, so it always opens at the new point. -->
		{#key rowMenu}
			<SessionContextMenu session={rowMenuSession} x={rowMenu.x} y={rowMenu.y} onClose={() => (rowMenu = null)} />
		{/key}
	{/if}
{/snippet}

{#snippet home()}
	<div class="col home" bind:this={colRef} class:selecting>
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<div
			class="list"
			bind:this={listRef}
			onclickcapture={dropStrayClick}
			onkeydown={handleListKeydown}
			onfocusin={trackFocus}
			onfocusout={dropFocus}
			onpointerover={trackHover}
			onpointerleave={() => (hoveredRowId = null)}
			onscroll={() => (scrolledAt = Date.now())}
		>
			<header class="home-head">
				<div class="home-tools">
					{#if projectOptions.length > 1 || deviceOptions.length > 1 || filtersSet}
						<button class="home-filter" class:set={filtersSet} type="button" aria-label="Filter" title={filterWords} aria-haspopup="dialog" aria-expanded={sheet === 'filter'} onclick={() => toggleSheet('filter')}>
							<span>{filterWords}</span><ChevronDown size={14} strokeWidth={2} aria-hidden="true" />
						</button>
					{/if}
					<div class="home-controls">{@render globalControls()}</div>
				</div>
				<h1 tabindex="-1" data-home-title>
					{#each headline as text, i (i)}<span class:soft={i > 0}>{text}</span>{/each}
				</h1>
				{@render homeNote?.()}
			</header>

			{#if agent && agentChatId && agentRow}
				<AgentRow phone name={agent.name} state={agentRow} onOpen={() => { sheet = null; cancelSelection(); onOpenSession(agentChatId); }} />
			{/if}
			{#if needsYouRows.length > 0}
				<h2 class="sr-only">Needs you</h2>
				<div class="cards" data-group="needs-you">{@render laneRows('needs', needsYouGroups)}</div>
			{/if}
			{#if activeRows.length > 0}
				<h2 class="sr-only">Active</h2>
				<div class="cards" data-group="active">{@render laneRows('active', activeGroups)}</div>
			{:else if needsYouRows.length === 0}
				{@render nothingActive()}
			{/if}
			<div class="home-quiet">
				{#if snoozedRows.length > 0}{@render snoozedHead()}{/if}
				{@render snoozedLane()}{@render settledHead()}{@render settledLane()}
			</div>
		</div>

		<p class="sr-only" aria-live="polite">{moveSaid}</p>
		<div class="home-dock">
			{@render homeBar?.({ ask, askLabel })}
			{@render selectionBar()}
		</div>
		{@render listSheets()}
	</div>
{/snippet}

<aside class="sidebar" class:phone aria-label="Chats">
	{#if phone}
		{@render home()}
	{:else}
	<div class="panel-plane">
	<div class="col desk" bind:this={colRef} class:selecting>
		<div class="p-top">
			<header class="p-head">
				<PanelToggle />
				{#if view === 'chats'}<button class="scope" class:set={filtersSet} type="button" aria-label={`Filter: ${filterWords}`} title={filterWords} aria-haspopup="dialog" aria-expanded={sheet === 'filter'} onclick={() => toggleSheet('filter')}>
					<span>{filterWords}</span><ChevronDown size={14} strokeWidth={2} aria-hidden="true" />
				</button>{/if}
				<div class="p-acts">{@render globalControls()}</div>
			</header>

			{#if view === 'chats' && agent && agentChatId && agentRow}
				<AgentRow
					name={agent.name}
					state={agentRow}
					lastActive={agentRow.kind === 'idle' && agentLastAt ? formatAgo(Math.max(0, now - agentLastAt)) : null}
					callId={agentChatId}
					active={agentChatId === openChatId}
					onOpen={() => { sheet = null; cancelSelection(); onOpenSession(agentChatId); }}
				/>
			{/if}
		</div>

		<!-- Delegated from the rows, which carry their own roles: arrows move
		     between rows, and focus or a hovering mouse holds a row's section. -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<div
			class="list"
			class:next-shown={!!next}
			class:foot-shown={settledLaneShown || snoozedRows.length > 0}
			class:feet-shown={settledLaneShown && snoozedRows.length > 0}
			hidden={view !== 'chats'}
			bind:this={listRef}
			onscroll={() => (scrolledAt = Date.now())}
			onclickcapture={dropStrayClick}
			onkeydown={handleListKeydown}
			onfocusin={trackFocus}
			onfocusout={dropFocus}
			onpointerover={trackHover}
			onpointerleave={() => (hoveredRowId = null)}
		>
			<div class="headline-row">
				<h2 class="headline" data-headline>{headline.join(', ')}</h2>
				{#if broadcastCandidates.length > 0}
					<button class="icon-btn" type="button" aria-label="Message all active chats" title="Message all active chats" aria-haspopup="dialog" onclick={() => { sheet = null; openBroadcastDialog(); }}>
						<Megaphone size={17} strokeWidth={1.75} aria-hidden="true" />
					</button>
				{/if}
			</div>
			{#if needsYouRows.length > 0}
				<h3 class="sr-only">Needs you</h3>
				<div class="cards" data-group="needs-you">{@render laneRows('needs', needsYouGroups)}</div>
			{/if}
			{#if workingRows.length > 0}
				<h3 class="sr-only">Working</h3>
				<div class="cards" data-group="working">{@render laneRows('active', workingGroups, false, 'working')}</div>
			{/if}
			{#if freshRows.length > 0}
				<h3 class="sr-only">New replies</h3>
				<div class="cards" data-group="fresh">{@render laneRows('active', freshGroups, false, 'fresh')}</div>
			{/if}
			{#if restRows.length > 0}
				<h3 class="sr-only">Active</h3>
				<div class="cards" data-group="active">{@render laneRows('active', restGroups)}</div>
			{:else if activeRows.length === 0 && needsYouRows.length === 0 && $sessionListStatus !== 'ready'}
				<!-- A list that was read and is empty is already the headline's news. -->
				{@render nothingActive()}
			{/if}
			<div class="spare"></div>
			<!-- Snoozed, then Settled, always just above the bar; opened, a lane's rows follow its line in the list. -->
			{#if snoozedRows.length > 0}
				<div class="foot snoozed-foot" class:closed={collapsedGroups.snoozed} class:lifted={settledLaneShown} bind:this={snoozedFoot}>{@render snoozedHead()}</div>
			{/if}
			{@render snoozedLane()}
			{#if settledLaneShown}
				<div class="foot settled-foot" class:closed={collapsedGroups.settled} bind:this={settledFoot}>{@render settledHead()}</div>
			{/if}
			{@render settledLane()}
		</div>

		<!-- The open page's list (ViewShell), and search (SpotlightSearch), put themselves here. -->
		<div class="lent" bind:this={listHost} hidden={view !== 'page'}></div>
		<div class="lent" bind:this={searchHost} hidden={view !== 'search'}></div>

		<p class="sr-only" aria-live="polite">{moveSaid}</p>
		<div class="dock">
			<div class="dock-bar" inert={selecting}>
				<AskBar words={askLabel} onAsk={ask} onSearch={onOpenSpotlight} {menuOpen} {onMenu} {onMenuClose} searching={view === 'search'}
					back={view === 'chats' ? null : { label: view === 'page' ? 'Back to chats' : 'Close search', go: onBack, badge: view === 'page' ? badge : null }}
					next={view === 'chats' ? next : null} />
			</div>
			{@render selectionBar()}
		</div>
		{@render listSheets()}
	</div>
	</div>
	{/if}

	<BroadcastDialog open={broadcastDialog.open} candidates={broadcastCandidates} onClose={closeBroadcastDialog} />
</aside>

<style>
	.sidebar {
		position: relative;
		width: 100%;
		height: 100%;
		display: flex;
		min-height: 0;
		background: var(--sidebar);
		color: var(--sidebar-foreground);
	}

	.panel-plane { position: relative; display: flex; flex: 1; min-width: 0; min-height: 0; }

	.col {
		position: relative;
		flex: 1;
		min-width: 0;
		min-height: 0;
		display: flex;
		flex-direction: column;
		/* clip, not hidden: a hidden box can still be scrolled, and focus landing
		   in the sliding selection bar used to shift the whole column up. */
		overflow: hidden;
		overflow: clip;
	}

	/* Top block: the row of controls, then the agent on its own card. No z-index
	   on it (#1678): it would trap the notification panel below the rows. */
	.p-top { flex: none; position: relative; padding: 0 12px; background: var(--sidebar); }
	.p-head { display: flex; align-items: center; gap: 4px; height: 52px; }
	.scope { display: inline-flex; align-items: center; gap: 5px; min-width: 0; height: 32px; padding: 0 8px; border: 0; border-radius: var(--radius-control); background: none; color: var(--sidebar-muted); font: inherit; font-size: 14px; font-weight: 500; cursor: pointer; }
	.scope:hover, .scope[aria-expanded='true'] { background: var(--row-hover); color: var(--sidebar-foreground); }
	.scope.set { color: var(--sidebar-foreground); font-weight: 600; }
	.scope span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.scope :global(svg) { flex: none; }
	.p-acts { display: flex; flex: none; align-items: center; gap: 4px; margin-left: auto; }

	.icon-btn {
		width: 40px;
		height: 40px;
		flex: none;
		display: grid;
		place-items: center;
		padding: 0;
		border: 0;
		border-radius: 10px;
		background: transparent;
		color: var(--sidebar-muted);
		cursor: pointer;
	}
	.icon-btn:hover { background: var(--sidebar-accent); color: var(--foreground); }

	/* The marks are the rows' own shapes, small: a diamond that needs you, a dot
	   that works, a ring with work in the background, a bar for a new result. */
	.wmark {
		flex: none;
		width: 7px;
		height: 7px;
		border-radius: 50%;
		background: var(--primary);
		forced-color-adjust: none;
	}
	.wmark.needs { border-radius: 1.5px; background: var(--warning); transform: rotate(45deg); }
	.wmark.background { background: transparent; box-shadow: inset 0 0 0 1.5px var(--primary); }
	.wmark.fresh { width: 2px; height: 10px; border-radius: 1px; }
	/* The ledger */
	.list {
		position: relative;
		isolation: isolate; /* The sliding highlight lies behind the rows. */
		flex: 1 1 auto;
		min-height: 0;
		display: flex;
		flex-direction: column;
		overflow-x: hidden;
		overflow-y: auto;
		/* A row brought into view clears the bar at the foot. */
		scroll-padding: 8px 0 88px;
		padding: 0 12px 92px;
		scrollbar-width: thin;
		scrollbar-color: var(--border-strong) transparent;
	}
	.list.next-shown { padding-bottom: 132px; scroll-padding-bottom: 128px; }
	/* And the Snoozed and Settled lines held above it, where the rows fade out behind them. */
	.desk .list.foot-shown { scroll-padding-bottom: 144px; }
	.desk .list:is(.foot-shown.next-shown, .feet-shown) { scroll-padding-bottom: 184px; }
	.desk .list.feet-shown.next-shown { scroll-padding-bottom: 224px; }
	/* Nothing in the list gives up height to fit: a long list scrolls. */
	.list > * { flex: none; }
	.list[hidden], .lent[hidden] { display: none; }
	.lent { position: relative; flex: 1; min-height: 0; }
	.headline-row { display: flex; align-items: flex-start; gap: 8px; margin: 20px 0 12px 12px; }
	.headline-row .icon-btn { margin-block: -4px; }
	.headline { flex: 1; min-width: 0; margin: 0; font-size: 28px; font-weight: 600; line-height: 1.15; letter-spacing: -0.03em; color: var(--foreground); text-wrap: balance; }
	.desk .cards ~ .cards { margin-top: 18px; }
	/* Its last row ends clear of the fade above the Settled line. */
	.desk .cards[data-group='snoozed'] { margin-block: 0 16px; }
	/* The height a short list leaves over, so the lines below rest at its foot. */
	.list > .spare { flex: 1 0 12px; }
	/* At the foot of a short list, and held there while a long one scrolls behind them. */
	.foot { position: sticky; bottom: 0; z-index: 2; }
	.foot::before { content: ''; position: absolute; inset: -16px -12px 0; z-index: -1; background: linear-gradient(transparent, var(--sidebar) 18px); pointer-events: none; }
	/* Nothing follows it when closed, so the rows behind end here. */
	.foot.closed:not(.lifted)::before { bottom: -36px; }
	/* Snoozed stands on the Settled line (a .sect's height), clear of its fade. */
	.snoozed-foot { z-index: 3; }
	.snoozed-foot.lifted { bottom: 40px; }
	.cards, .proj-group { display: flex; flex-direction: column; }
	/* Tiers: the lane label, then this quieter project label, then its rows. */
	.proj-head {
		display: flex;
		align-items: center;
		gap: 4px;
		width: 100%;
		min-width: 0;
		padding: 4px 8px 4px 8px;
		border: 0;
		border-radius: var(--radius-control);
		background: transparent;
		font: inherit;
		font-size: var(--fs-caption);
		font-weight: 500;
		color: var(--subtle-foreground);
		text-align: left;
		cursor: pointer;
	}
	.proj-head .name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.proj-head .n { flex: none; font-weight: 400; font-variant-numeric: tabular-nums; }
	.rollup { flex: none; display: inline-flex; align-items: center; gap: 8px; margin-left: auto; padding-right: 4px; }
	.roll { display: inline-flex; align-items: center; gap: 3px; font-weight: 400; font-variant-numeric: tabular-nums; }
	.roll .wmark { width: 6px; height: 6px; }
	.roll .wmark.fresh { width: 2px; height: 9px; }
	.proj-head .chev { flex: none; display: inline-flex; transition: transform 0.2s cubic-bezier(0.16, 1, 0.3, 1); }
	.proj-head.closed .chev { transform: rotate(-90deg); }
	.proj-head:hover { color: var(--muted-foreground); }
	.proj-head:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	/* The space between groups sits outside the group, never in its heading: a
	   group's rows must keep their place inside it when it changes position,
	   or they would jump the moment its glide begins. */
	.proj-group + .proj-group { margin-top: 12px; }

	.sect {
		display: flex;
		align-items: center;
		gap: 6px;
		width: 100%;
		min-height: 40px;
		/* On the rows' own text edge. */
		padding: 0 12px 0 50px;
		border: 0;
		border-radius: 12px;
		background: none;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 14px;
		text-align: left;
		cursor: pointer;
	}
	.sect .lbl { flex: none; }
	.desk .sect:hover { background: var(--row-hover); color: var(--sidebar-foreground); }
	.sect:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.sect .n { font-variant-numeric: tabular-nums; }
	.sect .chev { display: inline-flex; margin-left: auto; color: var(--subtle-foreground); transition: transform 0.2s cubic-bezier(0.16, 1, 0.3, 1); }
	.sect.closed .chev { transform: rotate(-90deg); }

	.daylabel { padding: 10px 12px 3px 50px; font-size: var(--fs-caption); font-weight: 500; color: var(--subtle-foreground); }
	.empty {
		margin: 0;
		padding: 0 12px 12px;
		font-size: 14px;
		line-height: 1.5;
		color: var(--muted-foreground);
	}

	.shelf {
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 6px;
		width: 100%;
		height: 36px;
		margin-top: 10px;
		border: 0;
		border-radius: 10px;
		background: transparent;
		color: var(--subtle-foreground);
		font: inherit;
		font-size: 12.5px;
		cursor: pointer;
	}
	.shelf:hover:not(:disabled) { background: var(--sidebar-accent); color: var(--muted-foreground); }
	.shelf:disabled, .shelf[aria-disabled='true'] { cursor: default; opacity: 0.7; }
	.empty-line { margin: 0; }

	/* The selected row's highlight while it slides from the last one. */
	.list > :global(.row-highlight) { position: absolute; z-index: -1; border-radius: 12px; background: var(--row-selected); pointer-events: none; }
	:global(.sidebar .list[data-gliding] .scard.active) { background: transparent !important; }

	:global(.sidebar .list[data-gliding] .hover-acts) { opacity: 0; }

	/* ── Phone home ─────────────────────────────────────────────────────── */
	.sidebar.phone, .home { background: var(--background); color: var(--foreground); }
	.home .list { padding: env(safe-area-inset-top, 0px) 0 calc(120px + env(safe-area-inset-bottom, 0px)); scroll-padding-bottom: calc(100px + env(safe-area-inset-bottom, 0px)); scrollbar-width: none; overscroll-behavior: contain; }
	.home .list::-webkit-scrollbar { display: none; }
	/* Rows pass under the status bar, never through its clock. */
	.home::before { content: ''; position: absolute; inset: 0 0 auto; z-index: 7; height: env(safe-area-inset-top, 0px); background: var(--background); }
	.home-head { padding: 6px 24px 26px; }
	.home-tools { display: flex; align-items: center; justify-content: space-between; min-height: 44px; margin-right: -12px; }
	.home-controls { display: flex; align-items: center; margin-left: auto; }
	.home-filter { display: inline-flex; align-items: center; gap: 4px; min-width: 0; height: 44px; padding: 0; border: 0; background: none; color: var(--muted-foreground); font: inherit; font-size: 15px; }
	.home-filter span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.home-filter.set { color: var(--foreground); font-weight: 550; }
	.home-filter :global(svg) { flex: none; }
	.home h1 { margin: 10px 0 0; font-size: 38px; line-height: 1.14; font-weight: 600; letter-spacing: -0.035em; outline: none; }
	.home h1 span { display: block; }
	.home h1 .soft { color: var(--muted-foreground); }
	.home .cards, .home .proj-group { gap: 0; }
	.home .list > .cards ~ .cards, .home .proj-group.run + .proj-group { margin-top: 24px; }
	/* What waits and what failed are one group; what works is the next. */
	.home [data-group='needs-you'] .proj-group + .proj-group { margin-top: 0; }
	.home .proj-group:not(.run) + .proj-group { margin-top: 0; }
	.home-quiet { margin-top: 20px; }
	.home .sect { position: static; min-height: 52px; margin: 0; padding: 0 24px; border: 0; background: none; font-size: 15px; font-weight: 450; color: var(--muted-foreground); }
	.home .sect .chev { margin-left: 0; color: inherit; }
	.home .daylabel { padding: 14px 24px 4px; font-size: 14px; font-weight: 450; color: var(--muted-foreground); }
	.home .empty { padding: 0 24px; font-size: 15px; text-align: left; color: var(--muted-foreground); }
	.home .shelf { justify-content: flex-start; height: 52px; margin: 0; padding: 0 24px; border-radius: 0; font-size: 15px; color: var(--foreground); }
	.home .empty .shelf { padding: 0; }

	.home-dock { position: absolute; inset: auto 0 0; z-index: 8; pointer-events: none; }
	.home-dock > :global(*) { pointer-events: auto; }
	/* Rows fade out before the bar instead of showing round it. */
	.home-dock::before { content: ''; position: absolute; inset: -44px 0 0; z-index: -1; background: linear-gradient(transparent, var(--background) 48px); }
	.home .selbar {
		top: auto;
		bottom: calc(10px + env(safe-area-inset-bottom, 0px));
		left: 10px;
		right: 10px;
		gap: 4px;
		height: 56px;
		padding: 0 6px;
		border: 0;
		border-radius: 28px;
		background: var(--foreground);
		color: var(--background);
		opacity: 0;
		visibility: hidden;
		transform: translateY(12px);
		transition: transform var(--dur-quick) var(--spring-quick), opacity 120ms ease, visibility 0s 200ms;
	}
	.home.selecting .selbar { opacity: 1; visibility: visible; transform: none; transition-delay: 0s; }
	.home .selbar .icon-btn, .home .selbar .act { justify-content: center; min-width: 44px; height: 44px; border-radius: 22px; background: transparent; color: inherit; }
	.home .selbar .act { padding: 0 10px; font-size: 15px; font-weight: 550; }
	.home .selbar .act :global(svg) { display: none; }
	.home .selbar :is(.icon-btn, .act):active { background: color-mix(in oklab, currentColor 16%, transparent); }
	.home .cnt { font-size: 15px; font-weight: 550; color: inherit; }
	.home .crowded .act .lbl, .home .act.snooze .lbl { display: inline; }
	.home .crowded .cnt-word { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }

	/* The dock: the Ask bar, and the selection bar that takes its place. Rows
	   fade out before it instead of showing round it. */
	.dock { position: absolute; inset: auto 0 0; z-index: 8; padding: 0 12px 12px; pointer-events: none; }
	.dock > :global(*) { pointer-events: auto; }
	.dock::before { content: ''; position: absolute; inset: -28px 0 0; z-index: -1; background: linear-gradient(transparent, var(--sidebar) 34px); }
	.dock-bar { transition: opacity 120ms ease; }
	.selecting .dock-bar { opacity: 0; }

	/* Selection bar */
	.selbar {
		position: absolute;
		left: 12px;
		right: 12px;
		bottom: 12px;
		display: flex;
		align-items: center;
		gap: 4px;
		height: 52px;
		padding: 0 6px;
		border-radius: 26px;
		background: var(--foreground);
		color: var(--background);
		opacity: 0;
		visibility: hidden;
		transform: translateY(12px);
		transition: transform var(--dur-quick) var(--spring-quick), opacity 120ms ease, visibility 0s 200ms;
	}
	.col.selecting .selbar { opacity: 1; visibility: visible; transform: none; transition-delay: 0s; }
	.desk .selbar :is(.icon-btn, .act) { border-radius: 20px; background: transparent; color: inherit; }
	.desk .selbar :is(.icon-btn, .act):hover { background: color-mix(in oklab, currentColor 14%, transparent); }
	.desk .selbar .cnt { color: inherit; }
	/* A snoozed row offers Active, Snooze and Settle at once: the count gives
	   way first so the three buttons fit a phone-width bar. */
	.cnt { min-width: 0; margin-right: auto; padding-left: 2px; overflow: hidden; text-overflow: ellipsis; font-size: 13px; font-weight: 650; white-space: nowrap; color: var(--foreground); }
	.act {
		display: flex;
		flex-shrink: 0;
		align-items: center;
		gap: 6px;
		height: 34px;
		padding: 0 12px;
		white-space: nowrap;
		border: 0;
		border-radius: 10px;
		background: var(--row-hover);
		color: var(--foreground);
		font: inherit;
		font-size: 13px;
		font-weight: 600;
		cursor: pointer;
	}
	.act:hover { background: var(--row-selected); }
	.act.primary { background: var(--action); color: var(--action-foreground); }
	.act.primary:hover { background: var(--action-hover); }
	/* A finger needs 44px, also when a crowded bar drops the labels (#1615):
	   in the phone app and in the browser on any touch screen, including a
	   touch laptop whose main pointer is its trackpad. */
	@media (pointer: coarse), (any-pointer: coarse) {
		.act, .selbar .icon-btn { justify-content: center; min-width: 44px; height: 44px; }
	}
	/* A narrow sidebar cannot fit every labelled button (the bar's content box
	   is about 248px at the desktop default width, 374px on a 390px phone).
	   Each button carries an aria-label, so the words go first: Snooze's, then
	   all three when a snoozed row adds Active, then the word after the count
	   at the narrowest sidebar. */
	.selbar { container-type: inline-size; }
	@container (max-width: 359px) {
		.crowded .act { padding: 0 10px; }
		.crowded .act .lbl { display: none; }
	}
	@container (max-width: 309px) {
		.act.snooze { padding: 0 10px; }
		.act.snooze .lbl { display: none; }
	}
	@container (max-width: 229px) {
		.cnt-word { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
	}

	/* Sheet contents (SidebarSheet supplies the surface). */
	h4 { margin: 0 4px 8px; font-size: 13px; font-weight: 600; color: var(--muted-foreground); }
	.opts { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
	.opt {
		max-width: 100%;
		height: 30px;
		padding: 0 11px;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		border: 1px solid var(--border);
		border-radius: 15px;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 12.5px;
		cursor: pointer;
	}
	.opt:hover { color: var(--foreground); border-color: var(--border-strong); }
	.opt-group, .opt-back { display: inline-flex; align-items: center; gap: 5px; }
	.opt-group { color: var(--foreground); font-weight: 500; }
	.opt-group.holds-filter { border-color: color-mix(in oklch, var(--primary) 45%, transparent); }
	.opt-back { border-style: dashed; }
	.opt-count { font-size: 11px; font-weight: 400; color: var(--muted-foreground); }
	.opt[aria-pressed='true'] {
		background: color-mix(in oklch, var(--primary) 16%, transparent);
		border-color: color-mix(in oklch, var(--primary) 45%, transparent);
		color: var(--primary);
	}

	/* Phone: the sheet is outside .sidebar, so its pills carry their own class. */
	.opts.touch { gap: 8px; margin-bottom: 18px; }
	.opts.touch .opt { height: 44px; padding: 0 16px; border-radius: 22px; font-size: 14.5px; color: var(--foreground); }
	.opts.touch .opt[aria-pressed='true'] { color: var(--primary); font-weight: 600; }
	.phone-sheet-row.on { font-weight: 600; }

	/* What else the list offers, under its filters. */
	.list-acts { display: flex; flex-direction: column; margin: 4px -4px 0; padding: 6px 0; border-top: 1px solid var(--border); }
	.list-act { display: flex; align-items: center; gap: 10px; height: 36px; padding: 0 8px; border: 0; border-radius: 10px; background: none; color: var(--foreground); font: inherit; font-size: 13px; text-align: left; cursor: pointer; }
	.list-act span { flex: 1; }
	.list-act :global(svg) { flex: none; color: var(--muted-foreground); }
	.list-act:hover { background: var(--row-hover); }

	:focus-visible { outline: 2px solid var(--ring); outline-offset: 1px; }

	.shelf :global(.shelf-spin) { animation: shelf-spin 0.9s linear infinite; }
	@keyframes shelf-spin { to { transform: rotate(360deg); } }

	/* Touch sizing on any touch-only pointer, not just the mobile shell. */
	@media (hover: none) {
		.scope { height: 44px; }
		.opt { height: 44px; }
		.shelf { height: 44px; }
	}

	@media (prefers-reduced-motion: reduce) {
		.selbar, .home .selbar, .dock-bar, .sect .chev { transition: none; }
		.shelf :global(.shelf-spin) { animation: none; }
	}
</style>
