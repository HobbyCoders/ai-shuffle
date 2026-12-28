<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	/**
	 * GitHeaderActions - the chat's Git, as one button that opens a panel.
	 *
	 * On the desktop the button is a pill at the chat's top right. It says the
	 * one thing worth knowing now (computePill: conflicts, commits behind, changed
	 * lines, commits to push, the pull request and how far it is) and is absent
	 * when there is nothing to say and nothing to do. Clicked, it grows into its
	 * panel, and closing sends it back (pill-motion.ts). The panel has the next
	 * step as one large button with Ship It beside it, the changed files, and a
	 * More for each action's options (GitActionOptionsDropdown, in the same
	 * panel). It is Git only: Vault has its own place in the chat (#1816).
	 *
	 * `compact` is the phone width's icon in the bar: there the same panel is a
	 * bottom sheet, and in the phone app the shared PhoneSheet with its own short
	 * overview. A Git load failure keeps a direct "Git unavailable" retry.
	 * Confirmed non-repositories render nothing.
	 */
	import { flushSync, onDestroy, onMount, tick, untrack } from 'svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import GitProgressPopover from './GitProgressPopover.svelte';
	import { gitOperationState, gitOperations } from '$lib/stores/gitOperations.svelte';
	import { GitBranch, GitPullRequest, ChevronDown, ArrowDownToLine, ArrowUpFromLine, TriangleAlert, ExternalLink, X, GitMerge } from 'lucide-svelte';
	import { growPanel, shrinkPanel } from './pill-motion';
	import { prChecks } from '$lib/stores/pr-checks.svelte';
	import { autoMerge } from '$lib/stores/auto-merge.svelte';
	import { prWatches, repoFromPrUrl, watchKey, watchSummary } from '$lib/stores/pr-watches.svelte';
	import { git, gitSnapshot, gitMode } from '$lib/stores/git.svelte';
	import { githubRepoInfo } from '$lib/stores/github.svelte';
	import { gitActionPreferences } from '$lib/stores/gitActionPreferences.svelte';
	import { openHeaderDropdown, openDropdown } from '$lib/stores/header-dropdowns';
	import { computeShowShipIt } from '$lib/stores/derived/ship-it-visibility';
	import { isCurrentHeadMerged } from '$lib/stores/derived/merged-pr';
	import { computePrimaryAction, mergeBlockedByMergeability, type PrimaryGitAction } from '$lib/stores/derived/git-primary-action';
	import { computeCompactBadge, computeHeaderSummary, computeOperationLabel, computePill, computePipeline, computePrPhase, computeUncommittedChanges, computeUnreadableCheckoutSummary } from '$lib/stores/derived/git-header-summary';
	import { gitWritesBlocked, shouldShowGitPanelTrigger } from '$lib/components/layout/git-header-visibility';
	import GitActionOptionsDropdown, { editorTitles } from './GitActionOptionsDropdown.svelte';
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import PhoneSheet from '$lib/components/ui/PhoneSheet.svelte';
	import RollingText from '$lib/components/ui/RollingText.svelte';
	import StateIcon from '$lib/components/ui/StateIcon.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { computeShipItSteps, pendingPrNotice } from '$lib/stores/derived/git-action-options';
	import type {
		CommitOptions,
		PushOptions,
		PullOptions,
		CreatePROptions,
		ShipItOptions
	} from '$lib/stores/derived/git-action-options';

	interface Props {
		sessionId?: string | null;
		isStreaming?: boolean;
		/** True while a git operation (commit/push/PR/ship) is in flight.
		 *  Disables the mutating action rows so the user can't fire a second
		 *  action while work is running. */
		operationInProgress?: boolean;
		isGitRepo?: boolean;
		error?: string | null;
		/** Project name shown with the branch in the panel head. */
		projectName?: string | null;
		/** When set, forces worktree read-only mode and uses this as the branch display.
		 *  This ensures the correct branch shows immediately without waiting for the store to load. */
		worktreeBranch?: string | null;
		/** Existing PR to merge through Ship It */
		openPR?: { number: number; title: string; url: string; mergeable?: boolean | null; draft?: boolean } | null;
		/** Mutating actions. A bare row click passes no options (falling back to
		 *  the gitActionPreferences defaults); the option popover passes an
		 *  explicit bag. Pass the MainPanel handlers directly so both paths flow
		 *  through one function. */
		onClickCommit: (opts?: CommitOptions) => void;
		onClickCreatePR: (opts?: CreatePROptions) => void;
		onClickPush: (opts?: PushOptions) => void;
		onClickPull: (opts?: PullOptions) => void;
		/** Are the GitHub-backed actions usable? The header itself no longer
		 *  requires GitHub auth (local git must work without it), so this gates
		 *  ONLY the gh-dependent actions — Create PR / Ship It. Pass the
		 *  git store's hysteresis-guarded `githubFeaturesAvailable`; a single
		 *  failed `gh auth status` must not flip it. Defaults to true so callers
		 *  that don't pass it keep today's behaviour. */
		githubAvailable?: boolean;
		/** Ship It: one-shot commit → push → PR → merge → cleanup pipeline */
		onClickShipIt?: (opts?: ShipItOptions) => void;
		/** Open diff review panel (side-by-side) */
		onOpenDiffReview?: () => void;
		/** The phone's one-bar header: an icon-sized trigger (glyph + count
		 *  badge) instead of the labelled pill. The words stay in its
		 *  accessible name and the panel; the panel itself is unchanged. */
		compact?: boolean;
	}

	let { sessionId = null, isStreaming = false, operationInProgress = false, error = null, isGitRepo = true, projectName = null, worktreeBranch = null, openPR = null, githubAvailable = true, onClickCommit, onClickCreatePR, onClickPush, onClickPull, onClickShipIt, onOpenDiffReview, compact = false }: Props = $props();

	// Mutating git actions are blocked while streaming OR while another git
	// operation is in flight — the user must never fire a second action while
	// work is running. A worktree session whose checkout reads as "not a
	// repository" keeps its panel (see shouldShowGitPanelTrigger) but nothing
	// can run against it, so its actions are locked the same way.
	const actionsBusy = $derived(isStreaming || operationInProgress || !isGitRepo);

	// ── ONE coherent snapshot ────────────────────────────────────────────────
	// Every value the action decision depends on is read from a SINGLE store
	// object rather than from four independently-timed derived stores. Reading
	// them separately is what made the header walk through intermediate states
	// after each session switch and each mutation (finding G4).
	const snapshot = $derived($gitSnapshot);
	// True until a complete load has landed for the CURRENT checkout. While it
	// is false the values on screen belong to the previous context (or are a
	// cache hit mid-revalidation) and must not be used to derive a NEW action.
	const snapshotPending = $derived(!snapshot.hydrated);
	// A confirmed plain folder is not a broken repository. Keep the component
	// mounted for refreshes, but render no git surface (including Retry / Init).
	const repositoryAbsent = $derived(!error && !worktreeBranch && $gitMode !== 'worktree'
		&& snapshot.hydrated && snapshot.status?.is_git_repo === false);
	// The mutating actions are ALSO disabled while the snapshot is still
	// resolving for this context: what's rendered is the previous coherent
	// action, greyed out, so the user can't fire it against state we haven't
	// confirmed yet.
	// An outage or an absent/refused checkout hides these actions outright (see
	// the branches below); the shared gate keeps them off on every path anyway.
	const primaryDisabled = $derived(actionsBusy || gitWritesBlocked({ ...snapshot, error }));

	// The chat's checkout lives on another worker (or this one) and is absent or
	// still being prepared there: an expected state, shown as a neutral line.
	const checkoutState = $derived(snapshot.checkoutState);
	const checkoutWorker = $derived(checkoutState?.workerName ?? null);
	const checkoutLabel = $derived(!checkoutState ? ''
		: checkoutState.code === 'checkout_preparing'
			? (checkoutWorker ? `Setting up on ${checkoutWorker}` : 'Checkout being set up')
			: (checkoutWorker ? `Checkout on ${checkoutWorker}` : 'Checkout not set up'));
	const checkoutSentence = $derived(!checkoutState ? ''
		: checkoutState.code === 'checkout_preparing'
			? `This chat's checkout on ${checkoutWorker ?? 'the worker that runs this chat'} is being set up.`
			: `This chat's checkout lives on ${checkoutWorker ?? 'the worker that runs this chat'}. `
				+ "It isn't set up there right now; the next time the chat runs, it will try to set it up.");
	// The owner refused this chat's new branch for good: retrying cannot help,
	// so the reason is readable on tap and Retry is a separate button.
	const refusal = $derived(snapshot.checkoutRefusal);
	const refusalLabel = $derived(refusal?.workerName ? `Branch refused on ${refusal.workerName}` : 'Branch refused');
	// A new turn prepares the checkout on its owner: look again from the start.
	let wasStreaming = false;
	$effect(() => {
		const streaming = isStreaming;
		if (streaming && !wasStreaming) untrack(() => { void git.recheckCheckout(); });
		wasStreaming = streaming;
	});

	// Slow, visibility-gated PR/CI refresh: PR merges, reviews and CI results
	// happen on GitHub and are otherwise invisible until a session switch. It
	// runs only while this header is mounted (i.e. actually visible) and only
	// while the browser tab is visible — see git.startBackgroundRefresh.
	onMount(() => {
		git.startBackgroundRefresh();
		return () => git.stopBackgroundRefresh();
	});

	// Worktree mode: determined by prop (immediate) OR store (after load)
	const isWorktreeMode = $derived(!!worktreeBranch || $gitMode === 'worktree');
	const panelTriggerShown = $derived(shouldShowGitPanelTrigger({ isGitRepo, worktreeMode: isWorktreeMode, error }));

	// ── Panel + popover state ────────────────────────────────────────────────
	// Driven by the shared store so opening the panel closes the profile /
	// notification dropdowns and vice versa. A git-action popover id implies
	// the panel is open (the popover lives inside it).
	type GitActionDropdownId = 'git-commit' | 'git-push' | 'git-pull' | 'git-pr' | 'git-shipit';
	const GIT_ACTION_IDS = new Set<string>(['git-commit', 'git-push', 'git-pull', 'git-pr', 'git-shipit']);
	const isPanelId = (id: string | null) => id === 'git-panel' || GIT_ACTION_IDS.has(id ?? '');
	const panelOpen = $derived(isPanelId($openHeaderDropdown));
	$effect(() => {
		if (repositoryAbsent && panelOpen) closePanel();
	});
	const editorId = $props.id();
	const activeEditor = $derived($openHeaderDropdown === 'git-commit' ? 'commit' : $openHeaderDropdown === 'git-push' ? 'push' : $openHeaderDropdown === 'git-pull' ? 'pull' : $openHeaderDropdown === 'git-pr' ? 'pr' : $openHeaderDropdown === 'git-shipit' ? 'shipit' : null);
	// An open editor outlives a Git outage so its typed text survives; it stays
	// with submit blocked until a read answers. Everything else shows Retry.
	const editorHeld = $derived(!!error && !refusal && !!activeEditor && (isGitRepo || isWorktreeMode));
	const progressActive = $derived($gitOperationState.active);
	/** The button says how the operation goes, whether or not its panel is open. */
	const doing = $derived(compact ? null : computeOperationLabel($gitOperationState));
	// Open the panel when an operation STARTS while this header is mounted, so
	// its progress is visible. Never on mount: a failed operation stays active
	// until Dismiss, and a resumed Ship It is active before mount, so opening on
	// mount would pop the panel (a sheet over the chat on mobile) every time the
	// header remounts or the page reloads.
	let lastProgressActive: boolean | null = null;
	// An operation started from outside the panel (a notification's action) opens
	// it during that click, before the window click listener runs. This marks
	// that event turn so handleClickOutside doesn't close what was just opened.
	let openedByOperation = false;
	$effect(() => {
		const active = progressActive;
		untrack(() => {
			const started = lastProgressActive === false && active;
			lastProgressActive = active;
			if (!started) return;
			if (!panelOpen) {
				openedByOperation = true;
				setTimeout(() => { openedByOperation = false; }, 0);
			}
			openDropdown('git-panel');
		});
	});
	// A finished, unpinned outcome (a held Push/Pull success) belongs to the
	// panel it was shown in: closing the panel clears it, so the next open
	// starts clean and nothing collapses while the sheet is up.
	$effect(() => {
		const op = $gitOperationState;
		if (!panelOpen && op.active && op.status === 'done' && !op.pinned) untrack(() => gitOperations.dismiss());
	});
	let triggerRef = $state<HTMLButtonElement | null>(null);
	let panelRef = $state<HTMLDivElement | null>(null);
	/** At phone width the panel is a sheet at the bottom, whatever the pointer. */
	const sheetLayout = $derived(platform.isMobile || compact);
	/** The phone app shows the panel in its shared bottom sheet, which owns
	 *  dismissal, focus and Android Back. */
	const phone = $derived(platform.isMobile);
	let numbersRef = $state<HTMLElement | null>(null);
	let panelWasOpen = false;
	let shrink: (() => void) | null = null;
	$effect.pre(() => {
		const open = panelOpen;
		untrack(() => {
			if (panelWasOpen && !open && panelRef && triggerRef && !sheetLayout) shrink = shrinkPanel(panelRef, triggerRef);
		});
	});
	$effect(() => {
		const open = panelOpen;
		untrack(() => {
			if (open && !panelWasOpen && panelRef && triggerRef && !sheetLayout) growPanel(panelRef, triggerRef, numbersRef);
			panelWasOpen = open;
			shrink?.();
			shrink = null;
		});
	});
	let sheetOffset = $state(0);
	let draggingSheet = $state(false);
	let dragPointer: number | null = null;
	let dragStartY = 0;
	let suppressHandleClick = false;
	$effect(() => {
		if (!panelOpen || !sheetLayout) cancelSheetDrag();
	});

	function startSheetDrag(e: PointerEvent) {
		if (!e.isPrimary || e.button !== 0) return;
		dragPointer = e.pointerId;
		dragStartY = e.clientY;
		suppressHandleClick = false;
		draggingSheet = true;
		(e.currentTarget as HTMLButtonElement).setPointerCapture(e.pointerId);
	}

	function moveSheetDrag(e: PointerEvent) {
		if (e.pointerId !== dragPointer) return;
		const distance = e.clientY - dragStartY;
		if (Math.abs(distance) > 8) suppressHandleClick = true;
		sheetOffset = Math.max(0, distance);
	}

	function endSheetDrag(e: PointerEvent) {
		if (e.pointerId !== dragPointer) return;
		const dismiss = sheetOffset >= Math.min(120, (panelRef?.offsetHeight ?? 600) * 0.2);
		cancelSheetDrag();
		if (dismiss) dismissPanel();
	}

	function cancelSheetDrag() {
		dragPointer = null;
		draggingSheet = false;
		sheetOffset = 0;
	}

	function activateSheetHandle(e: MouseEvent) {
		// Suppress the click synthesized after dragging, not keyboard activation.
		if (suppressHandleClick && e.detail > 0) return;
		dismissPanel();
	}

	// Use worktreeBranch prop as immediate fallback while store is loading
	const currentBranch = $derived(snapshot.currentBranch ?? worktreeBranch ?? null);
	// Diff stats miss untracked files, so the status decides too (a tree whose
	// only change is a new file must still offer Commit).
	const uncommitted = $derived(computeUncommittedChanges({
		diffStats: snapshot.diffStats,
		status: snapshot.status,
		changedFiles: snapshot.changedFiles
	}));
	const hasChanges = $derived(uncommitted.hasChanges);
	const additions = $derived(snapshot.diffStats?.additions ?? 0);
	const deletions = $derived(snapshot.diffStats?.deletions ?? 0);
	const filesChanged = $derived(uncommitted.filesChanged);
	const changedFiles = $derived(snapshot.changedFiles ?? []);
	const commitsAhead = $derived(snapshot.status?.ahead ?? 0);
	// Whether the branch carries real content over its base branch (non-empty
	// base...HEAD diff). Distinct from commitsAhead: a branch can be ahead by
	// commit count yet have a 0/0 net diff (empty/cancelling commits, or an
	// already-merged/cleaned-up worktree) — those have nothing left to ship.
	const branchDiffersFromBase = $derived(snapshot.status?.differs_from_base ?? false);
	// `/git/status` reports the repository's REAL default branch. The old
	// fallback chain started at the github store, which nothing ever populated,
	// so every `master`-default repo silently used 'main' — and Ship It / Create
	// PR appeared while sitting ON the default branch (finding G3).
	const defaultBranch = $derived(
		snapshot.defaultBranch ?? $githubRepoInfo?.default_branch ?? 'main'
	);
	const isOnDefaultBranch = $derived(currentBranch === defaultBranch);
	// #1659: a quick commit on the default branch with a saved push/PR flow
	// would push straight to it, so that row opens the inline editor instead.
	const quickCommitNeedsChoice = $derived(isOnDefaultBranch && $gitActionPreferences.nextStep !== 'commit');

	// The open PR for this branch. The host passes it from the same store field;
	// the snapshot is the fallback so the value can never disagree with the rest
	// of the decision inputs.
	const openPr = $derived(openPR ?? snapshot.openPr);
	const isHeadMerged = $derived(!openPr && isCurrentHeadMerged(snapshot.status, snapshot.prState));
	// The PR from before the checkout was absent, while every lookup since has
	// failed. Display-only: it suppresses Create PR and Ship It (a PR likely
	// exists and the forge is unreachable) but never feeds a PR write.
	const lastKnownPr = $derived(!openPr && !snapshotPending ? (snapshot.lastKnownPr ?? null) : null);

	// Upstream tracking branch state (for push/pull rows)
	const currentBranchInfo = $derived(snapshot.branches.find(b => b.current));
	const commitsBehindUpstream = $derived(currentBranchInfo?.behind ?? 0);
	const commitsAheadUpstream = $derived(currentBranchInfo?.ahead ?? 0);
	const hasUpstream = $derived(!!currentBranchInfo?.upstream);
	// Diverged = both ahead AND behind (e.g. after rebase/amend or normal development divergence).
	// Always offer Pull as the way forward — pull integrates remote changes safely.
	// Force push is available as a secondary option in the Push popover for rebase recovery.
	const isDiverged = $derived(commitsAheadUpstream > 0 && commitsBehindUpstream > 0 && hasUpstream);
	const needsPull = $derived(commitsBehindUpstream > 0 && hasUpstream);
	const canPush = $derived(!hasChanges && commitsAheadUpstream > 0 && hasUpstream && !needsPull);

	// Primary action decision (Commit / Create PR / clean placeholder)
	// extracted into a pure, unit-tested helper — the template renders its result.
	const computedPrimaryAction = $derived(
		computePrimaryAction({
			hasChanges,
			isHeadMerged,
			hasOpenPr: !!openPr || !!lastKnownPr,
			commitsAhead,
			differsFromBase: branchDiffersFromBase,
			isOnDefaultBranch,
			needsPull
		})
	);

	// Hold the last action computed from a COHERENT snapshot. While the current
	// context has not fully loaded, the header keeps showing that action (greyed
	// and disabled) instead of re-deriving from half-filled state — this is what
	// stops "Merge PR #12 → Create PR → Merge PR #12" flicker on a switch.
	type HeaderOpenPr = { number: number; title: string; url: string; mergeable?: boolean | null; draft?: boolean };
	let heldPrimaryAction = $state<PrimaryGitAction>('clean');
	let heldShowShipIt = $state(false);
	let heldOpenPr = $state<HeaderOpenPr | null>(null);

	// GitHub-only actions degrade to their local predecessor when gh is
	// unusable, rather than rendering a button that is guaranteed to fail.
	// 'create-pr' needs gh; 'commit' and 'push' do not. Never invent an action — fall back to 'clean', which is the
	// no-op placeholder.
	const GITHUB_ONLY_ACTIONS = new Set<PrimaryGitAction>(['create-pr']);
	const resolvedPrimaryAction = $derived(snapshotPending ? heldPrimaryAction : computedPrimaryAction);
	const primaryAction = $derived(
		!githubAvailable && GITHUB_ONLY_ACTIONS.has(resolvedPrimaryAction)
			? 'clean'
			: resolvedPrimaryAction
	);
	/** The PR the rendered action refers to — held alongside the action so a
	 *  greyed "Ship It" still names the PR it would merge. */
	const shownPr = $derived(snapshotPending ? heldOpenPr : openPr);
	const mergeBlocked = $derived(mergeBlockedByMergeability(shownPr?.mergeable ?? null));
	const shipItSummary = $derived(computeShipItSteps({
		hasChanges, unpushed: snapshot.status?.unpushed, hasOpenPR: !!shownPr,
		prNumber: shownPr?.number, cleanup: false
	}).map(step => step.label).join(', '));
	// The backend serves the LAST KNOWN-GOOD PR when it cannot reach GitHub
	// (`pr_lookup_failed` + `stale`), and a `gh` transport failure surfaces as a
	// 502 rather than an empty result. Either way the value shown is real but not
	// freshly confirmed — say so, and never downgrade it to "Create PR".
	const prIsLastKnown = $derived((snapshot.prStateStale && !!shownPr) || !!lastKnownPr);
	/** What the header names: the live PR, else the display-only last-known one. */
	const namedPr = $derived(shownPr ?? lastKnownPr);
	// Merge when green: the worker merges this PR once CI passes and the branch is idle.
	const mergeWhenGreen = $derived(autoMerge.enabled(sessionId));
	$effect(() => {
		if (sessionId && shownPr?.number) void autoMerge.load(sessionId);
	});
	// PR watch: polls this PR in plain code and wakes this chat when it needs it.
	const watchRepo = $derived(repoFromPrUrl(shownPr?.url));
	const prWatch = $derived(prWatches.active(watchRepo, shownPr?.number));
	const watchBusyKey = $derived(watchRepo && shownPr?.number ? watchKey(watchRepo, shownPr.number) : '');
	$effect(() => {
		if (watchRepo && shownPr?.number) void prWatches.load();
	});
	// GitLab projects say "GitLab" and "merge request"; everything else is GitHub.
	// A last-known PR names the forge it was remembered from: a failed lookup may
	// carry no provider of its own.
	const isGitlab = $derived((lastKnownPr ? lastKnownPr.provider : snapshot.prState?.provider) === 'gitlab');
	const forgeName = $derived(isGitlab ? 'GitLab' : 'GitHub');
	const lastKnownSuffix = $derived(prIsLastKnown ? ` (last known state — ${forgeName} unreachable)` : '');

	// Whether this folder is a *confirmed* git repo. Strict `=== true` (not the
	// optimistic `!== false` used for the header gate): for a reused/cleaned-up
	// worktree the folder may be empty, so Ship It must only show once status has
	// loaded and positively confirms a repo — never on null/unconfirmed or stale
	// state. (diffStats, which drives hasChanges, can outlive the repo in cache.)
	// Also requires a hydrated snapshot: a carried-over placeholder from another
	// checkout must never be read as confirmation of THIS one.
	const isRepoConfirmed = $derived(!snapshotPending && snapshot.status?.is_git_repo === true);

	// Ship It shows only when there's actually something to ship — uncommitted
	// changes, unmerged content, or an open PR — on a non-default branch
	// that isn't behind upstream, and only for a confirmed repo. See
	// computeShowShipIt for the full rationale.
	const computedShowShipIt = $derived(computeShowShipIt({
		isRepoConfirmed,
		hasChanges,
		isHeadMerged,
		hasOpenPr: !!openPr,
		branchDiffersFromBase,
		isOnDefaultBranch,
		needsPull,
		hasShipItHandler: !!onClickShipIt
	}));
	// Ship It ends in a PR + merge, so it needs gh just as much as create-pr.
	const showShipIt = $derived(
		githubAvailable && !lastKnownPr && (snapshotPending ? heldShowShipIt : computedShowShipIt)
	);

	// Remember the coherent decision so the next switch has something real to
	// show while it revalidates.
	$effect(() => {
		if (snapshotPending) return;
		heldPrimaryAction = computedPrimaryAction;
		heldShowShipIt = computedShowShipIt;
		heldOpenPr = openPr;
	});

	// Local branch names offered as PR base targets in the Create PR popover.
	const baseBranchNames = $derived(snapshot.branches.filter(b => !b.remote).map(b => b.name));

	// ── What the one header button says ─────────────────────────────────────
	// An unreadable worktree checkout names its branch (the tab's branch first:
	// a carried-over placeholder's branch belongs to the previous session).
	const summary = $derived(!isGitRepo ? computeUnreadableCheckoutSummary(worktreeBranch ?? currentBranch, snapshotPending) : computeHeaderSummary({
		mergeBlocked: mergeBlocked && showShipIt,
		needsPull,
		commitsBehind: commitsBehindUpstream,
		isDiverged,
		hasChanges,
		additions,
		deletions,
		filesChanged,
		canPush,
		commitsAheadUpstream,
		prNumber: namedPr?.number ?? null,
		defaultBranch
	}));
	const canCreatePr = $derived(primaryAction === 'create-pr');
	const merged = $derived(!snapshotPending && isHeadMerged && !hasChanges);
	const requestWord = $derived(isGitlab ? 'Merge request' : 'Pull request');
	const prSign = $derived(isGitlab ? '!' : '#');
	/** What the forge says about the open PR's checks. Asked only while it shows. */
	const checksRow = $derived(prIsLastKnown ? null : prChecks.find(watchRepo, shownPr?.number));
	$effect(() => {
		const repo = watchRepo, number = shownPr?.number;
		if (repo && number && !isGitlab && !compact && (summary.tone === 'pr' || panelOpen)) return prChecks.watch(repo, number);
	});
	const prPhase = $derived(shownPr ? computePrPhase(shownPr, checksRow) : namedPr ? 'open' as const : null);
	/** The desktop pill, or null when it has nothing to say. */
	const pill = $derived(!isGitRepo ? summary : computePill(summary, {
		prPhase, prSign, prNumber: namedPr?.number ?? null, canCreatePr, merged, request: requestWord
	}));
	const said = $derived(compact ? summary : pill ?? summary);
	/** Why the panel's actions wait, in words. */
	const lockReason = $derived(isStreaming ? 'Git actions wait until this reply finishes.'
		: showShipIt && mergeBlocked ? `PR #${shownPr?.number} has merge conflicts. Resolve them before shipping.` : null);
	const compactBadge = $derived(compact ? computeCompactBadge(summary, {
		filesChanged,
		commitsAhead: commitsAheadUpstream,
		commitsBehind: commitsBehindUpstream
	}, isGitRepo) : null);
	const pipeline = $derived(computePipeline({
		hasChanges,
		canPush,
		hasOpenPr: !!shownPr,
		showShipIt,
		mergeBlocked,
		needsPull,
		canCreatePr,
		merged
	}));

	async function togglePanel() {
		if (panelOpen) return closePanel();
		openDropdown('git-panel');
		if (phone) return;
		await tick();
		panelRef?.focus({ preventScroll: true });
	}
	/** Close the panel and any popover inside it. */
	function closePanel() {
		cancelSheetDrag();
		openHeaderDropdown.update((cur) => (isPanelId(cur) ? null : cur));
	}
	/** Close it from inside: the focus goes back to what opened it. */
	function dismissPanel() {
		closePanel();
		flushSync(); // the pill is there again, so it can take the focus
		triggerRef?.focus({ preventScroll: true });
	}
	/** Run an action in this workspace; progress remains inside its surface. */
	function fire<T>(fn: ((opts?: T) => void) | undefined, opts?: T) {
		if (actionsBusy) return;
		openDropdown('git-panel');
		// A bare row click passes NO argument (the handler falls back to saved
		// defaults); only the popover passes an explicit bag.
		if (opts === undefined) fn?.();
		else fn?.(opts);
	}

	function leaveForReview(fn: (() => void) | undefined) { if (sheetLayout) closePanel(); else dismissPanel(); fn?.(); }

	// Chevron handler for a git-action row: toggle its option popover.
	// The shared store guarantees single-open, so this also closes any sibling
	// popover. Never fires when actions are busy.
	function toggleActionDropdown(id: GitActionDropdownId) {
		if (actionsBusy) return;
		if (phone) delete messages[messageKey];
		if ($openHeaderDropdown === id) closeActionDropdown(id);
		else openDropdown(id);
	}
	// Closing a popover returns to the panel — unless something else (an
	// outside click, an action firing) already closed the whole thing.
	const closeActionDropdown = (id: GitActionDropdownId) =>
		openHeaderDropdown.update((cur) => (cur === id ? 'git-panel' : cur));

	// Back or Escape: return to the overview and put focus back on the chevron
	// that opened the editor. A submit has already switched to the overview via
	// fire(), so the editor's own close call is a no-op here; submitEditor
	// restores focus for that path.
	async function leaveEditor(id: GitActionDropdownId) {
		if ($openHeaderDropdown !== id) return;
		closeActionDropdown(id);
		await focusOverview(id);
	}

	/** Ship It and Create PR wait while the PR on screen is only last known: an
	 *  editor left open across an absent checkout must not submit either. */
	const awaitsPrConfirmation = (id: GitActionDropdownId) => !!lastKnownPr && (id === 'git-shipit' || id === 'git-pr');
	/** Submit from an editor: run the action, then focus the overview the way
	 *  Back does. A busy submit falls through to the editor's close (leaveEditor). */
	function submitEditor<T>(id: GitActionDropdownId, fn: ((opts?: T) => void) | undefined, opts: T) {
		if (actionsBusy || error || awaitsPrConfirmation(id)) return;
		fire(fn, opts);
		void focusOverview(id);
	}

	// Once the overview renders, focus the chevron that opened the editor. If
	// the repo state changed meanwhile and that chevron is gone or disabled,
	// use the first overview control, then Close.
	async function focusOverview(id: GitActionDropdownId) {
		await tick();
		// Something else (an outside click, the panel closing) may have won meanwhile.
		const view: string | null = $openHeaderDropdown;
		if (view !== 'git-panel' || !panelRef) return;
		const focusable = 'button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled)';
		if (!phone && !panelRef.querySelector(`[data-editor="${id}"]`)) moreOpen = true;
		await tick();
		if (!panelRef) return;
		const candidates = [
			panelRef.querySelector<HTMLElement>(`[data-editor="${id}"]:not(:disabled)`),
			...Array.from(panelRef.querySelectorAll<HTMLElement>(focusable)).filter(
				(el) => !el.matches('.sheet-handle') && !el.closest('.gp-head')
			),
			panelRef.querySelector<HTMLElement>('.gp-close')
		];
		for (const el of candidates) {
			el?.focus({ preventScroll: true });
			if (el && document.activeElement === el) return;
		}
	}

	// Close the panel (and any inline editor in it) on an outside click. The
	// editors have no outside-click handling of their own.
	function handleClickOutside(e: MouseEvent) {
		if (phone || !panelOpen || openedByOperation) return;
		// Use the path captured at dispatch. A real click lets Svelte flush between
		// listeners, so a chevron, Back or Dismiss button can already be detached
		// from the panel by the time this window listener runs.
		const path = e.composedPath();
		if ((panelRef && path.includes(panelRef)) || (triggerRef && path.includes(triggerRef))) return;
		closePanel();
	}

	function handleKeydown(e: KeyboardEvent) {
		// A popover closes itself on Escape (back to the panel); the panel only
		// closes when it is the thing on top.
		if (!phone && e.key === 'Escape' && $openHeaderDropdown === 'git-panel') { e.preventDefault(); dismissPanel(); }
	}

	// Clear our shared-store flag on unmount so the panel doesn't re-open on remount.
	onDestroy(() => {
		openHeaderDropdown.update((cur) => (isPanelId(cur) ? null : cur));
	});

	// ── What can be done now ────────────────────────────────────────────────
	type PhoneStep = 'pull' | 'commit' | 'push' | 'create-pr' | 'pr';
	/** What can be done now, the next step first. */
	const phoneSteps = $derived<PhoneStep[]>([
		...(needsPull ? ['pull' as const] : []),
		...(primaryAction === 'commit' ? ['commit' as const] : []),
		...(canPush ? ['push' as const] : []),
		...(primaryAction === 'create-pr' ? ['create-pr' as const] : []),
		...(namedPr ? ['pr' as const] : [])
	]);
	const phoneErrors = $derived((sessionId && autoMerge.error[sessionId]) || prWatches.error[watchBusyKey] || '');
	const hasPhoneMore = $derived(!githubAvailable || !!shownPr || phoneSteps.length > 2 || (!actionsBusy && (showShipIt || phoneSteps.some((step) => step !== 'pr'))));
	let phoneMoreOpen = $state(false);
	$effect(() => { if (!panelOpen) phoneMoreOpen = false; });

	const fileLabel = (n: number) => `${n} file${n === 1 ? '' : 's'}`;
	const commitLabel = (n: number) => `${n} commit${n === 1 ? '' : 's'}`;
	const MAX_FILES = 6;

	// ── The desktop panel's overview ────────────────────────────────────────
	/** The commit message being typed, kept until it has been used: a chat's with
	 *  the chat, a new chat's with the checkout on screen (project, worktree, worker).
	 *  The phone app's commit settings start empty each time. */
	let messages = $state<Record<string, string>>({});
	const messageKey = $derived(sessionId ?? snapshot.checkoutKey);
	const message = $derived(messages[messageKey] ?? '');
	let committing: string | null = null;
	function commitNow(opts?: CommitOptions) {
		if (actionsBusy) return;
		committing = messageKey;
		fire(onClickCommit, opts);
	}
	$effect(() => {
		const committed = $gitOperationState.steps.some((step) => step.id === 'commit' && step.status === 'done');
		if (committed && committing !== null) untrack(() => { delete messages[committing!]; committing = null; });
	});
	/** What the saved flow really does: one press may push and open a pull request too. */
	const commitWords = $derived.by(() => {
		const saved = quickCommitNeedsChoice ? 'commit' : $gitActionPreferences.nextStep;
		const then = saved === 'pr' && !namedPr ? ` and open ${isGitlab ? 'an MR' : 'a PR'}` : saved === 'commit' ? '' : ' and push';
		return `Commit ${fileLabel(filesChanged)}${then}`;
	});
	const mainStep = $derived(phoneSteps[0]);
	const canMerge = $derived(mainStep === 'pr' && showShipIt);
	let moreOpen = $state(false);
	$effect(() => { if (!panelOpen) moreOpen = false; });
	const optionRows = $derived<[GitActionDropdownId, string][]>([
		...(phoneSteps.includes('pull') ? [['git-pull', 'Pull options'] as [GitActionDropdownId, string]] : []),
		...(phoneSteps.includes('commit') ? [['git-commit', 'Commit options'] as [GitActionDropdownId, string]] : []),
		...(phoneSteps.includes('push') ? [['git-push', 'Push options'] as [GitActionDropdownId, string]] : []),
		...(phoneSteps.includes('create-pr') ? [['git-pr', `${requestWord} options`] as [GitActionDropdownId, string]] : []),
		...(showShipIt ? [['git-shipit', 'Ship It options'] as [GitActionDropdownId, string]] : [])
	]);
	const nameOf = (path: string) => path.slice(path.lastIndexOf('/') + 1);
	const folderOf = (path: string) => path.slice(0, Math.max(0, path.lastIndexOf('/')));
