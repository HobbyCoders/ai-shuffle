<script lang="ts">
	/**
	 * ContextPillBar - the quiet row of context controls under the chat
	 * composer box: agent · | · runner · repository · branch · worktree.
	 *
	 * New draft (no durable session ID yet): every chip is a selector, because the
	 * execution context (runner / repository / branch / worktree) has to be
	 * chosen before the first send. The runner and worktree chips come from
	 * ExecutionModeBar; the repository chip and the local-mode branch chip are
	 * rendered here and handed to it as its `between` snippet so the DOM order
	 * matches the visual order. GitHub auth gates the runner/branch/worktree
	 * controls, as before.
	 *
	 * Active chat: the same row, now describing the session's context. The
	 * agent chip stays a selector and the branch chip stays the checkout
	 * selector where it was available before; the runner chip opens the
	 * "Move this session" menu for both local and remote owners, where
	 * session-move.ts allows a move (else it names the worker read-only). A chat
	 * without a project shows "No project" after the runner, which opens the
	 * attach sheet (NoProjectPill; the phone keeps it in its top bar). A degraded
	 * session (queued work, no runner online) shows a read-only warning chip.
	 *
	 * `sheetMode` renders the same selectors as stacked rows inside the mobile
	 * controls sheet. The chip dropdowns open upward, over the box above them.
	 */
	import { onDestroy, untrack } from 'svelte';
	import ProfileSelector from './ProfileSelector.svelte';
	import WorkspaceFolderSelector from './WorkspaceFolderSelector.svelte';
	import RunsOnPicker from '$lib/components/layout/RunsOnPicker.svelte';
	import WorkspaceSelector from '$lib/components/layout/WorkspaceSelector.svelte';
	import BranchSelector from './BranchSelector.svelte';
	import ExecutionModeBar from '$lib/components/layout/ExecutionModeBar.svelte';
	import CreateBranchModal from '$lib/components/git/CreateBranchModal.svelte';
	import NoProjectPill from '$lib/components/layout/NoProjectPill.svelte';
	import ConfirmDialog from '$lib/components/ui/ConfirmDialog.svelte';
	import { composerIsGitRepo, computeContextBadge, shouldShowBranchPill, shouldShowEmptyStateBranchPill } from './contextPills';
	import { gitStateQuery, runnerBadgeMenuItems } from './runner-badge-menu';
	import type { RunnerBadgeMenuItem } from './runner-badge-menu';
	import WorkerStatusDot from '$lib/components/ui/WorkerStatusDot.svelte';
	import WorkerMenuList from '$lib/components/ui/WorkerMenuList.svelte';
	import { pendingHandoff, handoffActivitySince, moveBlocked, transcriptEnd, type TranscriptEnd } from './pending-handoff';
	import { beginHandoffPendingRead, handoffPending, recordHandoffPending } from '$lib/stores/handoff-pending';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, projects, sessions, appData } from '$lib/stores/app-data.svelte';
	// GitHub or GitLab: either one makes branch and PR controls usable.
	import { sourceControlAuthenticated as githubAuthenticated, isAuthenticated, isAdmin } from '$lib/stores/auth.svelte';
	import { canMoveSession } from './session-move';
	import { ownerAgent } from '$lib/stores/agent.svelte';
	import { git, gitStatus } from '$lib/stores/git.svelte';
	import { subagentChats } from '$lib/stores/subagent-chats';
	import { openHeaderDropdown, openDropdown, closeDropdown } from '$lib/stores/header-dropdowns';
	import { getClusterGitState } from '$lib/api/installs';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import { workerInstalls, refreshWorkerPresence, watchWorkerPresence, presenceOf } from '$lib/stores/worker-presence';
	import {
		adoptSession,
		moveSession,
		getQueuedMove,
		queueMove,
		cancelQueuedMove,
		type QueuedMoveBusy
	} from '$lib/api/sessions';
	import { notify } from '$lib/stores/notifications';
	import { menuHost } from '$lib/components/ui/menu-host';
	import { ChevronDown, FolderGit2, GitBranch, Lock, Monitor, MonitorOff, Check, Loader2, X } from 'lucide-svelte';
	import { checkoutEligibility, type EligibilityMap } from '$lib/components/layout/execution-mode-eligibility';

	interface Props {
		/** Render the selectors as stacked, full-width controls inside the mobile sheet. */
		sheetMode?: boolean;
		/** With `sheetMode`: a desktop's tiles. Their lists float, and "No project" is one of them. */
		floating?: boolean;
		/**
		 * The phone sheet's pages: the Agent and "Runs on" menus open inside
		 * these elements instead of under their rows (see menuHost).
		 */
		menuHosts?: { agent?: HTMLElement | null; runner?: HTMLElement | null; project?: HTMLElement | null };
	}

	let { sheetMode = false, floating = false, menuHosts }: Props = $props();
	/** The phone row's "Move to another worker" caption, read as the chip's description. */
	const uid = $props.id();
	const moveHintId = `${uid}-move-hint`;

	const projectName = $derived(
		$projects.find((p) => p.id === $activeSession.project)?.name ??
			$clusterProjects.find((p) => p.project_v2_id === $activeSession.projectV2Id)?.name ??
			null
	);

	// The sessions-board summary row for the active session — source of the
	// server-derived ownership/health fields (degraded, is_remote, device name +
	// online) the read-only context chips read.
	const sessionRow = $derived(
		$sessions.find((s) => s.id === $activeSession.sessionId) ?? null
	);

	// V2 Q7: the active session's server-derived degraded flag (queued work, no
	// runner online).
	const degraded = $derived(sessionRow?.degraded ?? false);

	// A persisted session can legitimately have no messages while it is being
	// restored, or before its first message is submitted. Its durable ID is the
	// distinction from a compose-time draft; message count alone would render
	// that session as a new execution-mode selector row.
	const isEmptyState = $derived($activeSession.sessionId == null);
	// The context badge/branch helpers historically use messageCount as their
	// "active chat" gate. Keep that gate true for a durable zero-message
	// session, while retaining zero for a genuine compose-time draft.
	const contextMessageCount = $derived(
		isEmptyState ? 0 : Math.max(1, $activeSession.messages.length)
	);

	// Only use a confirmed status for this composer; cache-miss placeholders
	// can still describe the project the user just left.
	const isGitRepo = $derived(composerIsGitRepo($git, $activeSession));
	const isWorktreeSession = $derived(!!($activeSession.worktreeId || $activeSession.worktreeBranch));
	// Auto naming starts before the session has a worktree ID or branch.
	const isWorktreeSelected = $derived(isWorktreeSession || $activeSession.isCreatingWorktree);

	// A subagent's own chat (Task/Swarm child) is read and message only: its
	// branch and runner show read-only, with no checkout or move controls.
	const isSubagentChat = $derived(!!$activeSession.sessionId && $subagentChats.has($activeSession.sessionId));

	// The runner chip opens the Move menu only where moving is allowed
	// (session-move.ts: saved, not a subagent's, owner viewing). Elsewhere
	// it names the worker read-only.
	const movable = $derived(
		canMoveSession({
			sessionId: $activeSession.sessionId,
			row: sessionRow,
			isSubagent: isSubagentChat,
			isAgentConversation: ownerAgent.isConversation($activeSession.sessionId),
			viewerAuthenticated: $isAuthenticated,
			viewerIsAdmin: $isAdmin
		})
	);

	// Interactive branch chip in an active chat. Remote / degraded sessions show
	// read-only context instead.
	const showBranch = $derived(
		shouldShowBranchPill({
			messageCount: contextMessageCount,
			project: $activeSession.project || null,
			githubAuthenticated: $githubAuthenticated,
			isRemote: sessionRow?.is_remote ?? $activeSession.isRemote ?? false,
			degraded,
			isSubagent: isSubagentChat
		})
	);

	// New-session screen: show the checkout-branch chip in LOCAL mode, where the
	// ExecutionModeBar has no branch picker of its own. In worktree mode that bar
	// owns branch selection (which branch to base the worktree on), so we don't
	// add a second branch control. See contextPills.shouldShowEmptyStateBranchPill.
	const showEmptyStateBranch = $derived(
		shouldShowEmptyStateBranchPill({
			messageCount: contextMessageCount,
			project: $activeSession.project || null,
			githubAuthenticated: $githubAuthenticated,
			worktreeIntent: $activeSession.worktreeIntent,
			// Reuse the git store's repo signal — a non-git project has no branches.
			isGitRepo
		})
	);

	// Read-only context (runner / degraded / unauthenticated branch) for an
	// active chat — see contextPills.computeContextBadge for the gating.
	const badge = $derived(
		computeContextBadge({
			messageCount: contextMessageCount,
			projectName,
			isWorktree: isWorktreeSession,
			selectedWorktreeBranch: $activeSession.selectedWorktreeBranch,
			worktreeBranch: $activeSession.worktreeBranch,
			githubAuthenticated: $githubAuthenticated,
			degraded,
			isRemote: sessionRow?.is_remote ?? $activeSession.isRemote ?? false,
			deviceName: sessionRow?.device_name ?? $activeSession.ownerDeviceName ?? null,
			deviceOnline: sessionRow?.device_online ?? false
		})
	);

	// Branch shown read-only in an active chat when the interactive chip is not
	// available: the worktree's branch, else the checkout's current branch.
	const readOnlyBranch = $derived.by(() => {
		if (badge?.branch) return badge.branch;
		if (isWorktreeSession) {
			// A cleaned-up worktree's git store holds the main repo: never its branch.
			return $activeSession.selectedWorktreeBranch || $activeSession.worktreeBranch
				|| ($activeSession.worktreeDeleted ? null : $gitStatus?.current_branch ?? null);
		}
		if ($activeSession.project) return $gitStatus?.current_branch ?? null;
		return null;
	});

	// A chevron means it can change and a lock means it cannot. A chat keeps its
	// checkout for life, so a worktree is always locked; only the main checkout's
	// branch can still be switched, and only where the interactive chip is offered.
	const branchChangeable = $derived(showBranch && !isWorktreeSelected);
	const CHECKOUT_FIXED = 'Checkout is fixed for this chat';
	const checkoutName = $derived(
		[
			readOnlyBranch ? `Branch ${readOnlyBranch}` : null,
			isWorktreeSelected ? 'in a worktree' : 'in the main checkout',
			'fixed for this chat'
		].filter(Boolean).join(', ')
	);

	let showCreateBranchModal = $state(false);

	const showRunnerMenu = $derived($openHeaderDropdown === 'runner');
	let runnerMenuRef = $state<HTMLDivElement | null>(null);
	/** The open move menu; it may sit in a host page outside runnerMenuRef. */
	let runnerDropdownRef = $state<HTMLDivElement | null>(null);
	// Live presence (shared store, refreshed while the menu is open), so a
	// worker that goes offline while the menu is open turns red and disabled.
	const runnerInstalls = $derived($workerInstalls ?? []);
	const selfName = $derived(selfWorkerName($workerInstalls));
	let runnerEligibility = $state<EligibilityMap>(null);
	let runnerMenuLoading = $state(false);
	let runnerMenuError = $state('');
	/**
	 * The move/continue in flight. It commits, pushes, fetches and syncs
	 * context, which can take a minute, so the runner chip shows it as busy.
	 */
	let runnerAction = $state<{ sessionId: string; label: string } | null>(null);
	const runnerActionPending = $derived(runnerAction !== null);
	/** Brief confirmation on the chip after a move/continue succeeded. */
	let runnerActionDone = $state<{ sessionId: string; label: string } | null>(null);
	let runnerDoneTimer: ReturnType<typeof setTimeout> | null = null;
	/** Why the last move/continue was refused, shown inside the reopened menu. */
	let runnerActionError = $state('');
	let pendingResume = $state<{ item: RunnerBadgeMenuItem; sessionId: string } | null>(null);
	/**
	 * A running or parked chat cannot move now (#1819). The menu then says what
	 * is running and offers "Move when this turn ends" instead of the move.
	 */
	let busyChoice = $state<{ item: RunnerBadgeMenuItem; sessionId: string; busy: QueuedMoveBusy } | null>(null);
	let runnerChecking = $state(false);
	/**
	 * A move queued from this chip, shown until the chat's own hand-off rows
	 * (from `seen` on) take over. `cancelled` hides a queued row the owning
	 * worker has not yet answered with its `cancelled` row.
	 */
	let ownerQueued = $state<{ sessionId: string; worker: string; seen: TranscriptEnd; afterQueued: boolean } | null>(null);
	let queueCancelled = $state<{ sessionId: string; seen: TranscriptEnd } | null>(null);

	/**
	 * A queued hand-off: the agent's HandOffSession (#1809) or the owner's
	 * "Move when this turn ends" (#1819). It runs on the owning worker when the
	 * turn ends, so the chip learns of it from the chat, and shows the same
	 * pending state as a move the owner started here.
	 */
	const handoff = $derived.by(() => {
		const sid = $activeSession.sessionId;
		const messages = $activeSession.messages;
		if (queueCancelled?.sessionId === sid && !handoffActivitySince(messages, queueCancelled.seen)) return null;
		const fromChat = pendingHandoff(messages, sessionRow ? { deviceId: sessionRow.owner_device_id, deviceName: sessionRow.device_name } : null, sid, sid ? $handoffPending[sid] : null);
		if (fromChat) return fromChat;
		if (ownerQueued?.sessionId === sid && !handoffActivitySince(messages, ownerQueued.seen)) {
			return { worker: ownerQueued.worker, phase: 'queued' as const, afterQueued: ownerQueued.afterQueued };
		}
		return null;
	});
	const MOVE_TITLE = 'Committing, pushing and syncing this session. This can take a minute.';
	const runnerBusy = $derived.by((): { label: string; title: string } | null => {
		if (runnerAction && runnerAction.sessionId === $activeSession.sessionId) {
			return { label: runnerAction.label, title: MOVE_TITLE };
		}
		if (!handoff) return null;
		return handoff.phase === 'moving'
			? { label: `Sending to ${handoff.worker}…`, title: MOVE_TITLE }
			: {
					label: handoff.afterQueued
						? `Moving to ${handoff.worker} after the queued messages`
						: `Moving to ${handoff.worker} after this turn`,
					title: `A move to ${handoff.worker} is queued. When this turn, the queued messages and background work end, the app moves this session there. Messages you send now are sent there after the move.`
				};
	});
	/** No second move while one is running or queued. */
	const runnerLocked = $derived(runnerActionPending || !!handoff);
	const canCancelQueued = $derived(handoff?.phase === 'queued' && !runnerActionPending);
	const runnerDone = $derived(
		!runnerBusy && runnerActionDone && runnerActionDone.sessionId === $activeSession.sessionId
			? runnerActionDone
			: null
	);

	const sessionHasProject = $derived(!!(sessionRow?.project_id || sessionRow?.project_v2_id));
	// The owner decides, as on the sidepanel row. instance_id is per worker and
	// can name a former worker, so it only counts on a row with no owner.
	const ownerWorkerId = $derived(sessionRow?.owner_device_id || sessionRow?.instance_id || null);
	const runnerMenu = $derived(
		runnerBadgeMenuItems({
			ownerId: ownerWorkerId,
			isRemote: sessionRow?.is_remote ?? $activeSession.isRemote ?? false,
			installs: runnerInstalls,
			eligibility: runnerEligibility,
			hasProject: sessionHasProject,
			isWorktree: isWorktreeSession,
			ownerName: sessionRow?.device_name ?? $activeSession.ownerDeviceName ?? null,
			ownerOnline: typeof sessionRow?.device_online === 'boolean' ? sessionRow.device_online : null
		})
	);

	// The read-only runner chip (a subagent's chat, or a chat with no board row
	// yet) names the owning worker. A remote owner shows its own presence:
	// live when the registry knows it, else the board row's flag, else unknown
	// (no dot). A local owner is this worker, always online.
	const readOnlyRemote = $derived(sessionRow ? !!sessionRow.is_remote : !!$activeSession.isRemote);
	const readOnlyOwner = $derived.by((): { name: string; online: boolean | null } | null => {
		if (!readOnlyRemote) return null;
		const name = sessionRow?.device_name ?? $activeSession.ownerDeviceName ?? null;
		// A name only stands in until the row says who owns the chat. Once it does,
		// a cached name could match a different worker that happens to share it.
		const live = presenceOf($workerInstalls, [ownerWorkerId], ownerWorkerId ? null : name);
		const fromRow = typeof sessionRow?.device_online === 'boolean' ? sessionRow.device_online : null;
		return { name: name || 'Another worker', online: live ?? fromRow };
	});
	const showsReadOnlyRunner = $derived(!isEmptyState && !badge?.degraded && !movable);

	// Keep presence fresh while it is on screen: the open move menu, or a
	// read-only chip for a remote owner.
	const watchPresence = $derived(showRunnerMenu || (showsReadOnlyRunner && readOnlyRemote));
	$effect(() => {
		if (!watchPresence) return;
		return watchWorkerPresence();
	});
	// The runner chip names this worker: load the list once, or it reads "Local" (#1498).
	$effect(() => {
		if (!$workerInstalls) void refreshWorkerPresence().catch(() => {});
	});

	// A later successful refresh lifts a failed load's error.
	$effect(() => {
		if ($workerInstalls) untrack(() => { runnerMenuError = ''; });
	});

	async function loadRunnerMenu() {
		runnerMenuLoading = true;
		runnerMenuError = '';
		const q = gitStateQuery({
			project_id: sessionRow?.project_id,
			project_v2_id: sessionRow?.project_v2_id
		});
		const gitStateReq = q
			? ('project_id' in q
					? getClusterGitState(q.project_id)
					: getClusterGitState(null, q.project_v2_id)
				).catch((e) => {
					console.warn('[ContextPillBar] Failed to load git state:', e);
					return null;
				})
			: Promise.resolve(null);
		try {
			await refreshWorkerPresence();
		} catch (e) {
			console.warn('[ContextPillBar] Failed to list runners:', e);
			runnerMenuError = 'Could not load workers. Try again.';
		}
		const gitState = await gitStateReq;
		runnerEligibility = checkoutEligibility(gitState);
		runnerMenuLoading = false;
	}

	function toggleRunnerMenu() {
		// The chip is disabled while a move runs or is queued; never start a second one.
		if (runnerLocked) return;
		runnerActionError = '';
		busyChoice = null;
		if (showRunnerMenu) {
			closeDropdown('runner');
			return;
		}
		openDropdown('runner');
		void loadRunnerMenu();
	}

	async function runMenuAction(item: RunnerBadgeMenuItem, confirmed = false) {
		if (!item.action || item.disabled || runnerLocked || runnerChecking) return;
		const sessionId = $activeSession.sessionId;
		if (!sessionId) return;
		if (!confirmed) {
			// A running or parked chat moves when its work ends, never mid-turn.
			runnerChecking = true;
			let busy: QueuedMoveBusy | null = null;
			try {
				const read = beginHandoffPendingRead();
				const state = await getQueuedMove(sessionId);
				busy = state.busy;
				if (state && 'pending' in state) recordHandoffPending(sessionId, state.pending ?? null, read);
			} catch {
				// An older owner cannot say: the move itself still refuses a busy chat.
			} finally {
				runnerChecking = false;
			}
			if (sessionId !== $activeSession.sessionId) return;
			if (busy && moveBlocked(busy)) {
				busyChoice = { item, sessionId, busy };
				return;
			}
		}
		// Only Git projects commit and push on the way; plain chats move history alone.
		if (sessionHasProject && !confirmed) {
			pendingResume = { item, sessionId };
			closeDropdown('runner');
			return;
		}
		const adopt = item.action.kind === 'adopt';
		runnerAction = { sessionId, label: adopt ? 'Continuing here…' : `Moving to ${item.label}…` };
		runnerActionDone = null;
		runnerActionError = '';
		closeDropdown('runner');
		try {
			if (item.action.kind === 'adopt') {
				await adoptSession(sessionId);
			} else {
				await moveSession(sessionId, item.action.targetInstanceId);
			}
			const done = adopt ? 'Now runs here' : `Moved to ${item.label}`;
			showRunnerDone(sessionId, done);
			notify.success(adopt ? 'This session now runs on this worker.' : `This session now runs on ${item.label}.`);
			await appData.loadSessions();
			// The open chat's project follows its new owner (#1659).
			activeSession.reconcileOwner(appData.current.sessions);
		} catch (e) {
			const detail =
				e && typeof e === 'object' && 'detail' in e && typeof (e as { detail: unknown }).detail === 'string'
					? (e as { detail: string }).detail
					: 'Could not change this session\'s runner';
			notify.error(detail);
			// The confirmation closed the menu. Reopen it with the reason next
			// to the destinations, so a refusal (busy checkout, unreachable
			// worker) shows where the move was started. Not from a bar that has
			// gone: the shared menu id would open a later sheet on the menu.
			if (!destroyed && sessionId === $activeSession.sessionId) {
				runnerActionError = detail;
				openDropdown('runner');
				void loadRunnerMenu();
			}
		} finally {
			runnerAction = null;
		}
	}

	async function queueChoice(stop: boolean) {
		const choice = busyChoice;
		if (!choice?.item.action || runnerLocked) return;
		busyChoice = null;
		closeDropdown('runner');
		const target = choice.item.action.kind === 'move' ? choice.item.action.targetInstanceId : undefined;
		const seen = transcriptEnd($activeSession.messages);
		try {
			const result = await queueMove(choice.sessionId, target, stop);
			const afterQueued = result.after === 'queued';
			ownerQueued = { sessionId: choice.sessionId, worker: result.worker, seen, afterQueued };
			queueCancelled = null;
			notify.info(
				stop
					? `Stopping its work, then moving to ${result.worker}.`
					: afterQueued
						? `Moves to ${result.worker} after the queued messages.`
						: `Moves to ${result.worker} when this turn ends.`
			);
		} catch (e) {
			const detail =
				e && typeof e === 'object' && 'detail' in e && typeof (e as { detail: unknown }).detail === 'string'
					? (e as { detail: string }).detail
					: 'Could not queue the move';
			notify.error(detail);
			if (!destroyed && choice.sessionId === $activeSession.sessionId) {
				runnerActionError = detail;
				openDropdown('runner');
				void loadRunnerMenu();
			}
		}
	}

	async function cancelQueued() {
		const sessionId = $activeSession.sessionId;
		if (!sessionId || !canCancelQueued) return;
		const seen = transcriptEnd($activeSession.messages);
		try {
			await cancelQueuedMove(sessionId);
			ownerQueued = null;
			queueCancelled = { sessionId, seen };
			notify.info('Move cancelled.');
		} catch (e) {
			const detail =
				e && typeof e === 'object' && 'detail' in e && typeof (e as { detail: unknown }).detail === 'string'
					? (e as { detail: string }).detail
					: 'Could not cancel the move';
			notify.error(detail);
		}
	}

	function showRunnerDone(sessionId: string, label: string) {
		if (runnerDoneTimer) clearTimeout(runnerDoneTimer);
		runnerActionDone = { sessionId, label };
		runnerDoneTimer = setTimeout(() => {
			runnerActionDone = null;
			runnerDoneTimer = null;
		}, 4000);
	}

	function confirmResume() {
		const pending = pendingResume;
		pendingResume = null;
		if (pending && !runnerLocked && pending.sessionId === $activeSession.sessionId) {
			void runMenuAction(pending.item, true);
		}
	}

	function handleRunnerClickOutside(e: MouseEvent) {
		const target = e.target as Node;
		if (showRunnerMenu && runnerMenuRef && !runnerMenuRef.contains(target) && !runnerDropdownRef?.contains(target)) {
			closeDropdown('runner');
		}
	}

	function handleRunnerKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape' && showRunnerMenu) {
			e.preventDefault();
			busyChoice = null;
			closeDropdown('runner');
		}
	}

	/** Set once this bar is gone (the phone sheet tears its copy down after closing). */
	let destroyed = false;

	onDestroy(() => {
		destroyed = true;
		closeDropdown('runner');
		if (runnerDoneTimer) clearTimeout(runnerDoneTimer);
	});

	// The voice-call start affordance no longer lives here (ruling VM19): it is
	// an action button in the composer's controls row (VoiceCallButton).
