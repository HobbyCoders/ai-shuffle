<script lang="ts">
	import { captureGitRetryGuard } from '$lib/stores/gitCheckoutAction';
	/**
	 * MainPanel - Content area that renders the active view
	 *
	 * Routes between ChatView, SettingsView, and other feature pages
	 * based on the layout store's activeView state.
	 */
	import { onDestroy, setContext, tick, untrack, type Snippet } from 'svelte';
	import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
	import { MediaQuery } from 'svelte/reactivity';
	import { activeView, settingsTargetForView, VIEW_TITLES } from '$lib/stores/layout.svelte';
	import { projects, sessions } from '$lib/stores/app-data.svelte';
	import { pendingDeepLink } from '$lib/stores/pending-deep-link';
	import { activeSession } from '$lib/stores/active-session';
	import { newChatSetup, newChatSetupNeed } from '$lib/stores/project-setup';
	import { get } from 'svelte/store';
	import { askAgentUnavailableReason } from '$lib/review/scope';
	import {
		git,
		gitStatus,
		gitPrState,
		githubFeaturesAvailable,
		branches as branchStore,
		deferGitOnOpen,
		whenTranscriptSettled,
		type GitLoadOptions
	} from '$lib/stores/git.svelte';
	import { githubAuthenticated as githubSignedIn, gitlabAuthenticated } from '$lib/stores/auth.svelte';
	import { githubRepoInfo } from '$lib/stores/github.svelte';
	import { gitControlsStreaming } from '$lib/stores/derived/active-streaming.svelte';
	import { createPrForTarget, runCommitChain } from './git-commit-flow';
	import {
		startShipOperation,
		type GitOperation
	} from '$lib/api/git';
	import type {
		CommitOptions,
		PushOptions,
		PullOptions,
		CreatePROptions,
		ShipItOptions,
		OperationOrigin
	} from '$lib/stores/derived/git-action-options';
	import { computeOperationSideEffects, resolveCommitPlan } from '$lib/stores/derived/git-action-options';
	import { isApiError } from '$lib/api/client';
	import { notify } from '$lib/stores/notifications';
	import { pullConflicts, pullNotification, resolveConflictsPrompt, resolveWithAgentReason } from './git-pull-notification';
	import { createResolveWithAgent, RESOLVE_AGENT_ACTION } from './git-resolve-with-agent';
	import { browserPanel } from '$lib/stores/browser-panel.svelte';
	import { sidePanel, sessionPanelKey, type SidePanelView } from '$lib/stores/side-panel.svelte';
	import SessionSidePanel from './SessionSidePanel.svelte';
	import { panelSpot, slidePanel } from './shell-motion';
	import ComputerUsePanel from '../ComputerUsePanel.svelte';
	import { computerUse } from '$lib/stores/computerUse.svelte';
	import { workerInstalls } from '$lib/stores/worker-presence';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import { gitActionPreferences } from '$lib/stores/gitActionPreferences.svelte';
	import { gitOperations, gitOperationRunning, type GitOperationAction } from '$lib/stores/gitOperations.svelte';
	import ChatView from './ChatView.svelte';
	import { subagentChats } from '$lib/stores/subagent-chats';
	import { platform } from '$lib/stores/platform.svelte';
	import type { MainPanelHeaderContext } from './main-panel-header';
	import StudioTopBar from './StudioTopBar.svelte';
	import ChatEdge from './ChatEdge.svelte';
	import { CHAT_FRAME, cornerGeometry, PILL_ROOM, type ChatFrame, type ChatPlace } from './chat-frame.svelte';
	import RunningTasksList from '$lib/components/chat/RunningTasksList.svelte';
	import { phoneLayout } from '$lib/components/chat/phone/phone-layout.svelte';
	import NotificationDock from '$lib/components/NotificationDock.svelte';
	import FeaturePanelHost from './FeaturePanelHost.svelte';
	import NoProjectPill from './NoProjectPill.svelte';
	import GitHeaderActions from '$lib/components/git/GitHeaderActions.svelte';
	import { draftSetupPending, workerGitTargetFromKey, workerGitTargetKey } from './worker-git-target';
	import { loadWorkerWorktrees, workerWorktrees } from '$lib/stores/session/draft-checkout';
	import { forgeSignedIn, shouldShowHeaderGitActions } from './git-header-visibility';
	import { chatHeaderTitle, NEW_CHAT_LABEL } from './chat-empty-state';
	import { warmHighlighter } from '$lib/utils/shiki';
	import {
		gitPollIntervalMs,
		shouldExecuteGitPollTick,
		shouldPollDiffStats,
		shouldRunGitPoll
	} from './git-poll-cadence';

	// ── Lazy feature surfaces ────────────────────────────────────────────────
	// Every secondary surface (Settings, Project, Files, Notes, Automations,
	// Stats, Docs, Build, the live-browser panel and the git modals) is behind a
	// dynamic import so it gets its own Rollup chunk instead of riding in the
	// primary route bundle. The CHAT surface is intentionally NOT lazy — a
	// spinner on the core interaction would be a regression. See
	// `deck/lazy/panels.ts` for the registry and the prefetch entry points.
	import LazyPanel from '$lib/components/deck/lazy/LazyPanel.svelte';
	import { terminals } from '$lib/stores/terminals.svelte';
	import { terminalAccess } from '$lib/terminal/gating';
	import type { TerminalToggle } from '$lib/components/chat/composer-shell';
	import { htmlArtifactPanel } from '$lib/stores/html-artifact-panel.svelte';
	import HtmlArtifactPanel from '$lib/components/chat/HtmlArtifactPanel.svelte';
	import { preloadWhenIdle, runWhenIdle } from '$lib/components/deck/lazy/lazy-component';
	import {
		featurePanelKeyForView,
		panelForKey,
		IDLE_PRELOAD_ORDER,
		BrowserSidePanel,
		ChangedFilesPanelLazy,
		TerminalSidePanel,
		type FeaturePanelKey
	} from '$lib/components/deck/lazy/panels';

	interface Props {
		onOpenSession?: (sessionId: string) => void;
		/**
		 * Replaces the bar with the shell's own header. The mobile app
		 * uses this for its one-bar AppTopBar; the web UI leaves it unset.
		 */
		header?: Snippet<[MainPanelHeaderContext]>;
		/** The page on screen titles itself and the rail is its only chrome. */
		hideTopBar?: boolean;
		/** Desktop shell: sidebar state + toggle, surfaced in the top bar. */
		sidebarCollapsed?: boolean;
		onToggleSidebar?: () => void;
		/** Shell-owned full-screen navigation overlay (not a sidebar preference). */
		navigationOverlayOpen?: boolean;
	}

	let {
		onOpenSession,
		header,
		hideTopBar = false,
		sidebarCollapsed = false,
		navigationOverlayOpen,
		onToggleSidebar
	}: Props = $props();

	// Shared behaviour switches read the build's platform (see platform.svelte.ts).
	const isMobile = $derived(platform.isMobile);
	// The web shell overlays panels at narrow widths too, independently of
	// native-mobile platform identity. Match SessionSidePanel's CSS breakpoint.
	const narrowPanel = new MediaQuery('(max-width: 700px)');
	const panelOverlay = $derived(isMobile || narrowPanel.current);


	// Feature pages that provide their own header.
	// These don't need the generic PageHeader
	const embeddedViews = new Set([
		'board', 'build',
		'profile', 'project', 'settings',
		'file-browser', 'plugins', 'mcp', 'notes', 'hooks', 'automations', 'prs', 'stats', 'docs', 'terminal'
	]);

	// The Agents page renders the `build` view and its `profile` deep links
	// ("Configure agents →"). Plugins, MCP servers and hooks live in Settings:
	// openFeaturePage already lands those on the settings view, and one
	// restored from storage opens the matching Settings page.
	const settingsItemId = $derived(
		$activeView?.type === 'settings'
			? $activeView.itemId
			: settingsTargetForView($activeView?.type, $activeView?.itemId)
	);
	const isBuildView = $derived($activeView?.type === 'build' || $activeView?.type === 'profile');
	// One-shot deep-link target (agent id) to open in its editor.
	const buildRequestedItemId = $derived($activeView?.itemId ?? undefined);

	// =========================================================================
	// Feature-panel keep-alive (R14)
	// =========================================================================
	// The panels used to be `{#if}` branches: leaving Build/Notes unmounted them,
	// and coming back remounted + refetched everything behind a spinner. We now
	// keep the current panel plus the most recently visited one mounted (hidden
	// with `display:none` + `inert`), so a chat → Build → chat → Build round trip
	// renders instantly from live component state instead of re-running mount
	// loads. Capped at two so we never accumulate every surface in memory.
	const KEEP_ALIVE_LIMIT = 2;
	const featureKey = $derived<FeaturePanelKey | null>(
		isBuildView ? 'build' : featurePanelKeyForView($activeView?.type)
	);
	/** True when the chat surface (not a feature panel) owns the canvas. */
	const showChatSurface = $derived(featureKey === null);
	let mountedPanels = $state<FeaturePanelKey[]>([]);

	$effect(() => {
		const key = featureKey;
		if (!key) return;
		untrack(() => {
			if (mountedPanels[0] === key) return;
			mountedPanels = [key, ...mountedPanels.filter((k) => k !== key)].slice(0, KEEP_ALIVE_LIMIT);
		});
	});

	/**
	 * Grammars worth warming ahead of time. Shiki is dynamically imported now
	 * (R6), and a *settled* transcript renders each code block once — so a
	 * grammar that arrives after that render leaves the block plain until
	 * something re-renders it. Warming the languages an agent transcript
	 * actually contains closes that window; the rest (rust/go/sql/svelte/html/
	 * css) still load on demand. This is ~45 kB gzipped fetched at idle, against
	 * the ~180 kB gzipped of grammars that used to sit in the entry chunk.
	 */
	const WARM_LANGS = [
		'typescript',
		'javascript',
		'python',
		'bash',
		'json',
		'diff',
		'markdown',
		'yaml'
	];

	// Warm the secondary chunks once the app is idle, so the first visit to a
	// panel is already a cache hit and LazyPanel renders it in the same frame.
	$effect(() => {
		const cancelPreload = preloadWhenIdle(IDLE_PRELOAD_ORDER);
		const cancelShiki = runWhenIdle(() => warmHighlighter(WARM_LANGS));
		return () => {
			cancelPreload();
			cancelShiki();
		};
	});

	// Get the active session state (if the conversation panel is open)
	const activeTab = $derived(
		$activeView?.type === 'session' ? $activeSession : null
	);
	const sessionBrowser = $derived(browserPanel.forSession(activeTab?.sessionId ?? null));


	// Header title. For a chat, a session BOUND to an id always shows its own
	// title — including when it currently has zero messages (just cleared, or
	// mid-load). Previously an open, titled session with no messages fell through
	// to "New Chat", which read as "clearing deleted my session" (see #558 +
	// chat-empty-state.ts). Only a genuinely unbound, empty chat shows "New Chat".
	// ChatView reports whether the open mirrored chat still waits for its first sync.
	let chatMirrorSyncPending = $state(false);
	const headerTitle = $derived.by(() => {
		if (!$activeView) return '';
		if ($activeView.type === 'session') {
			return chatHeaderTitle({
				sessionId: activeTab?.sessionId ?? null,
				title: activeTab?.title,
				messageCount: activeTab?.messages.length ?? 0,
				// A deep-linked chat can finish its history before /live names it.
				// A mirrored chat's first sync is part of its open, as in ChatView's
				// hero, so the two always show the same title (#812).
				loading: !!(
					activeTab?.isRestoringSession ||
					activeTab?.isLoadingSession ||
					// A load released without history (#913) still names the chat as loading.
					(activeTab?.historyStall && !activeTab?.messages.length) ||
					(activeTab?.sessionId && $pendingDeepLink === activeTab.sessionId) ||
					(activeTab?.sessionId && chatMirrorSyncPending)
				),
				listTitle: activeSessionRow?.title
			});
		}
		return VIEW_TITLES[$activeView.type] || '';
	});

	// Project name for header context
	const headerProjectName = $derived(
		activeTab ? $projects.find(p => p.id === activeTab.project)?.name : undefined
	);

	// Breadcrumbs for the desktop top bar: `project › session title` in a chat,
	// just the section name everywhere else. The project crumb returns to the
	// sessions board.
	// The empty New Chat has no crumbs: the greeting is all the page says.
	const onEmptyNewChat = $derived(
		$activeView?.type === 'session' && !activeTab?.sessionId && !activeTab?.messages.length
	);
	// The bar draws its rule only once the chat has a title of its own: an empty
	// or still-unnamed chat has nothing for the line to sit under.
	const topBarRule = $derived(
		$activeView?.type !== 'session' || (!onEmptyNewChat && headerTitle !== NEW_CHAT_LABEL)
	);
	const crumbProject = $derived(
		$activeView?.type === 'session' && !onEmptyNewChat ? (headerProjectName || 'Chats') : null
	);
	const crumbTitle = $derived.by(() => {
		const type = $activeView?.type;
		if (!type) return 'Chats';
		if (onEmptyNewChat) return '';
		if (type === 'session') return headerTitle;
		if (type === 'board') return 'Chats';
		if (isBuildView) return 'Agents';
		if (type === 'settings' || type === 'plugins' || type === 'mcp' || type === 'hooks') return 'Settings';
		return VIEW_TITLES[type] || '';
	});

	// Worktree branch for the GitHeaderActions context (passed through to its
	// branch display). The read-only project/worktree context badge that used to
	// live in the PageHeader now renders in the ContextPillBar above the input.
	const activeWorktreeBranch = $derived.by(() => {
		if (!activeTab) return undefined;
		if (!(activeTab.worktreeId || activeTab.worktreeBranch)) return undefined;
		return activeTab.selectedWorktreeBranch || activeTab.worktreeBranch || undefined;
	});

	// =========================================================================
	// Git modal state (retained: branch creation, init repo, diff review)
	// =========================================================================


	// Visibility is scoped, so switching sessions cannot show another checkout's diff.
	function openDiffPanel() {
		sidePanel.open(panelScope, 'changes');
		git.refreshChangedFiles();
	}
	// A Changes panel left open in a chat later known to be a subagent's closes.
	$effect(() => {
		if (activeIsSubagent && activeSidePanel.active === 'changes') untrack(() => sidePanel.close(panelScope));
	});
	function closeSidePanel() {
		if (activeSidePanel.active === 'browser') browserPanel.closePanel(activeTab?.sessionId ?? null);
		else sidePanel.close(panelScope);
	}

	// PR lifecycle for the active session's branch. Fetched by the git store's
	// session-scoped /git/pr-state call and refreshed after every PR-relevant
	// event (streaming end, pull, commit-with-PR, Create PR, Finish, Ship It,
	// cross-device branch_changed WS nudge). The old local checkPullRequests()
	// went stale whenever a PR was created/merged without a branch change —
	// this derivation can't.
	const openPrForBranch = $derived($gitPrState?.open_pr ?? null);

	// Load Git for the active session on its owning worker.
	// Extract the project and worktree strings OUTSIDE the effect to avoid tracking the entire
	// activeTab object, which changes on every streaming poll and would re-trigger load needlessly.
	// A legacy worktree draft still needs its local project ID. Existing
	// sessions and canonical drafts use the portable identity, not a previous
	// owner's legacy project alias (which may not exist on this worker).
	const activeProject = $derived(!activeTab?.sessionId && activeTab?.worktreeId
		? activeTab.project || activeTab.projectV2Id || null
		: activeTab?.projectV2Id || activeTab?.project || null);
	const activeSessionId = $derived(activeTab?.sessionId ?? null);
	$effect(() => {
		const id = activeSessionId;
		const owner = activeSessionRow?.device_name ?? (id === $activeSession.sessionId ? $activeSession.ownerDeviceName : null);
		const peer = workerDisplayName(owner, 'Remote worker');
		const host = selfWorkerName($workerInstalls);
		untrack(() => computerUse.selectSession(id, peer, host));
	});
	onDestroy(() => computerUse.selectSession(null));
	// Review line comments go only to the chat that owns the Changes panel.
	const askAgentReason = $derived(askAgentUnavailableReason(activeSessionId, $activeSession.sessionId));
	function sendReviewComment(prompt: string, comment: string): Promise<boolean> {
		// Re-check at send time: the tab or live session may have changed since render.
		if (askAgentUnavailableReason(activeSessionId, get(activeSession).sessionId)) return Promise.resolve(false);
		return activeSession.sendMessage(prompt, { ownerWords: comment });
	}
	const activeSessionRow = $derived($sessions.find((s) => s.id === activeSessionId));
	// A subagent's own chat (Task/Swarm child) is read and message only: no Git
	// controls and no Vault UI (its requests show in its main chat).
	const activeIsSubagent = $derived(!!activeSessionId && $subagentChats.has(activeSessionId));
	// Follow-up buttons in the Git panel's outcome ("Pull first", "Stash & pull",
	// "Resolve with agent") stay on screen while their availability changes, so
	// their disabled reasons are kept current here rather than fixed at render.
	let conflictSessionId = $state<string | null>(null);
	const gitFollowUpReason = $derived($gitControlsStreaming ? 'Available when the current reply finishes.' : null);
	function resolveAgentReasonFor(sessionId: string | null): string | null {
		return resolveWithAgentReason({
			panelSessionId: sessionId,
			liveSessionId: get(activeSession).sessionId,
			isSubagent: activeIsSubagent,
			streaming: gitControlsStreaming.current
		});
	}
	const resolveAgentReason = $derived(resolveWithAgentReason({
		panelSessionId: conflictSessionId,
		liveSessionId: $activeSession.sessionId,
		isSubagent: activeIsSubagent,
		streaming: $gitControlsStreaming
	}));
	$effect(() => {
		const followUp = gitFollowUpReason;
		const agent = resolveAgentReason;
		untrack(() => {
			gitOperations.setAction('pull-first', { disabledReason: followUp });
			gitOperations.setAction('stash-pull', { disabledReason: followUp });
			gitOperations.setAction(RESOLVE_AGENT_ACTION, { disabledReason: agent });
		});
	});
	// Adoption refreshes the session list, not the tab's initial snapshot.
	const activeWorktreeDeleted = $derived(activeSessionRow?.worktree_deleted ?? activeTab?.worktreeDeleted ?? false);
	// Keyed by value so the Git load effect below re-runs only when the
	// target really changes (see worker-git-target.ts).
	const selectedWorkerTargetKey = $derived(workerGitTargetKey(activeTab, $workerWorktrees));
	// Which worktrees its worker has decides where a draft with Worktree on runs.
	const draftPlaceKey = $derived(activeTab && !activeTab.sessionId && activeTab.worktreeIntent === 'worktree'
		? JSON.stringify([activeTab.project, activeTab.projectV2Id, activeTab.deviceIntent?.id]) : null);
	$effect(() => {
		if (draftPlaceKey) untrack(() => { void loadWorkerWorktrees($activeSession); });
	});
	const selectedWorkerTarget = $derived(workerGitTargetFromKey(selectedWorkerTargetKey));
	const workerSetupPending = $derived(!!$newChatSetupNeed);
	// A sent draft whose project is being set up, or whose chat is being created,
	// runs on a checkout that does not exist yet: the worker's main checkout is
	// not its state (#1342).
	const setupHeld = $derived(draftSetupPending({
		sessionId: activeTab?.sessionId,
		setupNeeded: workerSetupPending,
		setupRunning: $newChatSetup.phase === 'running'
	}));
	const draftWorktreeCreating = $derived(!activeTab?.sessionId && $activeSession.isCreatingWorktree);
	const activeWorktreeId = $derived(
		!selectedWorkerTarget && (activeTab?.worktreeId || activeTab?.worktreeBranch) && !activeWorktreeDeleted
			? (activeTab.worktreeId ?? null)
			: null
	);
	const panelScope = $derived(activeTab?.sessionId ? sessionPanelKey(activeTab.sessionId)
		: activeProject ? `draft:${JSON.stringify([activeProject, selectedWorkerTarget, activeWorktreeId])}` : null);
	const activeSidePanel = $derived(sidePanel.forScope(panelScope));
	/** The panel beside the chat. Changes needs a repository to compare. */
	const shownPanel = $derived(activeSidePanel.active && !(activeSidePanel.active === 'changes' && !activeWorktreeId && !activeWorktreeBranch && !$git.error && $git.hydrated && ($gitStatus?.is_git_repo === false || !!$gitStatus?.enclosing_repository_root))
		? activeSidePanel.active : null);
	// Its edge slides in and out, and the chat reflows once, as it starts. Only
	// opening and closing in the chat on screen move: a chat switch, a full-width
	// panel and the phone show the end state at once.
	let contentEl = $state<HTMLDivElement>();
	let panelWas: { scope: string | null; open: boolean; full: boolean } | null = null;
	$effect.pre(() => {
		const now = { scope: panelScope, open: !!shownPanel, full: panelOverlay || activeSidePanel.expanded };
		untrack(() => {
			const was = panelWas;
			panelWas = now;
			if (!was || (was.scope === now.scope && was.open === now.open)) return;
			const spot = was.scope === now.scope && !was.full && !now.full && contentEl ? panelSpot(contentEl) : null;
			void tick().then(() => { if (contentEl) slidePanel(contentEl, spot); });
		});
	});
	const activeArtifact = $derived(htmlArtifactPanel.forSession(activeTab?.sessionId));

	// The composer's Terminal toggle (#1945). The worker's probe is the only
	// gate: a viewer it refuses never sees the button.
	const terminalSessionId = $derived($activeView?.type === 'session' ? activeTab?.sessionId ?? null : null);
	$effect(() => {
		const sid = terminalSessionId;
		untrack(() => {
			if (sid) void terminals.ensureProbe(sid);
			else void terminals.ensureCapability();
		});
	});
	const terminalToggle = $derived.by((): TerminalToggle | undefined => {
		const sid = terminalSessionId;
		if (!sid) return undefined;
		const probe = terminals.probeFor(sid);
		const access = terminalAccess(probe.status === 'idle' || probe.status === 'loading' ? terminals.capability : probe);
		if (access.kind === 'hidden') return undefined;
		return {
			open: activeSidePanel.active === 'terminal',
			disabledReason: access.kind === 'disabled' ? access.reason : null,
			toggle: () => terminals.toggle(sid),
			preload: () => void TerminalSidePanel.preload(),
		};
	});
	/** The chat column's width: the notification dock centres on it, not on the side panel. */
	let chatColumnWidth = $state(0);
	// Session-scoped Git requests are executed by the owning worker.
	const activeIsRemote = $derived(
		activeSessionRow?.is_remote ?? false
	);

	// The PR / merge request actions need the account for THIS checkout's
	// forge. GitHub's side is the store's hysteresis-guarded flag; GitLab's is
	// a saved-token check, which does not blip, so it is used as is.
	const forgeAuthenticated = $derived(
		forgeSignedIn($gitPrState?.provider, { github: $githubSignedIn, gitlab: $gitlabAuthenticated })
	);
	const activeGithubAvailable = $derived(selectedWorkerTarget ? false : activeIsRemote
		? $gitPrState?.has_github === true
		: forgeSignedIn($gitPrState?.provider, { github: $githubFeaturesAvailable, gitlab: $gitlabAuthenticated }));

	// GitHub auth verdicts feed the git store's hysteresis guard rather than
	// gating the UI directly: `gh auth status` is a subprocess that transiently
	// fails under load, and a single blip used to blank the whole git surface
	// for up to two minutes (G10c). The store only believes a `false` after two
	// consecutive failures ≥60s apart. Only GitHub's own verdict goes in: a
	// GitLab sign-in must not hold the GitHub flag up for a GitHub checkout.
	$effect(() => {
		git.setGithubAuth($githubSignedIn);
	});

	// A parked turn is not streaming, but its Monitor/Task can still own the
	// checkout. Terminal tasks may remain visible; only running ones block.
	const gitCheckoutBusy = $derived($gitControlsStreaming || !!$activeSession.turnParked ||
		$activeSession.activeTasks.some((task) => task.status === 'running'));

	// Longest the PR lookup waits for the transcript of the chat being opened.
	const GIT_OPEN_GATE_MAX_MS = 2000;

	// Debounce rapid project changes (e.g., clicking through chats quickly)
	// to prevent cascading git loads that break commit/branch buttons.
	let _projectDebounceTimer: ReturnType<typeof setTimeout> | null = null;
	$effect(() => {
		const project = activeProject;
		const worktreeId = activeWorktreeId;
		const isRemote = activeIsRemote;
		const workerTarget = selectedWorkerTarget;
		const subagent = activeIsSubagent;
		const setupPending = setupHeld || draftWorktreeCreating;
		// Track session ID so the effect re-fires on every tab switch,
		// even when two sessions share the same project/worktree.
		// This ensures git state is always fresh after a session change.
		const sessionId = activeSessionId ?? undefined;

		if (_projectDebounceTimer) {
			clearTimeout(_projectDebounceTimer);
			_projectDebounceTimer = null;
		}

		// NOTE: no `githubAuthenticated` term. Local git (status, branches,
		// commit, diff) needs a local checkout and nothing else; requiring GitHub
		// auth here is what made a `gh` blip call clearRepository() and hide the
		// UI. GitHub-backed actions consult `githubFeaturesAvailable` instead.
		// A subagent's chat has no Git surface, so it loads nothing (the server
		// refuses session Git for it).
		// A new chat on a worker still waiting for this project has no checkout:
		// asking would answer 409 and contradict the setup banner.
		if (project && !subagent && !setupPending) {
			git.setWorkerTarget(workerTarget);
			git.setRemoteSession(sessionId, isRemote);
			// IMMEDIATE: restore cached state so UI updates within the same frame.
			// sessionId scopes v2 branch sessions to their own checkout — without it
			// a branch session with no legacy worktree row would poll the base checkout.
			// The branch hint resolves the checkout identity in the same frame, so a
			// FIRST visit to a sibling session on a known checkout is instant too.
			const mode = worktreeId ? 'worktree' : 'project';
			git.restoreCacheImmediate(project, worktreeId, mode, sessionId, activeWorktreeBranch ?? null);

			// DEBOUNCED: network fetch for fresh data
			_projectDebounceTimer = setTimeout(() => {
				_projectDebounceTimer = null;
				// An existing chat's transcript comes first: the PR lookup (and the
				// remote fetch after it) waits until the transcript has loaded, or
				// the user has moved on, or GIT_OPEN_GATE_MAX_MS has passed.
				// No remote fetch for a load that starts or ends while a turn runs:
				// the owner refuses it with 409 then (a new chat's first load runs
				// as its first reply starts, #803). Read-only status still refreshes;
				// only the optional fetch of remote refs waits for an idle checkout.
				// Read live: streaming, a parked turn, or running background work
				// blocks it. A reply and its work that already ended do not, so the
				// deferral never waits for an idle transition that already passed.
				const options: GitLoadOptions = {
					fetchBlocked: () => gitCheckoutBusy,
					...(sessionId && deferGitOnOpen()
						? { afterCriticalPath: whenTranscriptSettled(activeSession, sessionId, GIT_OPEN_GATE_MAX_MS) }
						: {})
				};
				if (worktreeId) {
					git.loadForWorktree(project, worktreeId, false, sessionId, options);
				} else {
					git.loadRepository(project, false, sessionId, options);
				}
			}, 150);
		} else {
			git.clearRepository();
		}

		return () => {
			if (_projectDebounceTimer) {
				clearTimeout(_projectDebounceTimer);
				_projectDebounceTimer = null;
			}
		};
	});

	// =========================================================================
	// Adaptive git polling
	// =========================================================================
	// Frontend-driven polling scoped to the active tab only. The cadence rules
	// live in ./git-poll-cadence.ts so they can be unit-tested:
	// - 2s while the agent is streaming OR just after a user git action
	// - 30s idle fallback (was 5s: the backend status cache TTL is 2s, so every
	//   idle tick was a guaranteed miss → a full pygit2 worktree scan; F3)
	// - diff stats at most once a minute while idle (G8: the old gate compared
	//   against the tick interval itself, so it fired every tick)
	// - paused entirely when the tab is hidden OR the git UI is off screen

	let _gitPollTimer: ReturnType<typeof setTimeout> | null = null;
	let _gitPollRunning = false;
	let _gitLastActivity = 0; // timestamp of last streaming event / user git action

	let _lastIdleDiffStatsPoll = 0;

	/**
	 * The git UI is on screen for this session. Polling status for a surface
	 * nobody can see is pure idle churn — the panel refreshes on return.
	 */
	// Deliberately NOT gated on GitHub auth (see the repo-load effect): the poll
	// feeds the LOCAL git status, which works without `gh`.
	const headerGitInput = $derived({
		viewType: $activeView?.type,
		hasProject: !!activeProject,
		githubAuthenticated: forgeAuthenticated,
		githubAvailable: activeGithubAvailable,
		worktreeDeleted: activeWorktreeDeleted,
		isRemote: activeIsRemote,
		sessionMode: activeTab?.mode,
		isSubagent: activeIsSubagent,
		// Hidden while the project is set up; greyed in place while the chat is created.
		workerSetupPending: setupHeld
	});
	const gitUiVisible = $derived(!!activeTab && shouldShowHeaderGitActions(headerGitInput));

	// The desktop chat has no bar: see chat-frame.svelte.ts. The phone width, and
	// pages that still want one, keep theirs.
	const framed = $derived(!header && !phoneLayout.active && showChatSurface);
	/** Height of the desktop window's header bar over the chat; 0 in a browser and in fullscreen. */
	let headerBar = $state(0);
	let titleInView = $state(false);
	let transcriptScrolled = $state(false);
	const corner = $derived(cornerGeometry({ width: chatColumnWidth, bar: headerBar,
		git: !!activeProject && !activeIsSubagent && $gitStatus?.is_git_repo !== false }));
	const place = $derived<ChatPlace>({
		sessionId: activeSessionId,
		title: headerTitle,
		// Another worker's project may not be one of this worker's own.
		project: headerProjectName ?? activeSessionRow?.project_name ?? null,
		branch: activeWorktreeBranch ?? (gitUiVisible ? $gitStatus?.current_branch ?? null : null),
		worker: activeIsRemote ? workerDisplayName(activeSessionRow?.device_name ?? $activeSession.ownerDeviceName, 'another worker') : null
	});
	const frame: ChatFrame = {
		get active() { return framed; },
		get place() { return place; },
		get topRoom() { return corner.topRoom; },
		get cornerRoom() { return corner.cornerRoom; },
		get tight() { return corner.tight; },
		get titleInView() { return titleInView; },
		set titleInView(value) { titleInView = value; },
		get scrolled() { return transcriptScrolled; },
		set scrolled(value) { transcriptScrolled = value; }
	};
	setContext(CHAT_FRAME, frame);

	function gitPollNow() {
		// Skip polling while a commit/push/PR/pull operation is in progress
		// (those make their own calls and would saturate the 6-connection pool),
		// or once the worktree 404'd.
		if (!shouldExecuteGitPollTick({
			operationInProgress: git.operationInProgress,
			worktreeGone: git.worktreeGone
		})) return;

		const now = Date.now();
		git.refreshStatus();
		if ($gitStatus?.is_git_repo && !$gitStatus.enclosing_repository_root && shouldPollDiffStats(now, _gitLastActivity, _lastIdleDiffStatsPoll)) {
			git.refreshDiffStats();
			_lastIdleDiffStatsPoll = now;
		}
	}

	const gitMenuOpen = $derived($openHeaderDropdown?.startsWith('git-') ?? false);

	function scheduleGitPoll() {
		if (_gitPollTimer) clearTimeout(_gitPollTimer);
		if (!_gitPollRunning || document.hidden) return;
		_gitPollTimer = setTimeout(() => {
			gitPollNow();
			scheduleGitPoll();
		}, gitPollIntervalMs(Date.now(), _gitLastActivity, gitMenuOpen));
	}

	function startGitPoll() {
		stopGitPoll();
		_gitPollRunning = true;
		// Don't reset _gitLastActivity — keep idle mode unless there's actual
		// git activity (streaming / a user action). This prevents session/tab
		// switches from spuriously triggering 30s of active polling.
		scheduleGitPoll();
	}

	function stopGitPoll() {
		if (_gitPollTimer) {
			clearTimeout(_gitPollTimer);
			_gitPollTimer = null;
		}
		_gitPollRunning = false;
	}

	/**
	 * A user git action (or the end of a turn) puts the poll back on the fast
	 * cadence for the activity window, so the header buttons settle promptly.
	 */
	function markGitActivity() {
		_gitLastActivity = Date.now();
		if (_gitPollRunning) scheduleGitPoll();
	}

	// Pause/resume git poll when tab visibility changes.
	function handleVisibilityChange() {
		if (document.hidden) {
			stopGitPoll();
		} else if (!_gitPollRunning && shouldRunGitPoll({ gitUiVisible, documentHidden: false })) {
			startGitPoll();
			gitPollNow(); // Immediate refresh on return
		}
	}

	// Main effect: start/stop adaptive poll when the git UI's visibility or
	// target changes. NOTE: activeSessionId deliberately excluded — session
	// switches within the same project shouldn't restart polling (worktreeId
	// covers tab-switch context).
	$effect(() => {
		const visible = gitUiVisible;
		void activeProject;
		void activeWorktreeId; // Track worktree changes for tab switches

		stopGitPoll();

		if (shouldRunGitPoll({ gitUiVisible: visible, documentHidden: document.hidden })) {
			startGitPoll();
		}

		document.addEventListener('visibilitychange', handleVisibilityChange);

		return () => {
			stopGitPoll();
			document.removeEventListener('visibilitychange', handleVisibilityChange);
		};
	});

	// Inspecting the dropdown needs fresh owner activity, even if THIS chat
	// is idle. Reschedule on open/close without tracking the whole git store.
	$effect(() => {
		const opened = gitMenuOpen;
		untrack(() => {
			if (!_gitPollRunning) return;
			if (opened) gitPollNow();
			scheduleGitPoll();
		});
	});

	// While Changes is open beside a chat at work, each finished step may have
	// written a file: read the list again, at most every two seconds. The end of
	// the work reads it once more, below.
	const CHANGES_READ_MS = 2_000;
	let changesRead: ReturnType<typeof setTimeout> | undefined;
	$effect(() => {
		void activeTab?.messages.length;
		if (activeSidePanel.active !== 'changes' || !gitCheckoutBusy) {
			clearTimeout(changesRead);
			changesRead = undefined;
			return;
		}
		changesRead ??= setTimeout(() => {
			changesRead = undefined;
			void git.refreshChangedFiles();
		}, CHANGES_READ_MS);
	});
	onDestroy(() => clearTimeout(changesRead));

	// Re-read owner status when the active chat's work ends. These fields also
	// clear on navigation, so this is only a refresh hint, not proof of an idle
	// checkout: the store releases deferred fetches only on a fresh idle verdict.
	let _wasGitBusy = false;
	$effect(() => {
		const busy = gitCheckoutBusy;
		if (busy) {
			_wasGitBusy = true;
		} else if (_wasGitBusy) {
			_wasGitBusy = false;
			if (activeProject) {
				untrack(() => {
					// forceRefresh() now covers PR state; a separate refreshPrState()
					// would just duplicate the request.
					git.forceRefresh();
					markGitActivity(); // Reset to active interval for post-streaming cool-down
				});
			}
		}
	});

	// =========================================================================
	// Git action handlers — execute real git / GitHub operations
	// =========================================================================
	// The mutating git buttons (Commit / Push / Pull / Create PR / Finish /
	// Ship It) run the operation directly against the git/GitHub API. Multi-step
	// chains (Commit's optional push/PR, and the server-driven Finish / Ship It)
	// report progress through the gitOperations store, which drives
	// GitProgressPopover and pauses the git poller while an op is in flight.
	//
	// Every handler accepts an options bag so the (upcoming) chevron dropdowns
	// can override the saved defaults; a plain click uses the gitActionPreferences
	// defaults. Guarding: no action fires while the session is streaming, while
	// another operation is running, or without an active project.

	// Upstream tracking state (drives quick-action guards / next-step fallbacks).
	const currentBranchForPrompt = $derived($branchStore.find(b => b.current));
	const needsPull = $derived((currentBranchForPrompt?.behind ?? 0) > 0);
	const isOnDefaultBranch = $derived(
		($gitStatus?.current_branch ?? null) === ($gitStatus?.default_branch ?? $githubRepoInfo?.default_branch ?? 'main')
	);

	// Git-action option-bag types are shared with GitHeaderActions /
	// GitActionOptionsDropdown via $lib/stores/derived/git-action-options.

	/** Whether git action buttons may fire (guards double-taps + in-flight ops). */
	function gitActionsBlocked(): boolean {
		return gitControlsStreaming.current || gitOperationRunning.current || !activeProject || !git.current.hydrated || !!git.current.error;
	}

	function errText(e: unknown): string {
		if (isApiError(e)) return e.detail || 'Something went wrong';
		const obj = e as { detail?: string; message?: string };
		return obj?.detail || obj?.message || 'Something went wrong';
	}

	/** A push rejection that means "your branch is behind — pull first". */
	function isNonFastForward(detail: string): boolean {
		const d = detail.toLowerCase();
		return d.includes('fast-forward') || d.includes('non-fast') ||
			d.includes('fetch first') || d.includes('rejected') || d.includes('behind');
	}

	function openPRUrl(url: string) {
		window.open(url, '_blank', 'noopener');
	}

	async function handleCommit(opts: CommitOptions = {}) {
		if (gitActionsBlocked()) return;
		markGitActivity(); // user git action → responsive poll cadence
		const target = git.captureTarget();
		const prefs = gitActionPreferences.current;
		const includeUnstaged = opts.includeUnstaged ?? prefs.includeUnstaged;
		const userMessage = opts.message?.trim();

		// Never push while behind, and never push to the default branch unless
		// the user explicitly chose it (#1659): a saved PR flow on the default
		// branch is refused here rather than silently downgraded to a push.
		// A PR that is only last known stops a same-branch PR step after the
		// push: opening one could duplicate it, or replace one that closed.
		const plan = resolveCommitPlan({
			requested: opts.nextStep ?? prefs.nextStep,
			isOnDefaultBranch,
			needsPull,
			newBranch: opts.newBranch,
			pushToDefaultBranch: opts.pushToDefaultBranch,
			prPending: git.lastKnownPrFor(target)
		});
		if (plan.blocked) {
			gitOperations.report('Commit', plan.blocked);
			notify(plan.blocked, { severity: 'warning' }); // bell history only
			return;
		}
		try {
			// The PR step checks the captured checkout's last-known PR again:
			// it can come back while the commit or the generation is pending.
			await runCommitChain({
				target,
				plan,
				userMessage,
				includeUnstaged,
				generationModel: opts.generationModel,
				isTargetActive: () => activeSessionId === (target.sessionId ?? null),
				openPr: openPRUrl
			});
		} catch (e) {
			gitOperations.failCurrent(errText(e));
		}
	}

	async function handlePush(opts: PushOptions = {}) {
		if (gitActionsBlocked()) return;
		const guardRetry = captureGitRetryGuard();
		markGitActivity(); // user git action → responsive poll cadence
		const force = opts.force ?? false;
		gitOperations.begin(force ? 'Force push' : 'Push', [{ id: 'push', label: force ? 'Force push to remote' : 'Push to remote' }]);
		gitOperations.setStep('push', 'running');
		try {
			await git.pushCommits(undefined, true, force);
			gitOperations.setStep('push', 'done');
			gitOperations.succeed(null, { hold: true });
			notify('Pushed to remote', { severity: 'success' });
		} catch (e) {
			const detail = errText(e);
			const behind = !force && isNonFastForward(detail);
			notify(detail, { severity: 'error' }); // bell history; the panel shows the outcome
			gitOperations.fail(detail, {
				stepId: 'push',
				actions: behind ? [gitFollowUp('pull-first', 'Pull first', guardRetry, () => { void handlePull(); })] : []
			});
		}
	}

	/** A follow-up button for a Git panel outcome, refused in place if the checkout changed. */
	function gitFollowUp(id: string, label: string, guardRetry: ReturnType<typeof captureGitRetryGuard>, run: () => void): GitOperationAction {
		return {
			id,
			label,
			primary: true,
			disabledReason: gitFollowUpReason,
			onClick: () => guardRetry(run, (reason) => gitOperations.setAction(id, { disabledReason: reason }))
		};
	}

	/** Hand a stopped pull's conflicts to the chat the sync ran in. */
	function resolvePullWithAgent(sessionId: string | null, prompt: string): () => Promise<void> {
		return createResolveWithAgent({
			// Re-checked at click time and again after the sender's restore /
			// reconnect wait: the chat, its live session or its stream may have
			// changed since the button was drawn.
			reason: () => resolveAgentReasonFor(sessionId),
			send: (text, options) => activeSession.sendMessage(text, { ...options, ownerWords: '' }),
			operations: gitOperations,
			onSent: () => openHeaderDropdown.update((cur) => (cur && cur.startsWith('git-') ? null : cur))
		}, prompt);
	}

	async function handlePull(opts: PullOptions = {}) {
		if (gitActionsBlocked()) return;
		const guardRetry = captureGitRetryGuard();
		markGitActivity(); // user git action → responsive poll cadence
		const prefs = gitActionPreferences.current;
		const strategy = opts.strategy ?? prefs.pullStrategy;
		const autoStash = opts.autoStash ?? prefs.autoStash;
		const target = git.captureTarget();
		const sessionId = activeSessionId;
		// The outcome stays in the Git panel: a stopped pull used to go only to
		// the notification bell, so pressing Sync looked like it did nothing.
		gitOperations.begin('Pull', [{ id: 'pull', label: autoStash ? 'Stash, pull and restore changes' : 'Pull from upstream' }]);
		gitOperations.setStep('pull', 'running');
		try {
			const res = await git.pull(strategy, autoStash, target);
			git.refreshPrState(true).catch(() => {});
			const notification = pullNotification(res);
			notify(notification.message, { severity: notification.severity });
			if (!res.success) {
				const conflicts = pullConflicts(res);
				if (!conflicts) {
					gitOperations.fail(notification.message, { stepId: 'pull' });
					return;
				}
				conflictSessionId = sessionId;
				const resolve = resolvePullWithAgent(sessionId, resolveConflictsPrompt({ target: res.target, branch: target.head, conflicts }));
				gitOperations.fail(notification.message, {
					stepId: 'pull',
					files: conflicts.length > 0 ? { label: 'Conflicting files', paths: conflicts } : null,
					actions: [{
						id: RESOLVE_AGENT_ACTION,
						label: 'Resolve with agent',
						primary: true,
						disabledReason: resolveAgentReasonFor(sessionId),
						onClick: () => { void resolve(); }
					}]
				});
				return;
			}
			const warned = notification.severity === 'warning';
			gitOperations.setStep('pull', warned ? 'warning' : 'done', { detail: notification.message });
			// A pull whose stashed changes did not come back stays until Dismiss;
			// a plain success stays until the panel closes.
			gitOperations.succeed(null, { pin: warned, hold: true });
		} catch (e) {
			// Dirty working tree without auto-stash → 409. Offer a stash retry
			// (mirrors the branch-checkout 409 → "Stash & switch" pattern).
			const dirty = !autoStash && isApiError(e) && e.status === 409;
			const detail = errText(e);
			notify(detail, { severity: 'error' }); // bell history; the panel shows the outcome
			gitOperations.fail(detail, {
				stepId: 'pull',
				actions: dirty ? [gitFollowUp('stash-pull', 'Stash & pull', guardRetry, () => { void handlePull({ strategy, autoStash: true }); })] : []
			});
		}
	}

	async function handleCreatePR(opts: CreatePROptions = {}) {
		if (gitActionsBlocked()) return;
		markGitActivity(); // user git action → responsive poll cadence
		const target = git.captureTarget();
		gitOperations.begin('Create PR', [
			{ id: 'push', label: 'Push to remote' },
			{ id: 'pr', label: 'Open pull request' }
		]);
		try {
			gitOperations.setStep('push', 'running');
			await git.pushCommits(undefined, true, false, target);
			gitOperations.setStep('push', 'done');

			gitOperations.setStep('pr', 'running');
			const prInfo = await createPrForTarget(opts, target);
			gitOperations.setStep('pr', 'done', { detail: `#${prInfo.number}` });

			if (activeSessionId === (target.sessionId ?? null)) git.refreshPrState(true).catch(() => {});
			gitOperations.succeed();
			const url = prInfo.url;
			notify(`Opened pull request #${prInfo.number}`, { severity: 'success', action: { label: 'View PR', onClick: () => openPRUrl(url) } });
		} catch (e) {
			gitOperations.failCurrent(errText(e));
		}
	}

	async function handleShipIt(opts: ShipItOptions = {}) {
		if (gitActionsBlocked()) return;
		if (selectedWorkerTarget) {
			const refusal = 'Create a session on the selected worker before shipping changes';
			gitOperations.report('Ship It', refusal);
			notify(refusal, { severity: 'error' }); // bell history only
			return;
		}
		markGitActivity(); // user git action → responsive poll cadence
		const projectId = activeProject!;
		const origin: OperationOrigin = { sessionId: activeSessionId, projectId };
		const prefs = gitActionPreferences.current;
		const mergeMethod = opts.mergeMethod ?? prefs.mergeMethod;
		const cleanup = opts.cleanup ?? prefs.cleanupAfterMerge;
		const includeUnstaged = opts.includeUnstaged ?? prefs.includeUnstaged;
		const base = opts.base ?? $gitStatus?.default_branch ?? $githubRepoInfo?.default_branch ?? undefined;
		try {
			const op = await gitOperations.runServer(
				projectId,
				'Ship It',
				() =>
					startShipOperation(projectId, {
						worktree_id: activeWorktreeId ?? undefined,
						session_id: activeSessionId ?? undefined,
						merge_method: mergeMethod,
						cleanup,
						include_unstaged: includeUnstaged,
						base_branch: base,
						draft: opts.draft ?? false,
						generation_model: opts.generationModel
					}),
				{ sessionId: origin.sessionId, kind: 'ship' }
			);
			onOperationDone(op, origin);
		} catch {
			// runServer already pinned the failure in the progress popover.
		}
	}

	/**
	 * Shared success handling for the server-driven Finish / Ship It operations.
	 * A terminal error is left pinned in the popover (no toast). On success:
	 * surface the PR link, refresh git/PR state, and — when the backend cleaned
	 * up the worktree — flag it deleted so git polling stops for the gone folder.
	 *
	 * Session-scoped effects (markWorktreeDeleted, git refresh) are gated on the
	 * user STILL viewing the originating session/project (`origin`, captured at
	 * start), so an op that resolves after a session switch can't mutate the
	 * wrong session's state. The success toast is always safe to show.
	 */
	function onOperationDone(op: GitOperation, origin: OperationOrigin) {
		const effects = computeOperationSideEffects(
			{
				status: op.status,
				worktreeDeleted: op.result?.worktree_deleted,
				prUrl: op.result?.pr_url,
				prNumber: op.result?.pr_number
			},
			origin,
			{ sessionId: activeSessionId, projectId: activeProject }
		);
		if (!effects) return;

		if (effects.markWorktreeDeleted) {
			// Flips activeWorktreeId → null so the header reloads project-mode git
			// state and the git store stops polling the removed worktree folder.
			activeSession.markWorktreeDeleted();
		}
		if (effects.refreshGit) {
			git.forceRefresh();
			markGitActivity();
		}
		if (effects.toast.prUrl) {
			const url = effects.toast.prUrl;
			notify(effects.toast.label, { severity: 'success', action: { label: 'View PR', onClick: () => openPRUrl(url) } });
		} else {
			notify('Operation complete', { severity: 'success' });
		}
	}