</script>

<svelte:window onclick={handleClickOutside} onkeydown={handleKeydown} />

<!-- The one next step, as a large button. -->
{#snippet mainButton()}
	{#if mainStep === 'pull'}
		<button class="gp-do main" class:stale={snapshotPending} disabled={primaryDisabled} onclick={() => fire(onClickPull)}
			title={isDiverged ? `${commitsAheadUpstream} ahead, ${commitsBehindUpstream} behind upstream` : 'Uses your saved pull settings'}>{isDiverged ? 'Sync' : 'Pull'} {commitLabel(commitsBehindUpstream)}</button>
	{:else if mainStep === 'commit'}
		<button class="gp-do main" class:stale={snapshotPending} disabled={primaryDisabled}
			onclick={() => quickCommitNeedsChoice ? toggleActionDropdown('git-commit') : commitNow(message.trim() ? { message: message.trim() } : undefined)}
			title={quickCommitNeedsChoice ? `On ${defaultBranch}: choose a new branch or an explicit push` : 'Uses your saved commit settings'}>{commitWords}</button>
	{:else if mainStep === 'push'}
		<button class="gp-do main" class:stale={snapshotPending} disabled={primaryDisabled} onclick={() => fire(onClickPush)}>Push {commitLabel(commitsAheadUpstream)}</button>
	{:else if mainStep === 'create-pr'}
		<button class="gp-do main" class:stale={snapshotPending} disabled={primaryDisabled} onclick={() => fire(onClickCreatePR)}>Open a {requestWord.toLowerCase()}</button>
	{:else if canMerge}
		<button class="gp-do main" class:stale={snapshotPending} disabled={primaryDisabled || mergeBlocked} onclick={() => fire(onClickShipIt)}
			title={mergeBlocked ? `PR #${shownPr?.number} has merge conflicts` : `${shipItSummary}${lastKnownSuffix}`}>{mergeBlocked ? 'Fix conflicts first' : `Merge ${prSign}${shownPr?.number}`}</button>
	{/if}
{/snippet}

<!-- The panel's contents: one copy for the desktop panel, the narrow web sheet
     and (editors and an unreadable checkout) the phone app's PhoneSheet. -->
{#snippet panelBody()}
	{#if activeEditor}
		{#key activeEditor}
			<GitActionOptionsDropdown id={editorId} action={activeEditor} {currentBranch} {defaultBranch}
				baseBranches={baseBranchNames} openPR={shownPr} {hasChanges} {isWorktreeMode}
				canCommitOnNewBranch={!isWorktreeMode}
				unpushed={snapshot.status?.unpushed} busy={actionsBusy}
				submitBlocked={error ? 'Git is unavailable right now. Your text is kept; submit once Git answers again.'
					: activeEditor === 'shipit' && mergeBlocked
					? `PR #${shownPr?.number} has merge conflicts. Resolve them before shipping; you can still change these settings.`
					: awaitsPrConfirmation(`git-${activeEditor}` as GitActionDropdownId)
					? `Waiting for ${forgeName} to confirm ${isGitlab ? 'MR !' : 'PR #'}${lastKnownPr?.number}. Your settings are kept; submit once it answers.`
					: snapshotPending ? 'Checking the latest Git state…' : null}
				prPendingNote={lastKnownPr ? pendingPrNotice(lastKnownPr) : null}
				titled={phone}
				bind:message={() => message, (text) => { messages[messageKey] = text; }}
				onClose={() => leaveEditor(`git-${activeEditor}` as GitActionDropdownId)}
				onCommit={(o) => { committing = messageKey; submitEditor('git-commit', onClickCommit, o); }} onPush={(o) => submitEditor('git-push', onClickPush, o)}
				onPull={(o) => submitEditor('git-pull', onClickPull, o)} onCreatePR={(o) => submitEditor('git-pr', onClickCreatePR, o)}
				onShipIt={(o) => submitEditor('git-shipit', onClickShipIt, o)} />
		{/key}
	{:else}
		<GitProgressPopover />
	{#if !isGitRepo}
		<div class="gp-unreadable">
			<!-- The head above already says what is wrong; this says what it means. -->
			{#if snapshotPending}
				<p class="gp-note">Git actions appear once it loads.</p>
			{:else}
				<p class="gp-note">Git actions are paused until it can be read again.</p>
				<button class="gp-review" onclick={() => git.retryLoad()}>Check again</button>
			{/if}
		</div>
	{:else}
	<ol class="steps" aria-label="Steps">
		{#each pipeline as step (step.id)}
			<li class="step {step.state}" aria-current={step.state === 'next' ? 'step' : undefined}><i></i><span>{step.label}</span></li>
		{/each}
	</ol>

	{#if summary.tone === 'behind' && hasChanges || summary.tone === 'blocked'}<p class="gp-note tone-{summary.tone}">{summary.summary}{#if mergeBlocked}. Resolve them before shipping.{/if}</p>{/if}
	{#if isStreaming}<p class="gp-note">{lockReason}</p>{/if}
	{#if mainStep === 'commit' && !quickCommitNeedsChoice}
		<input class="gp-message" type="text" aria-label="Commit message" placeholder="Commit message, written for you if empty" maxlength="5000" autocomplete="off"
			value={message} oninput={(e) => { messages[messageKey] = e.currentTarget.value; }}
			onkeydown={(e) => { if (e.key === 'Enter' && !e.isComposing && !primaryDisabled) commitNow(message.trim() ? { message: message.trim() } : undefined); }} />
	{/if}
	{#if mainStep || showShipIt}
		<div class="gp-go">
			{@render mainButton()}
			{#if showShipIt && !canMerge}
				<button class="gp-do" class:stale={snapshotPending} disabled={primaryDisabled || mergeBlocked} onclick={() => fire(onClickShipIt)}
					title={mergeBlocked ? `PR #${shownPr?.number} has merge conflicts` : `${shipItSummary}${lastKnownSuffix}`}>Ship It</button>
			{/if}
			{#if namedPr && mainStep === 'pr'}
				<a class="gp-do" href={namedPr.url} target="_blank" rel="noopener noreferrer" title={namedPr.title}
					aria-label="Open {isGitlab ? 'MR !' : 'PR #'}{namedPr.number} on {forgeName}{lastKnownPr ? ' (last known)' : ''}">See {prSign}{namedPr.number}<ExternalLink size={14} strokeWidth={1.8} aria-hidden="true" /></a>
			{/if}
		</div>
	{/if}
	{#if showShipIt && message.trim() && mainStep === 'commit' && !quickCommitNeedsChoice}<p class="gp-note">Ship It writes its own message. Commit first to use yours.</p>{/if}
	{#if quickCommitNeedsChoice && mainStep === 'commit'}<p class="gp-note">This is {defaultBranch}. Choose first where the commit goes.</p>{/if}
	{#if prIsLastKnown}<p class="gp-note">{forgeName} cannot be reached. This is how it was last time.</p>
	{:else if !githubAvailable}<p class="gp-note">Pull requests need GitHub or GitLab.</p>{/if}

	{#if hasChanges}
		<div class="gp-files">
			<div class="gp-files-head">
				<span>{fileLabel(filesChanged)}</span>
				{#if onOpenDiffReview}<button class="gp-review" onclick={() => leaveForReview(onOpenDiffReview)}>Review all</button>{/if}
			</div>
			<!-- A file staged and then edited again is listed once per category. -->
			{#each changedFiles.slice(0, MAX_FILES) as f (`${f.category}:${f.file}`)}
				<button class="gp-row file" onclick={() => leaveForReview(onOpenDiffReview)} disabled={!onOpenDiffReview} title={f.file}>
					<span class="file-path"><span>{nameOf(f.file)}</span> <small>{folderOf(f.file)}</small></span>
					<span class="file-counts">
						{#if f.additions > 0}<span class="additions">+{f.additions}</span>{/if}
						{#if f.deletions > 0}<span class="deletions">−{f.deletions}</span>{/if}
						{#if f.is_binary}<span>binary</span>{/if}
					</span>
				</button>
			{/each}
			{#if changedFiles.length > MAX_FILES}
				<button class="gp-row file" onclick={() => leaveForReview(onOpenDiffReview)} disabled={!onOpenDiffReview}><span class="file-path"><small>{changedFiles.length - MAX_FILES} more</small></span></button>
			{/if}
		</div>
	{/if}

	<div class="gp-more">
		<!-- An open PR that is not the next step stays one click away. -->
		{#if namedPr && mainStep !== 'pr'}
			<a class="gp-row" href={namedPr.url} target="_blank" rel="noopener noreferrer" title={namedPr.title}
				aria-label="Open {isGitlab ? 'MR !' : 'PR #'}{namedPr.number} on {forgeName}{lastKnownPr ? ' (last known)' : ''}"><span class="grow">{requestWord} {prSign}{namedPr.number}</span><span class="value">{lastKnownPr ? 'last known' : prPhase}</span><ExternalLink size={14} strokeWidth={1.8} aria-hidden="true" /></a>
		{/if}
		<!-- Merge when green reads CI through gh: GitHub projects only. -->
		{#if shownPr && sessionId && !isGitlab}
			<button class="gp-row" role="switch" aria-checked={mergeWhenGreen} disabled={!!autoMerge.busy[sessionId]} onclick={() => sessionId && autoMerge.toggle(sessionId)}
				title="Merge this PR automatically once every CI check passes and no session is working in its branch">
				<span class="grow">Merge when green{#if autoMerge.error[sessionId]}<small class="failed">{autoMerge.error[sessionId]}</small>{:else if mergeWhenGreen}<small>Merges once every check passes</small>{/if}</span><span class="ctl-switch" class:on={mergeWhenGreen} aria-hidden="true"></span></button>
		{/if}
		{#if shownPr && watchRepo}
			<button class="gp-row" role="switch" aria-checked={!!prWatch} disabled={!!prWatches.busy[watchBusyKey]}
				onclick={() => watchRepo && shownPr && prWatches.toggle({ repo: watchRepo, number: shownPr.number, url: shownPr.url, title: shownPr.title, sessionId })}
				title="Check this PR for failed CI, reviews and conflicts, and wake this chat when it needs attention. Limits are in Settings > Usage > PR watch.">
				<span class="grow">Watch PR{#if prWatches.error[watchBusyKey]}<small class="failed">{prWatches.error[watchBusyKey]}</small>{:else if prWatch}<small>{watchSummary(prWatch)}</small>{/if}</span><span class="ctl-switch" class:on={!!prWatch} aria-hidden="true"></span></button>
		{/if}
		{#if optionRows.length || phoneSteps.includes('create-pr') && mainStep !== 'create-pr'}
			<button class="gp-row quiet" aria-expanded={moreOpen} aria-controls="{editorId}-more" onclick={() => { moreOpen = !moreOpen; }}><span class="grow">More</span><ChevronDown size={15} strokeWidth={1.8} aria-hidden="true" /></button>
			{#if moreOpen}
				<div id="{editorId}-more">
					{#if phoneSteps.includes('create-pr') && mainStep !== 'create-pr'}
						<button class="gp-row" disabled={primaryDisabled} onclick={() => fire(onClickCreatePR)}><span class="grow">Open a {requestWord.toLowerCase()}</span></button>
					{/if}
					{#each optionRows as [id, label] (id)}
						<button class="gp-row" data-editor={id} disabled={actionsBusy} onclick={() => toggleActionDropdown(id)}><span class="grow">{label}</span></button>
					{/each}
				</div>
			{/if}
		{/if}
	</div>
	{/if}
	{/if}
{/snippet}

<!-- The phone app's overview (ui/PhoneMenu.svelte): the one next step, large,
     then the changes. More has each action's options and the pull request's
     switches. A step that cannot run now is left out; why everything waits is
     said once. -->
{#snippet phoneStep(step: PhoneStep, look: string)}
	{#if step === 'pull'}
		<button type="button" class={look} disabled={primaryDisabled} onclick={() => fire(onClickPull)}>{isDiverged ? 'Sync' : 'Pull'} {commitLabel(commitsBehindUpstream)}</button>
	{:else if step === 'commit'}
		<button type="button" class={look} disabled={primaryDisabled} onclick={() => quickCommitNeedsChoice ? toggleActionDropdown('git-commit') : fire(onClickCommit)}>Commit {fileLabel(filesChanged)}</button>
	{:else if step === 'push'}
		<button type="button" class={look} disabled={primaryDisabled} onclick={() => fire(onClickPush)}>Push {commitLabel(commitsAheadUpstream)}</button>
	{:else if step === 'create-pr'}
		<button type="button" class={look} disabled={primaryDisabled} onclick={() => fire(onClickCreatePR)}>Open {isGitlab ? 'merge' : 'pull'} request</button>
	{:else if namedPr}
		<a class={look} href={namedPr.url} target="_blank" rel="noopener noreferrer" title={namedPr.title}>See {isGitlab ? 'merge request !' : 'pull request #'}{namedPr.number}</a>
	{/if}
{/snippet}
{#snippet phoneOptions(id: GitActionDropdownId, label: string)}
	<button type="button" class="phone-sheet-row" data-editor={id} onclick={() => toggleActionDropdown(id)}>{label}</button>
{/snippet}
{#snippet phoneOverview()}
	<GitProgressPopover />
	<PhoneMenu label="Git" bind:moreOpen={phoneMoreOpen} more={hasPhoneMore ? phoneMore : undefined}>
		{#snippet lead()}
			{#if phoneSteps.length}{@render phoneStep(phoneSteps[0], 'phone-menu-lead')}{:else}<p class="phone-menu-lead">{snapshotPending ? 'Checking' : 'Up to date'}</p>{/if}
			{#if lockReason || prIsLastKnown || phoneErrors}
				<p class="phone-menu-note">{lockReason ?? (phoneErrors || `${forgeName} cannot be reached. This is how it was last time.`)}</p>
			{/if}
		{/snippet}
		{#if hasChanges && onOpenDiffReview}
			<button type="button" class="phone-sheet-row" onclick={() => leaveForReview(onOpenDiffReview)}>See changes<span class="value">{additions || deletions ? `+${additions} −${deletions}` : fileLabel(filesChanged)}</span></button>
		{/if}
		{#if showShipIt && !mergeBlocked && !primaryDisabled}
			<button type="button" class="phone-sheet-row" title={shipItSummary} onclick={() => fire(onClickShipIt)}>Ship It</button>
		{/if}
		{#if phoneSteps.length > 1}{@render phoneStep(phoneSteps[1], 'phone-sheet-row')}{/if}
	</PhoneMenu>
{/snippet}
{#snippet phoneMore()}
	{#each phoneSteps.slice(2) as step (step)}{@render phoneStep(step, 'phone-sheet-row')}{/each}
	{#if shownPr && sessionId && !isGitlab}
		<button type="button" class="phone-sheet-row" role="switch" aria-checked={mergeWhenGreen} disabled={!!autoMerge.busy[sessionId]} onclick={() => sessionId && autoMerge.toggle(sessionId)}
			title="Merge this PR automatically once every CI check passes and no session is working in its branch"><span class="grow">Merge when green</span><span class="ctl-switch" aria-hidden="true"></span></button>
	{/if}
	{#if shownPr && watchRepo}
		<button type="button" class="phone-sheet-row" role="switch" aria-checked={!!prWatch} disabled={!!prWatches.busy[watchBusyKey]}
			onclick={() => watchRepo && shownPr && prWatches.toggle({ repo: watchRepo, number: shownPr.number, url: shownPr.url, title: shownPr.title, sessionId })}
			title="Check this PR for failed CI, reviews and conflicts, and wake this chat when it needs attention. Limits are in Settings > Usage > PR watch."><span class="grow">Watch it for me</span><span class="ctl-switch" aria-hidden="true"></span></button>
	{/if}
	{#if !actionsBusy}
		{#if phoneSteps.includes('pull')}{@render phoneOptions('git-pull', 'Pull with options')}{/if}
		{#if phoneSteps.includes('commit')}{@render phoneOptions('git-commit', 'Commit with options')}{/if}
		{#if phoneSteps.includes('push')}{@render phoneOptions('git-push', 'Push with options')}{/if}
		{#if phoneSteps.includes('create-pr')}{@render phoneOptions('git-pr', 'Pull request with options')}{/if}
		{#if showShipIt}{@render phoneOptions('git-shipit', 'Ship It with options')}{/if}
	{/if}
	{#if !githubAvailable}<p class="phone-menu-note">Pull requests need GitHub or GitLab.</p>{/if}
{/snippet}

{#if !repositoryAbsent}
<div class="git-actions" class:sheet-layout={sheetLayout} class:pills={!compact}>
	{#if refusal}
		<details class="enclosing-repository checkout-elsewhere">
			{#if compact}
				<summary class="git-btn compact-btn tone-blocked" aria-label={`${refusalLabel}. Show why`} title={refusal.message}>
					<span class="cg-glyph"><TriangleAlert size={20} strokeWidth={1.6} /></span>
				</summary>
			{:else}
				<summary class="git-btn" title={refusal.message}><TriangleAlert size={13} /> <span class="checkout-label">{refusalLabel}</span></summary>
			{/if}
			<div class="checkout-popover" role="alert">
				<p>{refusal.message}</p>
				<button class="git-btn" onclick={() => git.retryLoad()}>Retry</button>
			</div>
		</details>
	{:else if error && !editorHeld}
		{#if compact}
			<button class="git-btn compact-btn tone-blocked" title={error} aria-label="Git unavailable. Retry" onclick={() => git.retryLoad()}>
				<span class="cg-glyph"><TriangleAlert size={20} strokeWidth={1.6} /></span>
			</button>
		{:else}
			<button class="git-btn" title={error} onclick={() => git.retryLoad()}>
				<TriangleAlert size={13} /> Git unavailable · Retry
			</button>
		{/if}
	{:else if checkoutState}
		<!-- Opening it again starts a new round of checks (1 s, 2 s, 5 s, 15 s). -->
		<details class="enclosing-repository checkout-elsewhere"
			ontoggle={(e) => { if ((e.currentTarget as HTMLDetailsElement).open) void git.recheckCheckout(); }}>
			{#if compact}
				<summary class="git-btn compact-btn" aria-label={checkoutSentence} title={checkoutSentence}>
					<span class="cg-glyph"><GitBranch size={20} strokeWidth={1.6} /></span>
				</summary>
			{:else}
				<summary class="git-btn" title={checkoutSentence}><GitBranch size={14} /> <span class="checkout-label">{checkoutLabel}</span></summary>
			{/if}
			<p role="status">{checkoutSentence}</p>
		</details>
	{:else if snapshot.status?.enclosing_repository_root}
		<details class="enclosing-repository">
			<summary class="git-btn"><GitBranch size={14} /> Inside repository</summary>
			<p>Inside repository <code>{snapshot.status.enclosing_repository_root}</code>.
				Chat uses this project folder. Open the repository root as a project to use Git controls;
				changes outside this folder are not shown or modified here.</p>
		</details>
	{:else if (panelTriggerShown || editorHeld) && (compact || pill || doing || panelOpen)}
	<button
		class="git-btn trigger tone-{said.tone}"
		class:compact-btn={compact}
		class:stale={snapshotPending}
		class:open={panelOpen}
		class:op-failed={doing?.state === 'failed'}
		bind:this={triggerRef}
		onclick={togglePanel}
		tabindex={panelOpen && !sheetLayout ? -1 : undefined}
		aria-expanded={panelOpen}
		aria-haspopup="dialog"
		aria-label="Git actions: {doing?.label ?? said.summary + lastKnownSuffix}"
		title={doing?.label ?? said.summary + lastKnownSuffix}
	>
		{#if compact}
			<span class="cg-glyph">
				{#if summary.icon === 'alert'}<TriangleAlert size={20} strokeWidth={1.6} />
				{:else if summary.icon === 'pr'}<GitPullRequest size={20} strokeWidth={1.6} />
				{:else}<GitBranch size={20} strokeWidth={1.6} />{/if}
				<!-- A clean branch is the bare icon: green means worker status, nothing else. -->
				{#if compactBadge && compactBadge !== '✓'}
					<span class="cg-badge tone-{summary.tone}" aria-hidden="true">{compactBadge}</span>
				{/if}
				{#if prIsLastKnown}<span class="last-known-dot cg-last-known" aria-hidden="true"></span>{/if}
			</span>
		{:else}
		{#if doing}<StateIcon state={doing.state} size={16} />
		{:else if said.icon === 'alert'}<TriangleAlert size={16} strokeWidth={1.8} />
		{:else if said.icon === 'pull'}<ArrowDownToLine size={16} strokeWidth={1.8} />
		{:else if said.icon === 'push'}<ArrowUpFromLine size={16} strokeWidth={1.8} />
		{:else if said.icon === 'pr'}<GitPullRequest size={16} strokeWidth={1.8} />
		{:else if said.icon === 'merged'}<GitMerge size={16} strokeWidth={1.8} />
		{:else}<GitBranch size={16} strokeWidth={1.8} />{/if}
		{#if !doing && said.tone === 'changes' && (additions > 0 || deletions > 0)}
			<span class="stat-line">
				{#if additions > 0}<span class="stat additions">+{additions}</span>{/if}
				{#if deletions > 0}<span class="stat deletions">−{deletions}</span>{/if}
			</span>
		{/if}
		{#if doing || said.label}<span class="btn-label" class:branch-label={!isGitRepo && !doing}><RollingText text={doing?.label ?? said.label ?? ''} /></span>{/if}
		{#if !doing && said.detail}<span class="btn-detail">{said.detail}</span>{/if}
		{#if prIsLastKnown}
			<span class="last-known-dot" aria-label="Last known PR state — {forgeName} unreachable"></span>
		{/if}
		{/if}
	</button>

	{#if phone}
		<PhoneSheet open={panelOpen} title={activeEditor ? editorTitles[activeEditor] : (currentBranch ?? 'Git')} label={activeEditor ? editorTitles[activeEditor] : 'Git'}
			subtitle={activeEditor ? undefined : (projectName ?? undefined)} marker="git-panel" initialFocus=".phone-menu-lead"
			onBack={activeEditor ? () => void leaveEditor(`git-${activeEditor}` as GitActionDropdownId) : undefined} onClose={closePanel}>
			<div class="git-sheet sheet-layout" bind:this={panelRef}>
				{#if activeEditor || !isGitRepo}{@render panelBody()}{:else}{@render phoneOverview()}{/if}
			</div>
		</PhoneSheet>
	{:else if panelOpen}
		<!-- Scrim only takes effect in the bottom-sheet layout (see CSS). -->
		<div class="git-scrim" aria-hidden="true"></div>
		<div class="git-panel ui-surface" use:obscuresTranscript={sheetLayout} class:dragging-sheet={draggingSheet} style:--sheet-offset={`${sheetOffset}px`} bind:this={panelRef} role="dialog" aria-label="Git actions" tabindex="-1">
			<button
				class="sheet-handle"
				aria-label="Close Git panel (drag down or tap)"
				onpointerdown={startSheetDrag}
				onpointermove={moveSheetDrag}
				onpointerup={endSheetDrag}
				onpointercancel={cancelSheetDrag}
				onlostpointercapture={cancelSheetDrag}
				onclick={activateSheetHandle}
			><span></span></button>
			<button class="gp-close" onclick={dismissPanel} aria-label="Close Git panel"><X size={18} strokeWidth={1.8} /></button>
			{#if !activeEditor}
				<div class="gp-head">
					<h2 class="gp-sum">
						{#if hasChanges && (additions > 0 || deletions > 0)}
							<span class="gp-numbers" bind:this={numbersRef}>{#if additions > 0}<span class="additions">+{additions}</span>{/if}{#if deletions > 0}<span class="deletions">−{deletions}</span>{/if}</span>
						{:else if hasChanges}{fileLabel(filesChanged)} changed
						{:else if namedPr && (mainStep === 'pr' || summary.tone === 'blocked')}{requestWord} {prSign}{namedPr.number}
						{:else}{said.summary}{/if}
					</h2>
					<p class="gp-branch" title={currentBranch ?? ''}>
						{#if compact && projectName}{`${projectName} / `}{/if}<b class="gp-branch-name">{currentBranch ?? 'no branch'}</b>
						{#if currentBranch && !isOnDefaultBranch}into {defaultBranch}{/if}{#if !hasChanges && namedPr && prPhase}, {prPhase}{/if}
					</p>
				</div>
			{/if}

			{@render panelBody()}
		</div>
	{/if}

	{/if}
</div>
{/if}

<style>
	.git-actions { position: relative; display: flex; align-items: center; }
	.checkout-elsewhere summary { list-style: none; }
	.checkout-elsewhere summary::-webkit-details-marker { display: none; }
	.checkout-label { max-width: 180px; overflow: hidden; text-overflow: ellipsis; }
	.enclosing-repository > p, .checkout-popover { position: absolute; right: 0; z-index: 40; width: min(340px, calc(100vw - 32px)); padding: 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--background); color: var(--foreground); font-size: 12px; overflow-wrap: anywhere; }
	.checkout-popover p { margin: 0 0 8px; }
	.checkout-popover .git-btn { margin-left: auto; }
	.pills :is(.enclosing-repository > p, .checkout-popover) { top: calc(100% + 8px); margin: 0; padding: 14px 16px; border-color: transparent; border-radius: var(--float-radius, 20px); background: var(--popover); box-shadow: var(--float-edge), var(--float-shadow); font-size: 13px; line-height: 20px; }

	/* The value belongs to the last complete reading while this checkout loads. */
	.stale { opacity: 0.55; }
	/* The value is real but was not confirmed this time. */
	.last-known-dot { width: 5px; height: 5px; border-radius: 50%; background: var(--warning); opacity: 0.8; }

	.git-btn { display: flex; align-items: center; gap: 5px; height: 28px; padding: 0 8px; border: 1px solid var(--border); border-radius: calc(var(--radius, 0.75rem) * 0.7); background: transparent; color: var(--muted-foreground); font-size: 0.6875rem; font-weight: 500; white-space: nowrap; cursor: pointer; transition: background-color 150ms ease, color 150ms ease; }
	.git-btn:hover { background: var(--hover-overlay); color: var(--foreground); }
	.git-btn :global(svg) { flex-shrink: 0; }

	/* ── The pill ── */
	.pills .git-btn { gap: 9px; height: 40px; padding: 0 16px; border-color: transparent; border-radius: 20px; background: var(--popover); color: var(--foreground); font-size: 14px; font-weight: 600; letter-spacing: -0.01em; box-shadow: var(--float-edge), var(--shadow-m); }
	.pills .git-btn:hover { background: color-mix(in oklab, var(--foreground) 4%, var(--popover)); }
	.pills .git-btn:active { background: color-mix(in oklab, var(--foreground) 8%, var(--popover)); }
	.pills .git-btn :global(svg) { color: var(--muted-foreground); }
	.git-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.pills .trigger.open { visibility: hidden; }
	/* Where the pill meets the text it has one most width (chat-frame.svelte.ts). */
	.pills .git-btn { max-width: var(--pill-room, none); }
	.pills :is(.btn-label, .btn-detail) { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	/* The pill's words on their own, over the panel it becomes (pill-motion.ts). */
	.git-actions:global(.closing) .trigger { opacity: 0; }
	.pills .git-btn:global(.face) { position: absolute; z-index: 151; margin: 0; border-color: transparent; background: none; box-shadow: none; opacity: 1; pointer-events: none; }
	.pills .trigger:is(.op-failed, .tone-blocked), .pills .trigger.tone-blocked .btn-detail, .pills .trigger:is(.op-failed, .tone-blocked) :global(svg) { color: var(--destructive); }
	.pills .trigger.tone-behind :global(svg:first-child) { color: var(--warning); }
	/* A branch stands in for the state of an unreadable checkout; its full name is in the panel. */
	.branch-label { max-width: 180px; overflow: hidden; text-overflow: ellipsis; }
	.btn-detail { font-weight: 500; color: var(--muted-foreground); }
	.stat-line { display: inline-flex; gap: 5px; font-variant-numeric: tabular-nums; }
	.additions { color: var(--success); }
	.deletions { color: var(--destructive); }

	/* ── The panel: the pill, grown from its own corner ── */
	.git-panel { position: absolute; top: 0; right: calc(-1 * var(--git-shift, 0px)); z-index: 150; box-sizing: border-box; width: min(400px, calc(100vw - 32px)); max-height: calc(100dvh - var(--pill-top, 14px) - 32px); padding: 20px 22px 14px; overflow-y: auto; overscroll-behavior: contain; border: 0; border-radius: var(--float-radius, 20px); background: var(--popover); color: var(--foreground); box-shadow: var(--float-edge), var(--float-shadow); text-align: left; outline: none; }
	.git-actions:global(.growing) { filter: drop-shadow(0 0 0.5px color-mix(in oklab, var(--foreground) 30%, transparent)) drop-shadow(0 10px 18px oklch(0 0 0 / 0.14)); }
	.git-panel:global(.leaving) { pointer-events: none; overflow: hidden; }
	.git-scrim, .sheet-handle { display: none; }
	.gp-close { position: absolute; top: 14px; right: 14px; z-index: 2; display: grid; place-items: center; width: 34px; height: 34px; border: 0; border-radius: 50%; background: transparent; color: var(--muted-foreground); cursor: pointer; }
	.gp-close:hover { background: var(--hover-overlay); color: var(--foreground); }
	.gp-head { padding-right: 36px; }
	.gp-sum { margin: 0; font-size: 26px; line-height: 32px; font-weight: 640; letter-spacing: -0.032em; text-wrap: balance; }
	.gp-numbers { display: inline-flex; gap: 10px; font-variant-numeric: tabular-nums; }
	.gp-branch { margin: 3px 0 0; font-size: 14px; line-height: 20px; color: var(--muted-foreground); overflow-wrap: anywhere; }
	.gp-branch-name { font-weight: 560; color: var(--foreground); }

	/* Four stops on a line; the line stops at the last one. */
	.steps { display: grid; grid-template-columns: 1fr 1fr 1fr auto; margin: 22px 0 18px; padding: 0; list-style: none; font-size: 13px; line-height: 18px; color: var(--muted-foreground); }
	.step { position: relative; padding-top: 19px; white-space: nowrap; }
	.step i { position: absolute; top: 0; left: 0; box-sizing: border-box; width: 10px; height: 10px; border: 2px solid var(--border-strong, var(--border)); border-radius: 50%; }
	.step:not(:last-child)::after { content: ''; position: absolute; top: 4px; left: 16px; right: 6px; height: 2px; border-radius: 1px; background: var(--border); }
	.step.done i { border-color: var(--success); background: var(--success); }
	.step.done:not(:last-child)::after { background: color-mix(in oklab, var(--success) 45%, var(--border)); }
	.step.next { color: var(--foreground); font-weight: 600; }
	.step.next i { border-color: var(--foreground); }
	.step.stop { color: var(--destructive); font-weight: 600; }
	.step.stop i { border-color: var(--destructive); background: var(--destructive); }

	.gp-note { margin: 0 0 12px; font-size: 13.5px; line-height: 19px; color: var(--muted-foreground); }
	.gp-go + .gp-note { margin-top: 12px; margin-bottom: 0; }
	.gp-note.tone-behind { color: var(--warning); }
	.gp-note.tone-blocked { color: var(--destructive); }
	.gp-message { box-sizing: border-box; display: block; width: 100%; height: 42px; margin-bottom: 12px; padding: 0 14px; border: 0; border-radius: 12px; background: var(--muted); color: var(--foreground); font: inherit; font-size: 14.5px; }
	.gp-message::placeholder { color: var(--muted-foreground); }
	.gp-go { display: flex; gap: 8px; }
	.gp-do { flex: none; display: inline-flex; align-items: center; justify-content: center; gap: 6px; box-sizing: border-box; min-height: 40px; padding: 8px 18px; border: 0; border-radius: 20px; background: var(--muted); color: var(--foreground); font: inherit; font-size: 14px; line-height: 20px; font-weight: 600; text-decoration: none; cursor: pointer; }
	.gp-do:hover:not(:disabled) { background: color-mix(in oklab, var(--foreground) 6%, var(--muted)); }
	.gp-do.main { flex: 1; min-width: 0; background: var(--action); color: var(--action-foreground); }
	.gp-do.main:hover:not(:disabled) { background: var(--action-hover); }
	.gp-do:active:not(:disabled) { transform: translateY(1px); }
	.gp-do:disabled { opacity: 0.45; cursor: default; }
	a.gp-do:only-child { flex: 1; }

	.gp-files { margin-top: 20px; }
	.gp-files-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; font-size: 13.5px; line-height: 20px; color: var(--muted-foreground); }
	.gp-review { padding: 0; border: 0; border-radius: 6px; background: none; color: var(--foreground); font: inherit; font-size: 13.5px; font-weight: 560; cursor: pointer; }
	.gp-review:hover { text-decoration: underline; text-underline-offset: 3px; }
	.gp-row { box-sizing: border-box; display: flex; align-items: center; gap: 12px; width: calc(100% + 20px); min-height: 34px; margin: 0 -10px; padding: 6px 10px; border: 0; border-radius: 9px; background: none; color: var(--foreground); font: inherit; font-size: 14px; line-height: 20px; text-align: left; text-decoration: none; cursor: pointer; }
	.gp-row:hover:not(:disabled) { background: var(--hover-overlay); }
	.gp-row:disabled { cursor: default; }
	.gp-row:disabled:not(.file) { opacity: 0.5; }
	.gp-row .grow { flex: 1; min-width: 0; }
	.gp-row :global(svg), .gp-row .value { flex: none; color: var(--muted-foreground); }
	.gp-row small { font-size: 12.5px; color: var(--muted-foreground); }
	.gp-row .grow small { display: block; line-height: 17px; }
	.gp-row small.failed { color: var(--destructive); }
	.gp-row.quiet { color: var(--muted-foreground); }
	.gp-row.quiet :global(svg) { transition: transform 200ms ease; }
	.gp-row.quiet[aria-expanded='true'] :global(svg) { transform: rotate(180deg); }
	.gp-more { margin-top: 14px; }
	.gp-more:empty { display: none; }
	.file-path { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.file-path small { margin-left: 4px; }
	.file-counts { flex: none; display: flex; gap: 8px; font-size: 13px; font-variant-numeric: tabular-nums; }
	.gp-unreadable { margin-top: 14px; }
	/* An unreadable checkout in the phone app's own sheet. */
	.git-sheet .gp-unreadable { display: grid; justify-items: start; gap: 4px; margin: 0; padding: 12px 6px 10px; }
	.git-sheet .gp-note { margin: 0; padding: 2px 8px 4px; font-size: 0.75rem; }
	.git-sheet .gp-review { min-height: 44px; margin-left: 4px; padding: 2px 4px; color: var(--primary); font-size: 0.6875rem; font-weight: 500; }
	:is(.gp-close, .gp-do, .gp-row, .gp-review, .gp-message):focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
	.gp-row:focus-visible { outline-offset: -2px; }
	@media (pointer: coarse) { .gp-row { min-height: 44px; } .gp-close { width: 44px; height: 44px; top: 9px; right: 9px; } .gp-review { min-height: 44px; } }

	/* ── Phone width: the panel is a bottom sheet ── */
	.sheet-layout .git-scrim {
		display: block;
		position: fixed;
		inset: 0;
		background: var(--modal-overlay);
		z-index: 140;
		animation: scrim-in 180ms ease;
	}

	@keyframes scrim-in {
		from { opacity: 0; }
		to { opacity: 1; }
	}

	.sheet-layout .git-panel {
		position: fixed;
		top: auto;
		left: 0;
		right: 0;
		bottom: 0;
		width: auto;
		max-height: 88dvh;
		padding-top: 0;
		border-radius: 18px 18px 0 0;
		border-bottom: 0;
		padding-bottom: calc(14px + env(safe-area-inset-bottom));
		transform-origin: bottom center;
		transform: translateY(var(--sheet-offset, 0px));
		transition: transform 180ms ease;
		animation: sheet-in 220ms cubic-bezier(0.2, 0.7, 0.2, 1);
		overscroll-behavior: contain;
	}

	.sheet-layout .git-panel.dragging-sheet {
		animation: none;
		transition: none;
	}

	@keyframes sheet-in {
		from { transform: translateY(24px); opacity: 0; }
		to { transform: none; opacity: 1; }
	}

	/* A real pointer target, separate from the normally scrollable content. */
	.sheet-layout .sheet-handle {
		display: grid;
		place-items: center;
		width: 100%;
		height: 32px;
		padding: 0;
		border: 0;
		background: transparent;
		cursor: grab;
		touch-action: none;
		user-select: none;
	}
	.sheet-layout .dragging-sheet .sheet-handle { cursor: grabbing; }
	.sheet-layout .sheet-handle span {
		width: 36px;
		height: 4px;
		border-radius: 2px;
		background: var(--border-strong, var(--border));
	}

	.sheet-layout .gp-close { top: 28px; width: 44px; height: 44px; }
	.sheet-layout .gp-do { min-height: 44px; border-radius: 22px; }
	.sheet-layout .gp-row { min-height: 44px; }

	/* ── Phone one-bar: icon-sized trigger with a count badge ─────────────── */
	.git-actions .git-btn.compact-btn {
		position: relative;
		justify-content: center;
		width: 44px;
		height: 48px;
		min-width: 44px;
		padding: 0;
		border: 0;
		border-radius: calc(var(--radius, 0.75rem) * 0.7);
		background: transparent;
		color: var(--muted-foreground);
		-webkit-tap-highlight-color: transparent;
	}
	.git-actions .git-btn.compact-btn:hover:not(:disabled) { background: var(--hover-overlay); color: var(--foreground); }
	.git-actions .git-btn.compact-btn:active:not(:disabled) { background: var(--active-overlay, var(--hover-overlay)); }
	.git-actions .git-btn.compact-btn.open { background: var(--active-overlay, var(--hover-overlay)); color: var(--foreground); }
	.git-actions .git-btn.compact-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.git-actions .git-btn.compact-btn.tone-blocked { color: var(--destructive); }
	.cg-glyph { position: relative; display: grid; place-items: center; width: 20px; height: 20px; }
	/* The ring in the bar's own colour keeps the badge legible over the glyph. It
	   rides the icon's outer corner, so the branch stays readable under it. */
	.cg-badge {
		position: absolute;
		top: -8px;
		left: 13px;
		box-sizing: border-box;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		min-width: 16px;
		height: 16px;
		padding: 0 4px;
		border-radius: 5px;
		box-shadow: 0 0 0 2px var(--background);
		font-family: inherit;
		font-size: 10px;
		font-weight: 700;
		line-height: 1;
		font-variant-numeric: tabular-nums;
		white-space: nowrap;
	}
	.cg-badge.tone-changes { background: var(--warning); color: var(--warning-foreground); }
	.cg-badge.tone-push, .cg-badge.tone-behind { background: var(--info, var(--primary)); color: var(--background); }
	.cg-badge.tone-blocked { background: var(--destructive); color: var(--destructive-foreground); }
	.cg-last-known { position: absolute; bottom: -3px; right: -4px; }

	@media (prefers-reduced-motion: reduce) {
		.git-btn, .gp-row.quiet :global(svg) { transition: none; }
		.git-panel, .git-scrim { animation: none; transition: none; }
	}
</style>