</script>

<svelte:window onclick={handleRunnerClickOutside} onkeydown={handleRunnerKeydown} />

<ConfirmDialog
	open={!!pendingResume}
	title={pendingResume?.item.action?.kind === 'move' ? `Commit, push and move to ${pendingResume.item.label}?` : 'Commit, push and continue here?'}
	message="The owning worker will commit all non-ignored changes and push this branch to origin. The destination worker will fetch the branch and sync the conversation and context. Ignored files stay on the original worker. If a later step fails, the commit and push are not undone."
	confirmLabel={pendingResume?.item.action?.kind === 'move' ? 'Commit, push and move' : 'Commit, push and continue'}
	onConfirm={confirmResume}
	onCancel={() => (pendingResume = null)}
/>

{#snippet repoChip()}
	{#if projectName}
		<WorkspaceFolderSelector
			{projectName}
			{sheetMode}
			{floating}
			onClear={isEmptyState && sheetMode ? () => activeSession.clearProject({ user: true }) : undefined}
		/>
	{/if}
{/snippet}

<div class="context-pill-bar" class:sheet-mode={sheetMode} role="toolbar" aria-label="Session context">
	<ProfileSelector {sheetMode} menuHost={menuHosts?.agent} />
	<!-- A new chat with no project yet still picks its worker, and can add one. -->
	{#if sheetMode && isEmptyState && !$activeSession.project && !$activeSession.projectV2Id}
		<RunsOnPicker sheetMode menuHost={menuHosts?.runner} />
		<WorkspaceSelector
			variant="sentence"
			sheetMode
			menuHost={menuHosts?.project}
			selectedProject={$activeSession.project}
			selectedProjectV2Id={$activeSession.projectV2Id}
			onSelectProject={(projectId, projectV2Id) => activeSession.setProject(projectId, projectV2Id ?? null, { user: true })}
		/>
	{/if}
	<!-- A no-project chat has no repository or execution controls, but a saved
	     one still shows its runner so it can move to another worker (#639). -->
	{#if $activeSession.mode !== 'chat' || !isEmptyState}

	{#if isEmptyState}
		{#if $activeSession.project || $activeSession.projectV2Id}
			<ExecutionModeBar {sheetMode} runnerMenuHost={menuHosts?.runner}>
				{#snippet between()}
					{@render repoChip()}
					{#if showEmptyStateBranch}
						<BranchSelector
							{sheetMode}
							projectName={sheetMode ? projectName : null}
							onClickNewBranch={() => (showCreateBranchModal = true)}
						/>
					{/if}
				{/snippet}
			</ExecutionModeBar>
		{:else}
			{@render repoChip()}
		{/if}
	{:else}
		<!-- Both local and remote persisted sessions expose the move menu. -->
		{#if badge?.degraded}
			<!-- svelte-ignore a11y_no_noninteractive_tabindex (-1, in the phone's sheet only: openSetupRow sends focus here) -->
			<span class="ctx-chip readonly degraded" tabindex={sheetMode ? -1 : undefined} title={badge.title}>
				<MonitorOff size={12} strokeWidth={1.6} aria-hidden="true" />
				<span class="ctx-chip-label">Read-only — no runner online</span>
			</span>
		{:else if movable}
			<div class="runner-badge-wrap" bind:this={runnerMenuRef}>
				<button
					type="button"
					class="ctx-chip runner"
					class:open={showRunnerMenu}
					class:busy={!!runnerBusy}
					class:done={!!runnerDone}
					title={runnerBusy
						? runnerBusy.title
						: badge?.title || 'Runs on this device — move this session to another worker'}
					aria-label={runnerBusy
						? runnerBusy.label
						: `Runner: ${badge?.runner?.deviceName ? workerDisplayName(badge.runner.deviceName) : selfName}${badge?.runner && !badge.runner.online ? ' (offline)' : ''}`}
					aria-describedby={sheetMode && !runnerBusy && !runnerDone ? moveHintId : undefined}
					aria-busy={runnerBusy ? 'true' : undefined}
					disabled={runnerLocked}
					aria-haspopup="menu"
					aria-expanded={showRunnerMenu}
					onclick={toggleRunnerMenu}
				>
					{#if runnerBusy}
						<Loader2 size={12} strokeWidth={1.8} class="spin" aria-hidden="true" />
						<span class="ctx-chip-label">{runnerBusy.label}</span>
					{:else if runnerDone}
						<Check size={12} strokeWidth={2.2} aria-hidden="true" />
						<span class="ctx-chip-label">{runnerDone.label}</span>
					{:else}
						<!-- The dot says the worker's status and replaces the icon. The
						     phone sheet's rows keep their glyph column; it says the same. -->
						{#if !sheetMode}
							<WorkerStatusDot online={!badge?.runner || badge.runner.online} />
						{:else if !badge?.runner || badge.runner.online}
							<Monitor size={12} strokeWidth={1.6} aria-hidden="true" />
						{:else}
							<MonitorOff size={12} strokeWidth={1.6} aria-hidden="true" />
						{/if}
						<span class="ctx-chip-label" class:runner-here={!badge?.runner}>{badge?.runner?.deviceName ? workerDisplayName(badge.runner.deviceName) : selfName}</span>
						{#if sheetMode}
							<!-- The phone's panel draws this tile as "Runs on"; the
							     caption says the row is where a chat moves (#645). -->
							<span class="ctx-chip-sub" id={moveHintId}>Move to another worker</span>
						{/if}
						<ChevronDown size={12} strokeWidth={1.5} aria-hidden="true" />
					{/if}
				</button>
				{#if canCancelQueued}
					<button
						type="button"
						class="queued-cancel"
						title="Cancel move"
						aria-label="Cancel queued move"
						onclick={cancelQueued}
					>
						<X size={12} strokeWidth={2} aria-hidden="true" />
					</button>
				{/if}
				<span class="sr-only" aria-live="polite">{runnerBusy?.label ?? runnerDone?.label ?? ''}</span>
				{#if showRunnerMenu}
					<div class="runner-dropdown" role="menu" aria-label="Move this session" bind:this={runnerDropdownRef} use:menuHost={menuHosts?.runner}>
						{#if busyChoice}
							<div class="runner-busy">
								<strong>{busyChoice.busy.running ? 'This chat is running' : 'Background work is running'}</strong>
								{#if busyChoice.busy.tasks.length || busyChoice.busy.queued || busyChoice.busy.wake}
									<ul class="runner-busy-tasks">
										{#if busyChoice.busy.queued}
											<li>{busyChoice.busy.queued === 1 ? '1 queued message' : `${busyChoice.busy.queued} queued messages`}</li>
										{/if}
										{#each busyChoice.busy.tasks as task, i (i)}
											<li>{task}</li>
										{/each}
										{#if busyChoice.busy.wake}
											<li>A scheduled wake-up</li>
										{/if}
									</ul>
								{/if}
								<span class="runner-hint">{sessionHasProject ? 'Commits, pushes, then moves.' : 'Moves when it finishes.'}</span>
							</div>
							<button type="button" class="runner-item primary" role="menuitem" onclick={() => queueChoice(false)}>
								<span class="ctx-chip-label">{busyChoice.busy.queued ? 'Move after the queued messages' : 'Move when this turn ends'}</span>
							</button>
							{#if !busyChoice.busy.running}
								<button type="button" class="runner-item danger" role="menuitem" onclick={() => queueChoice(true)}>
									<span class="ctx-chip-label">Stop them and move now</span>
								</button>
							{/if}
							<button type="button" class="runner-item" role="menuitem" onclick={() => (busyChoice = null)}>
								<span class="ctx-chip-label">Back</span>
							</button>
						{:else}
						{#if runnerActionError}
							<div class="runner-error" role="alert">{runnerActionError}</div>
						{/if}
						<!-- Same rows as the new-chat picker: the worker this session
						     runs on first (checked; picking it just closes the menu),
						     then this worker (continue here) for a remote session, then every peer. -->
						<WorkerMenuList
							items={runnerMenuLoading || runnerMenuError ? [] : runnerMenu}
							role="menuitemradio"
							locked={runnerActionPending || runnerChecking}
							loading={runnerMenuLoading}
							error={runnerMenuError || null}
							onRetry={loadRunnerMenu}
							emptyText={runnerMenu.every((i) => i.checked) ? 'No other workers available.' : null}
							onSelect={(row) => {
								const item = runnerMenu.find((i) => i.id === row.id);
								if (!item) return;
								// The current worker never moves the session.
								if (item.checked) closeDropdown('runner');
								else void runMenuAction(item);
							}}
						/>
						{/if}
					</div>
				{/if}
			</div>
		{:else if readOnlyOwner}
			<!-- In the phone's sheet a fixed "Runs on" row says why on the row and
			     takes focus from code, like the fixed Branch row (openSetupRow). -->
			<!-- svelte-ignore a11y_no_noninteractive_tabindex (-1, in the phone's sheet only: openSetupRow sends focus here) -->
			<span
				class="ctx-chip readonly"
				tabindex={sheetMode ? -1 : undefined}
				title={readOnlyOwner.online === false
					? `Runs on ${readOnlyOwner.name}, which is offline`
					: `Runs on ${readOnlyOwner.name}`}
			>
				{#if !sheetMode && readOnlyOwner.online !== null}
					<WorkerStatusDot online={readOnlyOwner.online} />
				{:else if readOnlyOwner.online === false}
					<MonitorOff size={12} strokeWidth={1.6} aria-hidden="true" />
				{:else}
					<Monitor size={12} strokeWidth={1.6} aria-hidden="true" />
				{/if}
				<span class="ctx-chip-label">{readOnlyOwner.name}</span>
				{#if readOnlyOwner.online === false}
					<span class="sr-only">(offline)</span>
				{/if}
				{#if sheetMode}
					<span class="ctx-chip-sub">Fixed for this chat</span>
					<Lock size={14} strokeWidth={1.6} aria-hidden="true" />
				{/if}
			</span>
		{:else}
			<!-- svelte-ignore a11y_no_noninteractive_tabindex (-1, in the phone's sheet only: openSetupRow sends focus here) -->
			<span class="ctx-chip readonly" tabindex={sheetMode ? -1 : undefined} title="Runs on this device">
				{#if sheetMode}<Monitor size={12} strokeWidth={1.6} aria-hidden="true" />{:else}<WorkerStatusDot online />{/if}
				<span class="ctx-chip-label">{selfName}</span>
				{#if sheetMode}
					<span class="ctx-chip-sub">Fixed for this chat</span>
					<Lock size={14} strokeWidth={1.6} aria-hidden="true" />
				{/if}
			</span>
		{/if}

		<!-- A running chat with no project: "No project" opens the one-way attach
		     sheet (#371 step 4), and hides itself where attaching cannot apply.
		     The phone sheet leaves it to the phone top bar. -->
		{#if !sheetMode || floating}
			<NoProjectPill />
		{/if}

		{#if $activeSession.mode !== 'chat'}
		{@render repoChip()}

		{#if isGitRepo}
		<div class="branch-wt-row">
		{#if branchChangeable}
			<BranchSelector
				{sheetMode}
				{floating}
				projectName={sheetMode ? projectName : null}
				onClickNewBranch={() => (showCreateBranchModal = true)}
			/>
		{:else if sheetMode}
			{#if readOnlyBranch}
				<!-- The reason is on the row: a phone never shows the hover title.
				     Focusable from code only, so a tap on the branch name under the
				     composer can land on this row (openSetupRow). -->
				<span class="ctx-chip readonly" role="img" tabindex="-1" aria-label="Branch {readOnlyBranch}, fixed for this chat" title={CHECKOUT_FIXED}>
					<GitBranch size={12} strokeWidth={1.6} aria-hidden="true" />
					<span class="ctx-chip-sub">Fixed for this chat</span>
					<span class="ctx-chip-label branch-name">{readOnlyBranch}</span>
					<Lock size={14} strokeWidth={1.6} aria-hidden="true" />
				</span>
			{/if}
		{:else if readOnlyBranch || isWorktreeSelected}
			<span class="ctx-chip readonly checkout-lock" role="img" aria-label={checkoutName} title={CHECKOUT_FIXED}>
				<GitBranch size={12} strokeWidth={1.6} aria-hidden="true" />
				{#if readOnlyBranch}<span class="ctx-chip-label branch-name">{readOnlyBranch}</span>{/if}
				{#if isWorktreeSelected}<span class="checkout-wt">{#if readOnlyBranch}<span class="checkout-dot">·</span>{/if}worktree</span>{/if}
				<Lock size={12} strokeWidth={1.6} aria-hidden="true" />
			</span>
		{/if}

		{#if sheetMode && $activeSession.project && !badge?.degraded}
			<span
				class="ctx-chip readonly wt-indicator"
				role="img"
				aria-label="Worktree {isWorktreeSelected ? 'on' : 'off'}, fixed for this chat"
				title={CHECKOUT_FIXED}
			>
				<FolderGit2 size={16} aria-hidden="true" />
				<span class="ctx-chip-label">Worktree</span>
				<span class="ctx-chip-sub">Fixed for this chat</span>
				<span class="wt-value">{isWorktreeSelected ? 'On' : 'Off'}</span>
				<Lock size={14} strokeWidth={1.6} aria-hidden="true" />
			</span>
		{/if}
		</div>
		{/if}
		{/if}
	{/if}
	{/if}
</div>

{#if isGitRepo && $activeSession.mode !== 'chat' && $activeSession.project}
	<CreateBranchModal
		open={showCreateBranchModal}
		onClose={() => (showCreateBranchModal = false)}
		onCreated={() => git.refreshStatus()}
	/>
{/if}

<style>
	/* The row sits under the composer box. Its dropdowns open upward over the
	   box, so it stacks above the box's own rows (input area 20, controls 30).

	   One line at every width: the repository and branch names shrink to an
	   ellipsis instead of wrapping. The chips fill in after the first paint
	   (the restored session, then the projects list), and a row that wrapped
	   grew a second line then and moved the composer (#818). */
	.context-pill-bar {
		position: relative;
		z-index: 40;
		display: flex;
		flex-wrap: nowrap;
		align-items: center;
		gap: 2px;
		margin: 8px 0 0 6px;
		min-width: 0;
	}
	@media (max-width: 480px) {
		.context-pill-bar { margin: 2px 0 0; }
	}

	.context-pill-bar.sheet-mode {
		z-index: auto;
		width: 100%;
		display: grid;
		grid-template-columns: repeat(2, minmax(0, 1fr));
		align-items: stretch;
		gap: 6px;
		margin: 0;
	}

	/* Who shrinks on a narrow row: the repository and branch names first, the
	   agent's name less, the runner ("Local" or the worker's name) barely. Each
	   keeps a reachable width: a row of long names used to run past the composer
	   and squeeze the repository to a sliver (#1228). */
	.context-pill-bar:not(.sheet-mode) > .runner-badge-wrap {
		flex-shrink: 0.08;
	}

	.context-pill-bar:not(.sheet-mode) :global(.ctx-chip),
	.context-pill-bar:not(.sheet-mode) :global(.workspace-selector),
	.context-pill-bar:not(.sheet-mode) .branch-wt-row > :global(.branch-selector) {
		min-width: 44px;
	}

	.context-pill-bar:not(.sheet-mode) > :global(.selector-wrapper) {
		flex-shrink: 0.4;
		min-width: 0;
	}

	/* A phone-width row stays one line of labelled items, each with its word and,
	   when it opens something, its chevron. Leading icons go first, then the online
	   dot (an offline worker keeps its dot beside its name). The repository and
	   branch names give way before anything else. */
	@media (max-width: 480px) {
		/* The agent's short name reads whole; the repository and branch give way. */
		.context-pill-bar:not(.sheet-mode) > :global(.selector-wrapper:first-child) {
			flex-shrink: 0;
		}

		.context-pill-bar:not(.sheet-mode) :global(.ctx-chip > svg:not(.lucide-chevron-down):not(.ctx-chip-chev)),
		.context-pill-bar:not(.sheet-mode) :global(.ctx-chip > :where(span, div):not(.ctx-chip-cb) > svg:not(.lucide-chevron-down):not(.ctx-chip-chev)),
		.context-pill-bar:not(.sheet-mode) :global(.worker-status-dot.online) {
			display: none;
		}
	}

	/* A narrow composer column on a wide window (ChatInput's `.composer-narrow`)
	   makes the same trade: the names keep their room, the leading icons go. */
	:global(.composer-narrow) .context-pill-bar:not(.sheet-mode) :global(.ctx-chip > svg:not(.lucide-chevron-down):not(.ctx-chip-chev)),
	:global(.composer-narrow) .context-pill-bar:not(.sheet-mode) :global(.ctx-chip > :where(span, div):not(.ctx-chip-cb) > svg:not(.lucide-chevron-down):not(.ctx-chip-chev)),
	:global(.composer-narrow) .context-pill-bar:not(.sheet-mode) :global(.worker-status-dot.online) {
		display: none;
	}

	.runner-badge-wrap {
		position: relative;
		min-width: 0;
		display: flex;
		flex-wrap: nowrap;
		align-items: center;
	}

	/* The sheet's move menu flows below the chip, on its own line. */
	.sheet-mode .runner-badge-wrap {
		flex-wrap: wrap;
	}

	.sheet-mode .runner-badge-wrap > .ctx-chip.runner {
		width: auto;
		flex: 1 1 auto;
		min-width: 0;
	}

	/* Read-only chips describe the context without inviting a click. */
	.ctx-chip.readonly {
		cursor: default;
	}

	/* An existing chat's checkout: "main · worktree" and a lock. The worktree word
	   outlasts a long branch name, and the dot has the same space on both sides. */
	.checkout-wt {
		flex: none;
		margin-left: -6px;
		white-space: nowrap;
	}
	.checkout-wt:first-of-type {
		margin-left: 0;
	}
	.checkout-dot {
		margin: 0 4px;
	}
	/* The row's lock is a size below its other icons, which app.css sets to 14px.
	   The phone sheet's locks stay 14px. */
	.context-pill-bar:not(.sheet-mode) :global(.ctx-chip > svg.lucide-lock) {
		width: 12px;
		height: 12px;
	}

	.branch-name {
		max-width: min(180px, 38vw);
	}

	.branch-wt-row {
		display: contents;
	}

	.sheet-mode .branch-wt-row {
		grid-column: 1 / -1;
		display: flex;
		align-items: center;
		gap: 8px;
		width: 100%;
	}

	.sheet-mode .ctx-chip,
	.sheet-mode .runner-badge-wrap {
		width: 100%;
	}

	.sheet-mode .branch-wt-row :global(.branch-selector) {
		flex: 1 1 0;
		min-width: 0;
		width: auto;
	}

	.sheet-mode .branch-wt-row .ctx-chip.readonly:not(.wt-indicator) {
		flex: 1 1 0;
		min-width: 0;
		width: auto;
	}

	.sheet-mode .wt-indicator {
		width: auto;
		flex: 0 0 auto;
	}

	.sheet-mode .ctx-chip {
		height: 44px;
		padding: 0 12px;
		gap: 8px;
		border: 1px solid var(--border-subtle);
		border-radius: var(--composer-control-radius, 12px);
		background: var(--composer-control-bg, color-mix(in oklch, var(--muted) 55%, var(--card)));
		font-size: 0.8rem;
	}

	.sheet-mode .runner-dropdown {
		position: static;
		width: 100%;
		max-width: none;
		margin-top: 6px;
		max-height: 180px;
		touch-action: pan-y;
	}

	.runner-dropdown {
		position: absolute;
		bottom: calc(100% + 6px);
		left: 0;
		min-width: 220px;
		max-width: min(320px, calc(100vw - 24px));
		max-height: 320px;
		overflow-y: auto;
		background: var(--popover);
		border: 1px solid var(--menu-border);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
		padding: 4px;
		z-index: 100;
	}

	.runner-error {
		padding: 8px 10px;
		color: var(--destructive);
		font-size: 0.75rem;
		line-height: 1.35;
		overflow-wrap: anywhere;
		border-bottom: 1px solid var(--border);
	}

	.runner-item {
		display: flex;
		align-items: center;
		gap: 8px;
		width: 100%;
		padding: 7px 10px;
		background: transparent;
		border: none;
		border-radius: var(--menu-row-radius);
		color: var(--foreground);
		font-size: 13px;
		cursor: pointer;
		text-align: left;
		min-height: var(--menu-row);
	}

	.runner-item:hover:not(:disabled) {
		background: var(--hover-overlay);
	}

	.runner-item.primary {
		color: var(--primary);
		font-weight: 500;
	}

	.runner-item.danger {
		color: var(--destructive);
	}

	.runner-busy {
		display: flex;
		flex-direction: column;
		gap: 4px;
		padding: 8px 10px 6px;
		font-size: 0.75rem;
		line-height: 1.35;
		border-bottom: 1px solid var(--border);
		margin-bottom: 4px;
	}

	.runner-busy strong {
		color: var(--foreground);
		font-weight: 600;
	}

	.runner-busy-tasks {
		margin: 0;
		padding: 0;
		list-style: none;
		color: var(--foreground);
		overflow-wrap: anywhere;
	}

	.runner-hint {
		color: var(--muted-foreground);
	}

	/* Cancels a queued move; sits on the busy chip's trailing edge. */
	.queued-cancel {
		display: inline-grid;
		place-items: center;
		width: 22px;
		height: 22px;
		margin-left: 2px;
		vertical-align: middle;
		border: none;
		border-radius: 999px;
		color: var(--muted-foreground);
		background: color-mix(in oklch, var(--muted) 70%, transparent);
		cursor: pointer;
	}

	.queued-cancel:hover {
		color: var(--foreground);
		background: var(--hover-overlay, var(--muted));
	}

	.queued-cancel:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: 1px;
	}

	:global(.spin) {
		animation: spin 0.8s linear infinite;
	}

	/* A move/continue in flight: the chip carries the progress label and
	   cannot be clicked again until the request settles. */
	.ctx-chip.runner.busy {
		cursor: progress;
		color: var(--foreground);
	}

	/* Brief confirmation once the session runs on the new worker. The tick
	   carries the meaning. */
	.ctx-chip.runner.done {
		color: var(--foreground);
	}

	/* Long device names in the progress label must not push the row wider
	   than a phone screen. */
	.ctx-chip.runner .ctx-chip-label {
		max-width: min(240px, 60vw);
	}

	/* V2 Q7 degraded session: read-only, no runner online. Warning accent so it
	   reads as an advisory (informational — there is no adopt/action here). */
	.ctx-chip.degraded {
		color: var(--warning);
	}

	.ctx-chip.degraded :global(svg) {
		color: var(--warning);
	}
</style>