</script>

<!--
	Header actions are declared once and rendered where the window has room for
	them: the desktop chat's own corner, the bar at phone width, or the shell's
	`header` snippet (the mobile app's AppTopBar). The git cluster is one
	GitHeaderActions with its handlers. Chat export lives in the title's
	chat actions menu (SessionTitleMenu), not here.
-->

{#snippet headerActions()}
	<!-- A running session without a project: the pill opens the one-way
	     attach sheet (#371 step 4). It hides itself everywhere else. The
	     desktop shows it under the composer (ContextPillBar); only the phone,
	     whose composer has no context row, keeps it in the top bar. -->
	{#if $activeView?.type === 'session' && activeTab?.sessionId && (!!header || phoneLayout.active)}
		<NoProjectPill variant="compact" />
	{/if}
	{#if activeTab && gitUiVisible}
		<div class="git-actions-host">
			<GitHeaderActions
				sessionId={activeTab.sessionId}
				isStreaming={$gitControlsStreaming}
				error={$git.error}
				operationInProgress={$gitOperationRunning}
				isGitRepo={$gitStatus?.is_git_repo !== false}
				projectName={headerProjectName}
				worktreeBranch={activeWorktreeBranch}
				openPR={openPrForBranch}
				githubAvailable={activeGithubAvailable}
				onClickCommit={handleCommit}
				onClickCreatePR={handleCreatePR}
				onClickPush={handlePush}
				onClickPull={handlePull}
				onClickShipIt={handleShipIt}
				onOpenDiffReview={openDiffPanel}
				compact={!!header || phoneLayout.active}
			/>
		</div>
	{/if}
{/snippet}

<div class="main-panel" class:no-bar={!header && hideTopBar} class:narrow={!!header || phoneLayout.active}>
	{#if header}
		<!-- The mobile shell owns its header: one bar with these actions on its right. -->
		{@render header({
			title: headerTitle,
			isSessionView: $activeView?.type === 'session',
			embedded: $activeView ? embeddedViews.has($activeView.type) : false,
			headerActions,
			subagentChat: activeIsSubagent
		})}
	{:else if !hideTopBar && !framed}
		<!-- Phone width, and pages without a head of their own: one bar with the
		     sidebar toggle, the title and the action cluster. -->
		<StudioTopBar
			projectLabel={crumbProject}
			title={crumbTitle}
			sessionId={activeTab?.sessionId ?? null}
			newChat={onEmptyNewChat}
			{sidebarCollapsed}
			{onToggleSidebar}
			rule={topBarRule}
		>
			{#snippet actions()}
				{@render headerActions()}
			{/snippet}
		</StudioTopBar>
	{/if}

	<div class="main-content" class:framed bind:this={contentEl} style:--chat-top-room={framed ? `${corner.topRoom}px` : undefined}>
		<!-- The desktop window's header bar over the chat and what opens beside it: it
		     drags the window and holds nothing but the window's own buttons. Controls
		     start below it, so none is mistaken for closing the app. First, because
		     of two window regions the later one wins (app.css). -->
		{#if framed}<div class="edge-drag" aria-hidden="true" bind:clientHeight={headerBar}></div>{/if}
		<div class="main-surface" inert={!!activeSidePanel.active && (activeSidePanel.expanded || panelOverlay)} bind:clientWidth={chatColumnWidth}>
		<!--
			One mount site for the chat, whether it is the default landing (no
			saved view yet: a fresh chat) or an open chat view. Boot opens New Chat
			explicitly on a first visit; two sites remounted the composer then and
			lost text typed in the moment before (#811).
		-->
		{#if showChatSurface}
			<div class="chat-row">
				<div class="chat-browser-underlay">
				<ChatView
					{navigationOverlayOpen}
					onBrowserToggle={$activeView?.type === 'session' && activeTab?.sessionId
						? () => browserPanel.toggle(activeTab?.sessionId ?? null)
						: undefined}
					onBrowserPreload={() => BrowserSidePanel.preload()}
					browserOpen={sessionBrowser.open}
					terminal={terminalToggle}
					bind:mirrorSyncPending={chatMirrorSyncPending}
				/>
				</div>
				{#if framed}<ChatEdge {frame} titled={!onEmptyNewChat && !!headerTitle} />{/if}
			</div>
		{/if}
		{#if $activeView}
			<!--
				Feature panels are lazily imported AND kept alive: the active one plus
				the previous one stay mounted, the inactive one hidden. Revisiting a
				panel is then a same-frame render with no refetch (R14).
			-->
			{#each mountedPanels as key (key)}
				<div class="feature-panel" class:is-inactive={key !== featureKey} inert={key !== featureKey}>
					<FeaturePanelHost active={key === featureKey}>
					{#if key === 'build'}
						<LazyPanel
							handle={panelForKey('build')}
							props={{ requestedItemId: buildRequestedItemId }}
							label="Agents"
						/>
					{:else if key === 'project'}
						<LazyPanel handle={panelForKey('project')} label="Projects" />
					{:else if key === 'settings'}
						<LazyPanel handle={panelForKey('settings')} props={{ initialItemId: settingsItemId }} label="Settings" />
					{:else if key === 'file-browser'}
						<LazyPanel handle={panelForKey('file-browser')} label="Files" />
					{:else if key === 'notes'}
						<LazyPanel handle={panelForKey('notes')} props={{ initialItemId: $activeView?.type === 'notes' ? $activeView.itemId : null }} label="Notes" />
					{:else if key === 'automations'}
						<LazyPanel handle={panelForKey('automations')} label="Automations" />
					{:else if key === 'prs'}
						<LazyPanel handle={panelForKey('prs')} label="Pull requests" />
					{:else if key === 'stats'}
						<LazyPanel
							handle={panelForKey('stats')}
							props={{ onSessionClick: onOpenSession || (() => {}) }}
							label="Stats"
						/>
					{:else if key === 'docs'}
						<LazyPanel
							handle={panelForKey('docs')}
							props={{ mobile: isMobile, initialItemId: $activeView?.type === 'docs' ? $activeView.itemId : null }}
							label="Documentation"
						/>
					{:else if key === 'terminal'}
						<LazyPanel handle={panelForKey('terminal')} label="the terminal" />
					{/if}
					</FeaturePanelHost>
				</div>
			{/each}
		{/if}
		</div>
		{#if framed}
			<!-- Not in the chat's own column: its panel may be wider than that is
			     beside an open side view. -->
			<div class="chat-corner" inert={!!shownPanel && (activeSidePanel.expanded || panelOverlay)}
				style:right={`calc(100% - ${chatColumnWidth}px + 16px)`} style:--git-shift={`${Math.max(0, 432 - chatColumnWidth)}px`} style:--pill-room={corner.cornerRoom ? `${PILL_ROOM}px` : undefined}>
				{@render headerActions()}
			</div>
		{/if}
		{#if shownPanel}
			<!-- On the phone the panel is a Back step of the chat it covers: one per chat. -->
			{#key platform.isMobile ? panelScope : null}
			<SessionSidePanel active={shownPanel} expanded={activeSidePanel.expanded}
				width={browserPanel.current.width} mobile={panelOverlay} covered={platform.isMobile && navigationOverlayOpen}
				onClose={closeSidePanel}
				onResize={(width) => browserPanel.setWidth(width)}
				onExpand={() => sidePanel.setExpanded(panelScope, !activeSidePanel.expanded)}>
				{#snippet children(panelActions)}
				{#key `${panelScope}:${shownPanel}`}
					{#if shownPanel === 'computer' && activeTab?.sessionId}
						<ComputerUsePanel sessionId={activeTab.sessionId} {panelActions} />
					{:else if shownPanel === 'tasks' && activeTab?.sessionId}
						<div class="tasks-view"><RunningTasksList sessionId={activeTab.sessionId} variant="page" beside onClose={closeSidePanel} /></div>
					{:else if shownPanel === 'browser' && activeTab?.sessionId}
						<LazyPanel handle={BrowserSidePanel} props={{ sessionId: activeTab.sessionId, embedded: true, panelActions }} label="the live browser" fallbackActions={panelActions} />
					{:else if shownPanel === 'terminal' && activeTab?.sessionId}
						<LazyPanel handle={TerminalSidePanel} props={{ sessionId: activeTab.sessionId, panelActions, mobile: panelOverlay }} label="the terminal" fallbackActions={panelActions} />
					{:else if shownPanel === 'artifact' && activeTab?.sessionId && activeArtifact}
						<HtmlArtifactPanel href={activeArtifact.href} filename={activeArtifact.filename} sessionId={activeTab.sessionId} {panelActions} mobile={panelOverlay} />
					{:else if shownPanel === 'changes' && activeProject}
						<LazyPanel handle={ChangedFilesPanelLazy} label="changed files" fallbackActions={panelActions}
							props={{ projectId: activeProject, open: true, reviewMode: true, embedded: true,
								onClose: closeSidePanel, onViewDiff: () => {}, panelActions,
								onAskAgent: askAgentReason ? undefined : sendReviewComment,
								askAgentUnavailable: askAgentReason ?? undefined }} />
					{/if}
				{/key}
				{/snippet}
			</SessionSidePanel>
			{/key}
		{/if}
		<!-- Every notification draws here (#1823): under the header, centred on
		     the chat column (not the side panel), outside the inert surface. The
		     phone's home has its own dock: under it, this one would draw each
		     notice a second time, out of sight. -->
		{#if !navigationOverlayOpen}<NotificationDock span={chatColumnWidth} />{/if}
	</div>
</div>

<!-- Git modals (rendered outside main-panel for proper z-index stacking) -->
<style>
	.main-content { position: relative; display: flex; flex: 1; min-width: 0; min-height: 0; overflow: hidden; }
	/* Keep composer popovers below the sibling side-panel overlay. */
	.main-surface { isolation: isolate; display: flex; flex-direction: column; flex: 1; min-width: 0; min-height: 0; overflow: hidden; }
	.chat-browser-underlay { display: flex; flex: 1; min-width: 0; min-height: 0; }
	.chat-browser-underlay > :global(.chat-view) { flex: 1; min-width: 0; }
	.main-panel {
		flex: 1;
		display: flex;
		flex-direction: column;
		height: 100%;
		min-height: 0;
		min-width: 0;
		overflow: hidden;
		background: var(--background);
	}

	/* The Git pill, over the chat's top right; in the desktop app under the window's
	   header bar, on one line with the small title and the project names. */
	.chat-corner { --pill-top: 14px; position: absolute; top: var(--pill-top); z-index: 15; -webkit-app-region: no-drag; app-region: no-drag; }
	.chat-corner:has(:global(.git-panel)) { z-index: 160; }
	:global(html.desktop:not(.desktop-fullscreen)) .chat-corner { --pill-top: calc(var(--desktop-overlay-top) + 4px); }
	.edge-drag { display: none; }
	:global(html.desktop:not(.desktop-fullscreen)) .edge-drag { display: block; position: absolute; inset: 0 0 auto; height: var(--desktop-overlay-top); pointer-events: none; -webkit-app-region: drag; app-region: drag; }
	/* A floating chat list lies over it but comes before it in the document (app.css). */
	:global(html.desktop .app-body:has(> .sidebar-slot.floating:not(.tucked))) .edge-drag { -webkit-app-region: no-drag; app-region: no-drag; }
	/* What lies on the chat's top edge keeps its line. */
	.main-content.framed { --dock-top: var(--chat-top-room); }
	.tasks-view { height: 100%; overflow-y: auto; }

	.git-actions-host {
		position: relative;
		display: flex;
		align-items: center;
	}

	/* Anchor the live browser overlay below the page header. */
	.chat-row {
		position: relative;
		display: flex;
		flex: 1;
		min-height: 0;
		min-width: 0;
		overflow: hidden;
	}

	.chat-row > :global(.chat-view) {
		flex: 1 1 0;
		min-width: 0;
	}

	.feature-panel {
		flex: 1;
		display: flex;
		flex-direction: column;
		height: 100%;
		min-height: 0;
		overflow: hidden;
	}

	/* A narrow page starts right under the header with a field or a button: the
	   docked voice island gets a line of its own above it. */
	.feature-panel { box-sizing: border-box; transition: padding-top var(--dur-move) var(--spring-move); }
	.narrow .main-content:has(> :global(.notification-dock .island)) .feature-panel { padding-top: 56px; }
	@media (prefers-reduced-motion: reduce) { .feature-panel { transition: none; } }

	/* Kept-alive but off-screen panel: no layout, no paint, not focusable. */
	.feature-panel.is-inactive {
		display: none;
	}

	/* Feature panels rendered as cards need to fill the space */
	.feature-panel :global(> *) {
		flex: 1;
		height: 100%;
	}
</style>
