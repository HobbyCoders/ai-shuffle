<script module lang="ts">
	// Whether the row was in Auto when the active chat last sat idle. Module
	// scope, not the instance: the first send swaps the new-chat row for the
	// chat's context bar in the same update that stages the provisional branch
	// name, and the bar that mounts mid-create must still know it began in Auto.
	const createLatch = $state<{ idleAuto: boolean | null }>({ idleAuto: null });
</script>

<script lang="ts">
	/**
	 * ExecutionModeBar - Local/Worktree selector with branch management
	 *
	 * Positioned below the chat input island. Shows a single dropdown
	 * pill for execution mode (the current mode's icon + label + chevron;
	 * clicking opens an upward flat list of workers, Local first) and an
	 * orthogonal worktree checkbox chip, with an inline branch selector when
	 * worktree mode is active. Includes "New Branch" creation modal. In Auto
	 * mode the branch chip reads "Auto from {base}" and the base-branch picker
	 * lives in that same dropdown.
	 *
	 * Uses read-only git-store worktree/branch data. Stale bindings stay visible
	 * for diagnosis; opening the picker never deletes registry rows or branches. Worktree creation is
	 * deferred to send time (POST /sessions/with-worktree via message-sender);
	 * picking a branch here only stages it.
	 */
	import { activeSession } from '$lib/stores/active-session';
	import { type Worktree, type Branch } from '$lib/api/git';
	import { getClusterGitState, type Install } from '$lib/api/installs';
	import { workerInstalls, refreshWorkerPresence, watchWorkerPresence, presenceOf } from '$lib/stores/worker-presence';
	import {
		peerRunners,
		checkoutEligibility,
		isBlockedForNewChat,
		newChatRowNote,
		newChatRowTitle,
		overviewRowFor
	} from './execution-mode-eligibility';
	import { loadProjectsOverview, projectsOverview, projectsOverviewSupported } from '$lib/stores/projects-overview';
	import WorkerStatusDot from '$lib/components/ui/WorkerStatusDot.svelte';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import WorkerMenuList, { type WorkerMenuRow } from '$lib/components/ui/WorkerMenuList.svelte';

	// Local's row id; install ids are UUID-like, so this never collides.
	const LOCAL_ROW_ID = '__local__';
	import { worktrees as worktreeStore, branches as branchStore, git, currentBranch as gitCurrentBranch } from '$lib/stores/git.svelte';
	import { newChatSetupNeed } from '$lib/stores/project-setup';
	import { ChevronDown, FolderGit2, Server, GitBranch, Monitor, MonitorOff, GitFork, Plus, Loader2 } from 'lucide-svelte';
	import WorktreeGlyph from '$lib/components/ui/WorktreeGlyph.svelte';
	import { onDestroy, untrack, type Snippet } from 'svelte';
	import { menuHost } from '$lib/components/ui/menu-host';
	import { pickerHoldsFocus } from '$lib/components/settings/model-picker-focus';
	import { openHeaderDropdown, openDropdown, closeDropdown } from '$lib/stores/header-dropdowns';
	import { floatingMenu } from '$lib/components/ui/floating-menu';
	import { draftIsGitRepo } from '$lib/components/chat/contextPills';
	import { draftCheckout, loadWorkerWorktrees, workerWorktrees } from '$lib/stores/session/draft-checkout';

	function keepInViewport(node: HTMLElement) {
		const reposition = () => {
			node.style.translate = '';
			// Hosted in a page (menuHost): it fills that page, nothing to clamp.
			if (runnerMenuHost) return;
			const rect = node.getBoundingClientRect();
			const shift = rect.left < 12 ? 12 - rect.left : Math.min(0, window.innerWidth - 12 - rect.right);
			node.style.translate = `${shift}px 0`;
		};
		const observer = new ResizeObserver(reposition);
		observer.observe(node);
		window.addEventListener('resize', reposition);
		reposition();
		return { destroy() { observer.disconnect(); window.removeEventListener('resize', reposition); } };
	}
	import CreateBranchModal from '$lib/components/git/CreateBranchModal.svelte';
	import Banner from '$lib/components/Banner.svelte';

	interface Props {
		/** Stack the mode and worktree selectors as full-width mobile-sheet rows. */
		sheetMode?: boolean;
		/**
		 * Chips the parent wants rendered between the runner chip and the worktree
		 * chips (the repository chip and, in local mode, the checkout branch chip)
		 * so the row reads runner · repo · branch · worktree in DOM order.
		 */
		between?: Snippet;
		/**
		 * Sentence variant only: the local-mode branch word (the checkout
		 * branch), shown after the worktree switch where worktree mode shows its
		 * own branch word.
		 */
		checkoutBranch?: Snippet;
		/**
		 * `sentence`: the new-session row's branch and worktree controls instead
		 * of chips. The branch one opens the same branch menu, dropped down
		 * under it; the worktree one toggles the worktree. The runner is never
		 * shown (the row names it first). `line`: the same two in plain words
		 * under the line of the phone's New chat page, the worktree as a switch.
		 */
		variant?: 'chips' | 'sentence' | 'line';
		/** `line` only: the phone's New chat page shows the open branch list inside this element. */
		branchMenuHost?: HTMLElement | null;
		/** Show the open runner menu inside this element (the phone sheet's "Runs on" page). */
		runnerMenuHost?: HTMLElement | null;
	}

	let { sheetMode = false, between, checkoutBranch, runnerMenuHost = null, branchMenuHost = null, variant = 'chips' }: Props = $props();
	const sentence = $derived(variant === 'sentence' && !sheetMode);
	const line = $derived(variant === 'line');
	let branchTriggerRef = $state<HTMLButtonElement | null>(null);
	/** The open branch menu; the sentence variant floats it to <body>, outside dropdownRef. */
	let branchMenuRef = $state<HTMLDivElement | null>(null);

	// --- UI state ---
	let showBranchDropdown = $state(false);
	let dropdownRef = $state<HTMLElement | null>(null);
	// Separate dropdown for the execution-mode picker (coexists with the branch
	// dropdown above; its own container ref so outside-click closes it independently).
	// Its open state is a shared dropdown id, so a host (the phone's Chat
	// controls page) can close it with closeDropdown. The sheet's copy has its
	// own id: the new-chat sentence's copy stays mounted beside it.
	const modeDropdownId = $derived(sheetMode ? 'sheet-mode-runner' as const : 'mode-runner' as const);
	const showModeDropdown = $derived($openHeaderDropdown === modeDropdownId);
	function setModeDropdown(open: boolean) {
		if (open) openDropdown(modeDropdownId);
		else closeDropdown(modeDropdownId);
	}
	// A shared id outlives this bar: never leave it open behind an unmount.
	onDestroy(() => closeDropdown(modeDropdownId));
	let modeDropdownRef = $state<HTMLDivElement | null>(null);
	/** The open runner menu; it may sit in a host page outside modeDropdownRef. */
	let modeMenuRef = $state<HTMLDivElement | null>(null);
	let loading = $state(false);
	let forgetConfirm = $state<string | null>(null);
	let forgetting = $state<string | null>(null);
	let forgetError = $state<string | null>(null);

	// The Forget confirm opens with Cancel focused, so a stray Enter or Space
	// backs out instead of confirming (#2072).
	function focusOnMount(node: HTMLElement) {
		node.focus();
	}

	async function forgetWorktree(wt: Worktree) {
		forgetting = wt.id;
		forgetError = null;
		try {
			await git.forgetWorktree(wt.id);
			forgetConfirm = null;
			void loadWorkerWorktrees($activeSession);
		} catch (error) {
			const e = error as { detail?: string; message?: string };
			forgetError = e.detail || e.message || 'Could not forget this worktree';
		} finally {
			forgetting = null;
		}
	}

	// --- New branch modal state ---
	let showCreateModal = $state(false);

	// --- Git-repo gating ---
	// Worktree mode and the branch selector only make sense for a git
	// repository. Reuse the existing git-status signal (loaded by MainPanel's git
	// store effect for the active project) rather than inventing a new one — the
	// same `is_git_repo !== false` convention GitHeaderActions uses, so non-git
	// controls only hide once the backend confirms the folder isn't a repo (during
	// the brief load window status is null and we optimistically show everything).
	// A cache miss retains the previous checkout's status while loading. Only
	// use hydrated data belonging to this composer to constrain its intent.
	const isGitRepo = $derived(draftIsGitRepo($git, $activeSession));

	$effect(() => {
		// Non-git drafts run Local, but this is not a new account-wide preference.
		// Existing sessions retain their own checkout binding.
		if (!isGitRepo && !$activeSession.sessionId && $activeSession.worktreeIntent !== 'local') {
			activeSession.setWorktreeIntent('local', { persist: false });
		}
	});

	// --- Derived data ---
	// Usable bindings are selectable; stale rows remain visible for diagnosis.
	const filteredWorktrees = $derived($worktreeStore.filter(w => w.exists !== false && !w.binding_warning && !w.status_error));
	const staleWorktrees = $derived($worktreeStore.filter(w => w.exists === false || w.binding_warning || w.status_error));

	// Branches that don't already have a worktree
	const worktreeBranchNames = $derived(new Set($worktreeStore.map(w => w.branch_name)));

	// The git repo's currently checked-out branch name (can't create a worktree on it)
	const checkedOutBranchName = $derived($gitCurrentBranch?.name || null);

	const filteredBranches = $derived.by(() => {
		const seen = new Set<string>();
		return $branchStore.filter(b => {
			// Skip main/master (main worktree)
			if (b.name === 'main' || b.name === 'master') return false;
			// Skip the currently checked-out branch — git won't allow a worktree on it
			if (!b.remote && checkedOutBranchName && b.name === checkedOutBranchName) return false;
			// Skip remote branches that have a local counterpart
			if (b.remote) {
				const localName = b.name.replace(/^[^\/]+\//, '');
				if ($branchStore.some(lb => !lb.remote && lb.name === localName)) return false;
			}
			// Skip branches that already have a worktree
			const effectiveName = b.remote ? b.name.replace(/^[^\/]+\//, '') : b.name;
			if (worktreeBranchNames.has(effectiveName)) return false;
			// Deduplicate by effective display name to prevent duplicates from
			// multiple remotes or any upstream data issues
			if (seen.has(effectiveName)) return false;
			seen.add(effectiveName);
			return true;
		});
	});

	// Current branch display name — shows "Auto" when no branch is selected
	// to indicate that a branch will be auto-generated from the user's message
	const currentBranch = $derived($activeSession.selectedWorktreeBranch || $activeSession.worktreeBranch || 'Auto');
	/** In the worktree that is there, files and all, or one made for the chat.
	 *  Its worker has not said which, or cannot: neither is promised. */
	const worktreeWords = $derived.by(() => {
		const checkout = draftCheckout($activeSession, $workerWorktrees);
		if (checkout.in === 'project') return 'Use a new worktree';
		const exists = checkout.in === 'row' ? true : checkout.in === 'new-branch' ? false : checkout.in === 'branch' ? checkout.exists : null;
		return exists === null ? 'Use a worktree' : exists ? 'Use its worktree' : 'Use a new worktree';
	});
	const isAutoMode = $derived(!$activeSession.selectedWorktreeBranch && !$activeSession.worktreeBranch && !$activeSession.worktreeId);

	// Base branch an auto-created worktree branch forks FROM. Unpicked, the
	// worker uses the repository's own default branch (not always 'main').
	const baseBranch = $derived($activeSession.worktreeBaseBranch || $git.status?.default_branch || 'the default branch');
	const branchChipLabel = $derived(isAutoMode ? `Auto from ${baseBranch}` : currentBranch);
	// No final word yet: the first send is creating the worktree and naming its
	// branch, or the repository's default branch has not loaded. One
	// fixed-width placeholder holds the place instead of a stand-in label that
	// relabels twice (product review 2026-12-02).
	// The sender writes a provisional name before the worker confirms it (and a
	// suffixed one if that name is taken), sometimes in the same turn it starts
	// creating. So the row remembers whether it was in Auto while idle
	// (createLatch, shared across the row swap): a create begun from Auto keeps
	// the placeholder until it settles, while an explicitly picked branch shows.
	// A worker still waiting for this project loads no Git at all until "Set up
	// & send" (MainPanel clears it), so there the generic Auto label stands:
	// a placeholder would wait for a load that never comes.
	untrack(() => {
		if (createLatch.idleAuto === null || !$activeSession.isCreatingWorktree) createLatch.idleAuto = isAutoMode;
	});
	$effect.pre(() => {
		const auto = isAutoMode;
		if (!$activeSession.isCreatingWorktree) createLatch.idleAuto = auto;
	});
	const branchPending = $derived(
		($activeSession.isCreatingWorktree && !!createLatch.idleAuto) ||
			(isAutoMode &&
				($activeSession.isCreatingWorktree ||
					(!$newChatSetupNeed &&
						!$activeSession.worktreeBaseBranch &&
						!$git.status?.default_branch &&
						!$git.hydrated &&
						!$git.error)))
	);

	// Branches valid as a fork base. Unlike `filteredBranches` this keeps main/master,
	// the checked-out branch, and branches that already have worktrees (any branch is a
	// valid base); it only drops remote branches shadowed by a local counterpart and
	// dedupes by effective display name.
	const baseBranchOptions = $derived.by(() => {
		const seen = new Set<string>();
		return $branchStore.filter(b => {
			// Skip remote branches that have a local counterpart
			if (b.remote) {
				const localName = b.name.replace(/^[^\/]+\//, '');
				if ($branchStore.some(lb => !lb.remote && lb.name === localName)) return false;
			}
			// Deduplicate by effective display name
			const effectiveName = b.remote ? b.name.replace(/^[^\/]+\//, '') : b.name;
			if (seen.has(effectiveName)) return false;
			seen.add(effectiveName);
			return true;
		});
	});

	// Worktree error surfaced from the store (send-time creation via message-sender).
	const worktreeError = $derived($activeSession.worktreeError);

	// --- Effects ---

	// Worktree/branch data is loaded by MainPanel's git store effect.
	// We only refresh on-demand when the dropdown is opened (see toggleDropdown).

	// --- Functions ---

	// --- Execution-mode dropdown ---
	//
	// `worktreeIntent` is the canonical enum ('local' | 'worktree') the rest of the
	// app dispatches on. The dropdown presents it as a base mode (Local) plus an
	// orthogonal Worktree checkbox:
	//   Local, no worktree → 'local'
	//   Local + worktree   → 'worktree'
	const worktreeOn = $derived($activeSession.worktreeIntent === 'worktree');

	function toggleModeDropdown() {
		const open = !showModeDropdown;
		setModeDropdown(open);
		// Refresh on every open so the online flags are current when the Cloud
		// section is expanded (the list is small and the call is cheap).
		if (open) loadInstalls();
	}

	function selectBaseMode() {
		// Local is the base mode; picking it drops any runner choice so the
		// session is created on (and owned by) this install.
		activeSession.setDeviceIntent(null);
		setModeDropdown(false);
	}

	function toggleWorktree() {
		activeSession.setWorktreeIntent(worktreeOn ? 'local' : 'worktree');
		// Leave the menu open so the user sees the checkbox flip and can keep going.
	}

	// --- Runner list ---
	//
	// One flat list, matching the active session's runner menu: this worker
	// ("Local") first, then every other install. The list is `installs` (full
	// processes that can host a session), not `mobile_devices` (phones).
	let installsLoading = $state(false);
	// The last open's load failed: list nothing, as before, until a later load
	// succeeds.
	let installsFailed = $state(false);
	// Live presence (shared store, refreshed while watched below), so a worker
	// that goes offline while the menu is open turns red and blocked in place.
	const installs = $derived<Install[]>(installsFailed ? [] : ($workerInstalls ?? []));
	const selfName = $derived(selfWorkerName(installs));

	// Per-install checkout eligibility for the selected project (ruling D6),
	// keyed by install id. `null` = UNKNOWN — no project selected, the git-state
	// call failed, or the project has no cluster git state. Ruling W3-3 is
	// fail-open: unknown means no badges and no extra disabling, so a backend
	// hiccup can never lock the user out of their own runners.
	let eligibility = $state<Record<string, boolean> | null>(null);

	// Every other install, including offline. Local already represents "this
	// device"; greying (not hiding) offline peers is `isBlocked`.
	const peers = $derived(peerRunners(installs));

	const deviceIntent = $derived($activeSession.deviceIntent);

	// Cross-worker project sync: the picked project's per-worker state. When it
	// is known, a worker without the project stays pickable (set up at send).
	const syncRow = $derived($projectsOverviewSupported === true
		? overviewRowFor($projectsOverview, { project: $activeSession.project || null, projectV2Id: $activeSession.projectV2Id })
		: undefined);

	// Presence of the picked runner for the chip's dot. Local is this worker and
	// always online; a picked peer not in the loaded list has unknown presence,
	// so the chip shows no dot.
	const deviceIntentOnline = $derived.by((): boolean | null => {
		if (!deviceIntent) return true;
		return presenceOf(installs, [deviceIntent.id]);
	});

	// Keep presence fresh while it is on screen: the open menu, or the chip of
	// a picked peer (which shows its dot with the menu closed).
	const watchPresence = $derived(showModeDropdown || !!deviceIntent);
	$effect(() => {
		if (!watchPresence) return;
		return watchWorkerPresence();
	});
	// The runner chip names this worker: load the list once, or it reads "Local" (#1498).
	$effect(() => {
		if (!$workerInstalls) void refreshWorkerPresence().catch(() => {});
	});

	// A later successful refresh lifts a failed open's empty list.
	$effect(() => {
		if ($workerInstalls) untrack(() => { installsFailed = false; });
	});

	// Worktree and runner compose freely (D7): picking a runner sends the
	// worktree request to that install, which materializes the checkout on its
	// own disk via the durable git-ops queue. Neither choice constrains the other.

	async function loadInstalls() {
		installsLoading = true;
		// Eligibility rides along with the registry refresh on every open so the
		// badges match the picked project. Errors are swallowed at the source so a
		// rejection can never surface while the installs call is still in flight.
		const projectId = $activeSession.project;
		const projectV2Id = $activeSession.projectV2Id;
		const gitStateReq = (projectId || projectV2Id)
			? getClusterGitState(projectV2Id ? null : projectId || null, projectV2Id || null).catch(e => {
				console.warn('[ExecutionModeBar] Failed to load git state:', e);
				return null;
			})
			: Promise.resolve(null);
		if (projectId || projectV2Id) void loadProjectsOverview();
		try {
			await refreshWorkerPresence();
			installsFailed = false;
		} catch (e) {
			console.warn('[ExecutionModeBar] Failed to list runners:', e);
			installsFailed = true;
		} finally {
			installsLoading = false;
		}
		const gitState = await gitStateReq;
		eligibility = checkoutEligibility(gitState);
	}

	const selfInstall = $derived(installs.find((i) => i.is_self) ?? null);
	const selfNote = $derived(syncRow && selfInstall ? newChatRowNote(selfInstall, null, syncRow) : null);

	// Rows for the shared worker list. Local is this worker: always online,
	// never blocked. Peers keep their blocked state and tooltip.
	const runnerRows = $derived<WorkerMenuRow[]>([
		{
			id: LOCAL_ROW_ID,
			label: selfName,
			online: true,
			disabled: false,
			title: selfNote === 'not set up · set up' && syncRow
				? `${syncRow.name} isn't on this device yet — it's set up here when you send`
				: 'Run this session on this device',
			note: selfNote,
			noteAction: selfNote === 'not set up · set up',
			checked: !deviceIntent
		},
		...peers.map((install): WorkerMenuRow => ({
			id: install.id,
			label: workerDisplayName(install.device_name),
			online: install.online,
			disabled: isBlockedForNewChat(install, worktreeOn, eligibility, syncRow),
			title: newChatRowTitle(install, worktreeOn, eligibility, syncRow),
			note: newChatRowNote(install, eligibility, syncRow),
			noteAction: newChatRowNote(install, eligibility, syncRow) === 'not set up · set up',
			checked: deviceIntent?.id === install.id
		}))
	]);

	function selectRunnerRow(row: WorkerMenuRow) {
		if (row.id === LOCAL_ROW_ID) return selectBaseMode();
		const install = peers.find((i) => i.id === row.id);
		if (install) selectDevice(install);
	}

	function selectDevice(install: Install) {
		if (isBlockedForNewChat(install, worktreeOn, eligibility, syncRow)) return;
		activeSession.setDeviceIntent({ id: install.id, name: install.device_name });
		setModeDropdown(false);
	}

	function selectWorktree(wt: Worktree) {
		// The worktree list contains only this runner's checkouts.
		activeSession.setDeviceIntent(null);
		activeSession.setCheckout(wt.resource_kind === 'checkout' ? { kind: 'branch', branch: wt.branch_name }
			: { kind: 'row', id: wt.id, branch: wt.branch_name });
		showBranchDropdown = false;
	}

	function selectBranch(branch: Branch) {
		showBranchDropdown = false;
		const branchName = branch.remote ? branch.name.replace(/^[^\/]+\//, '') : branch.name;

		// Stage the branch — the worktree is created at send time
		// (POST /sessions/with-worktree in message-sender).
		activeSession.setCheckout({ kind: 'branch', branch: branchName });
	}

	function toggleDropdown() {
		showBranchDropdown = !showBranchDropdown;
		if (showBranchDropdown && ($activeSession.projectV2Id || $activeSession.project)) {
			refreshWorktrees();
		}
	}

	function selectBaseBranch(branch: Branch) {
		const name = branch.remote ? branch.name.replace(/^[^\/]+\//, '') : branch.name;
		activeSession.setCheckout({ kind: 'auto', from: name });
		showBranchDropdown = false;
	}

	async function refreshWorktrees() {
		loading = true;
		void loadWorkerWorktrees($activeSession);
		try {
			await Promise.all([git.loadWorktrees(), git.loadBranches()]);
		} catch (e) {
			console.warn('[ExecutionModeBar] Failed to refresh:', e);
		} finally {
			loading = false;
		}
	}

	// Close either dropdown on outside click (each guarded to only act when open)
	function handleClickOutside(e: MouseEvent) {
		if (showBranchDropdown && dropdownRef && !dropdownRef.contains(e.target as Node) && !branchMenuRef?.contains(e.target as Node)) {
			showBranchDropdown = false;
		}
		if (showModeDropdown && modeDropdownRef && !modeDropdownRef.contains(e.target as Node) && !modeMenuRef?.contains(e.target as Node)) {
			setModeDropdown(false);
		}
	}

	// Escape closes the branch menu. From the sentence word, focus goes back to
	// the word so a keyboard user lands where they started (RunsOnPicker does
	// the same).
	function handleKeydown(e: KeyboardEvent) {
		if (e.key !== 'Escape' || !showBranchDropdown) return;
		e.preventDefault();
		const held = pickerHoldsFocus(branchMenuRef, dropdownRef);
		showBranchDropdown = false;
		if ((sentence || line) && held) branchTriggerRef?.focus();
	}

	// --- New Branch modal ---

	function openCreateModal() {
		showBranchDropdown = false;
		showCreateModal = true;
	}

	function handleBranchCreated(branchName: string) {
		// Branch was already created by CreateBranchModal; stage it as the worktree
		// branch (create_new_branch=false). The worktree itself is created at send
		// time (POST /sessions/with-worktree in message-sender).
		activeSession.setCheckout({ kind: 'branch', branch: branchName });
	}
</script>

<svelte:window onclick={handleClickOutside} onkeydown={handleKeydown} />

{#snippet branchMenu()}
				{#if loading}
					<div class="branch-loading">
						<Loader2 size={14} class="animate-spin" />
						<span>Loading...</span>
					</div>
				{:else}
					<!-- Auto mode option -->
					<button
						type="button"
						class="branch-item auto-item"
						class:active={isAutoMode}
						onclick={() => { activeSession.setCheckout({ kind: 'auto' }); showBranchDropdown = false; }}
					>
						<GitFork size={13} strokeWidth={1.5} />
						<span class="branch-item-name">Auto</span>
						<span class="auto-hint">from message</span>
					</button>
					<div class="branch-divider"></div>

					{#if isAutoMode}
						<div class="branch-section-label">Base branch</div>
						{#each baseBranchOptions as branch}
							<button
								type="button"
								class="branch-item"
								class:active={(branch.remote ? branch.name.replace(/^[^\/]+\//, '') : branch.name) === baseBranch}
								onclick={() => selectBaseBranch(branch)}
							>
								<GitBranch size={13} strokeWidth={1.5} />
								<span class="branch-item-name">{branch.remote ? branch.name.replace(/^[^\/]+\//, '') : branch.name}</span>
								<span class="branch-location-badge" class:remote={branch.remote}>
									{branch.remote ? 'remote' : 'local'}
								</span>
							</button>
						{/each}
						{#if baseBranchOptions.length === 0}
							<p class="branch-empty">No branches available</p>
						{/if}
						<div class="branch-divider"></div>
					{/if}

					<!-- Active Worktrees -->
					{#if filteredWorktrees.length > 0}
						<div class="branch-section-label">Worktrees</div>
						{#each filteredWorktrees as wt (wt.id)}
							<button
								type="button"
								class="branch-item"
								class:active={$activeSession.worktreeId === wt.id}
								onclick={() => selectWorktree(wt)}
							>
								<GitBranch size={13} strokeWidth={1.5} />
								<span class="branch-item-name">{wt.branch_name}</span>
								{#if wt.status_error}
									<span class="broken-badge" title={`Git status unavailable: ${wt.status_error}`}>!</span>
								{:else if wt.git_status && !wt.git_status.is_clean}
									<span class="dirty-badge">M</span>
								{/if}
							</button>
						{/each}
					{/if}

					{#if staleWorktrees.length > 0}
						<div class="branch-divider"></div>
						<div class="branch-section-label">Needs cleanup / binding review</div>
						{#each staleWorktrees as wt (wt.id)}
							<div class="stale-worktree">
								<button type="button" class="branch-item" disabled>
									<GitBranch size={13} strokeWidth={1.5} />
									<span class="branch-item-name">{wt.branch_name}</span>
									<span class="broken-badge">{wt.binding_warning ? 'Branch changed' : wt.exists === false ? 'Missing / invalid' : 'Status unavailable'}</span>
								</button>
								{#if wt.binding_warning && wt.git_status}
									<p class="stale-detail">On {wt.git_status.current_branch ?? 'detached HEAD'} · {wt.git_status.modified_count + wt.git_status.staged_count + wt.git_status.untracked_count} changed</p>
								{/if}
								<p class="stale-detail">{wt.binding_warning || wt.status_error || 'Directory missing; needs cleanup. Existing files are preserved.'}</p>
								{#if !$git.workerTarget && !wt.binding_warning && (wt.exists === false || wt.status_error?.includes('not its own Git working tree'))}
									{#if forgetConfirm === wt.id}
										<p class="stale-detail">Forget this registration? This deletes Git's administrative files for this worktree and removes its entry in AI Shuffle. Checkout files, branches and chat history are kept.</p>
										<button type="button" class="branch-item" disabled={forgetting !== null} onclick={() => forgetWorktree(wt)}>{forgetting === wt.id ? 'Forgetting…' : 'Confirm forget'}</button>
										<button type="button" class="branch-item" use:focusOnMount disabled={forgetting !== null} onclick={(event) => { event.stopPropagation(); forgetConfirm = null; forgetError = null; }}>Cancel</button>
										{#if forgetError}<p class="stale-detail" role="alert">{forgetError}</p>{/if}
									{:else}
										<button type="button" class="branch-item" disabled={forgetting !== null} onclick={(event) => { event.stopPropagation(); forgetConfirm = wt.id; forgetError = null; }} aria-label={`Forget ${wt.branch_name}`}>Forget</button>
									{/if}
								{/if}
							</div>
						{/each}
					{/if}

					<!-- Available Branches -->
					{#if filteredBranches.length > 0}
						{#if filteredWorktrees.length > 0}
							<div class="branch-divider"></div>
						{/if}
						<div class="branch-section-label">Branches</div>
						{#each filteredBranches as branch}
							<button
								type="button"
								class="branch-item"
								onclick={() => selectBranch(branch)}
							>
								<GitBranch size={13} strokeWidth={1.5} />
								<span class="branch-item-name">{branch.remote ? branch.name.replace(/^[^\/]+\//, '') : branch.name}</span>
								<span class="branch-location-badge" class:remote={branch.remote}>
									{branch.remote ? 'remote' : 'local'}
								</span>
							</button>
						{/each}
					{/if}

					<!-- Empty state -->
					{#if filteredWorktrees.length === 0 && staleWorktrees.length === 0 && filteredBranches.length === 0}
						<p class="branch-empty">No branches available</p>
					{/if}

					<div class="branch-divider"></div>
					<button type="button" class="branch-item create-branch-item" onclick={openCreateModal}>
						<Plus size={13} strokeWidth={1.5} />
						<span class="branch-item-name">New branch...</span>
					</button>
				{/if}
{/snippet}

{#if line}
	{#if isGitRepo}
		<button type="button" role="switch" class="where-tok where-fork" aria-checked={worktreeOn} title={worktreeWords} onclick={toggleWorktree}
		><span class="ctl-switch" aria-hidden="true"></span><span>Worktree</span></button>
	{/if}
	{#if worktreeOn}
		<span class="where-branch" bind:this={dropdownRef}><button bind:this={branchTriggerRef} type="button" class="where-tok" onclick={toggleDropdown} data-pending={branchPending || undefined} title={branchPending ? undefined : isAutoMode ? baseBranch : currentBranch}
			aria-label={branchPending ? 'Worktree branch: loading' : `Worktree branch: ${isAutoMode ? `a new branch from ${baseBranch}` : currentBranch}`}
			aria-haspopup="dialog" aria-expanded={showBranchDropdown}
		>{#if branchPending}<span class="branch-pending" aria-hidden="true"></span>{:else}<span>{isAutoMode ? `From ${baseBranch}` : `On ${currentBranch}`}</span>{/if}<ChevronDown size={16} strokeWidth={1.75} aria-hidden="true" /></button>{#if showBranchDropdown}<div
			class="branch-dropdown" role="dialog" aria-label="Worktree branch" bind:this={branchMenuRef} use:menuHost={branchMenuHost}>{@render branchMenu()}</div>{/if}</span>
	{:else}
		{@render checkoutBranch?.()}
	{/if}
{:else if sentence}
<!-- The new-session row: the parent supplies the project as `between`. The
     worktree switch comes before the branch word, so pressing it never moves
     it: only the word after it changes (product review 2026-12-02). -->
{@render between?.()}
{#if isGitRepo}
	<button
		type="button"
		class="sentence-tok"
		aria-pressed={worktreeOn}
		onclick={toggleWorktree}
		aria-label={worktreeOn ? 'Runs in a worktree. Switch to the main checkout' : 'Runs in the main checkout. Switch to a worktree'}
		title={worktreeOn ? 'Runs in an isolated git worktree. Click for the main checkout.' : 'Runs in the main checkout. Click for an isolated worktree.'}
	><WorktreeGlyph on={worktreeOn} /><span class="sentence-tok-label">Worktree</span></button>
{/if}
{#if $activeSession.worktreeIntent === 'worktree'}
	<span class="branch-selector sentence-part" bind:this={dropdownRef}><button
		bind:this={branchTriggerRef}
		type="button"
		class="sentence-tok"
		class:open={showBranchDropdown}
		onclick={toggleDropdown}
		data-pending={branchPending || undefined}
		aria-label={branchPending ? 'Worktree branch: loading' : `Worktree branch: ${isAutoMode ? `a new branch from ${baseBranch}` : currentBranch}`}
		aria-haspopup="dialog"
		aria-expanded={showBranchDropdown}
		title={branchPending ? undefined : isAutoMode ? `A new branch from ${baseBranch}, named from your message.` : `Branch: ${currentBranch}`}
	><GitBranch size={14} strokeWidth={1.75} aria-hidden="true" />{#if branchPending}<span class="sentence-tok-label branch-pending" aria-hidden="true"></span>{:else}<span class="sentence-tok-label">{isAutoMode ? `New branch from ${baseBranch}` : currentBranch}</span>{/if}</button>{#if showBranchDropdown}<div
			class="branch-dropdown sentence-menu"
			role="dialog"
			aria-label="Worktree branch"
			bind:this={branchMenuRef}
			use:floatingMenu={{ anchor: branchTriggerRef, align: 'start' }}
		>{@render branchMenu()}</div>{/if}</span>
{:else}
	{@render checkoutBranch?.()}
{/if}
{:else}
<div class="execution-mode-bar" class:sheet-mode={sheetMode}>
	<div class="mode-bar-row">
		<!-- Runner chip: this device or another worker. Opens an upward menu
		     listing every worker as a radio row (WorkerMenuList, shared with the
		     active session's runner menu). The worktree modifier is its own
		     checkbox chip further along the row. -->
		<div class="mode-selector" bind:this={modeDropdownRef}>
			<button
				type="button"
				class="ctx-chip mode-trigger"
				class:open={showModeDropdown}
				onclick={toggleModeDropdown}
				title={deviceIntent ? `Run this session on ${deviceIntent.name}` : 'Run this session on this device'}
				aria-label="Runner: {deviceIntent ? workerDisplayName(deviceIntent.name) : selfName}{deviceIntentOnline === false ? ' (offline)' : ''}"
				aria-haspopup="menu"
				aria-expanded={showModeDropdown}
			>
				<!-- The dot replaces the icon; the phone sheet's rows keep their glyph. -->
				{#if !sheetMode && deviceIntentOnline !== null}
					<WorkerStatusDot online={deviceIntentOnline} />
				{:else if deviceIntentOnline === false}
					<MonitorOff size={12} strokeWidth={1.6} />
				{:else if deviceIntent}
					<Server size={12} strokeWidth={1.6} />
				{:else}
					<Monitor size={12} strokeWidth={1.6} />
				{/if}
				<span class="ctx-chip-label mode-trigger-label">{deviceIntent ? workerDisplayName(deviceIntent.name) : selfName}</span>
				<ChevronDown size={12} strokeWidth={1.5} />
			</button>

			{#if showModeDropdown}
				<!-- One flat list of workers, the same rows the active session's
				     runner menu shows: this worker first, then every peer. Picking
				     a peer stamps the new session with that runner's ownership. -->
				<div use:keepInViewport use:menuHost={runnerMenuHost} bind:this={modeMenuRef} class="mode-dropdown branch-dropdown" role="menu" aria-label="Runner selection">
					<WorkerMenuList
						items={runnerRows}
						role="menuitemradio"
						loading={installsLoading && peers.length === 0 && !installsFailed}
						error={installsFailed ? 'Could not load workers. Try again.' : null}
						onRetry={loadInstalls}
						emptyText={!installsLoading && peers.length === 0 ? 'No other workers available.' : null}
						onSelect={selectRunnerRow}
					/>
				</div>
			{/if}
		</div>

		<!-- Repository chip and, in local mode, the checkout branch chip — owned
		     by the parent row so they can sit between the runner and the worktree
		     chips. -->
		<div class="branch-wt-row">
		{@render between?.()}

		<!-- Branch selector (shown when worktree mode active) -->
		{#if $activeSession.worktreeIntent === 'worktree'}
			<div class="branch-selector" bind:this={dropdownRef}>
			<button
				type="button"
				class="ctx-chip branch-trigger"
				class:auto-mode={isAutoMode}
				class:open={showBranchDropdown}
				onclick={toggleDropdown}
				data-pending={branchPending || undefined}
				aria-label={branchPending ? 'Worktree branch: loading' : `Worktree branch: ${branchChipLabel}`}
				aria-haspopup="menu"
				aria-expanded={showBranchDropdown}
				title={branchPending ? undefined : isAutoMode ? `Auto from ${baseBranch}. Branch will be auto-generated from your message.` : `Current branch: ${currentBranch}`}
			>
				<GitBranch size={12} strokeWidth={1.6} />
				{#if branchPending}<span class="ctx-chip-label branch-name branch-pending" aria-hidden="true"></span>{:else}<span class="ctx-chip-label branch-name">{branchChipLabel}</span>{/if}
				<ChevronDown size={12} strokeWidth={1.5} />
			</button>

			{#if showBranchDropdown}
				<div class="branch-dropdown">
					{@render branchMenu()}
				</div>
			{/if}
		</div>

		{/if}

		<!-- Worktree modifier: a checkbox chip. Orthogonal to the runner choice
		     (D7) and only offered for a git repository. -->
		{#if isGitRepo}
			<label class="ctx-chip wt-chip" title="Run in an isolated git worktree.">
				<input type="checkbox" checked={worktreeOn} onchange={toggleWorktree} />
				{#if sheetMode}<FolderGit2 size={16} aria-hidden="true" />{/if}
				{#if !sheetMode}<span class="ctx-chip-cb" class:checked={worktreeOn} aria-hidden="true"><WorktreeGlyph on={worktreeOn} /></span>{/if}
				<span class="ctx-chip-label">Worktree</span>
				{#if sheetMode}<span class="ctx-chip-cb ctl-switch" class:checked={worktreeOn} aria-hidden="true"></span>{/if}
			</label>
		{/if}
		</div>
	</div>

	<!-- Error shown below the pills row so it doesn't overflow on mobile -->
	{#if $activeSession.worktreeIntent === 'worktree' && worktreeError}
		<div class="wt-error-row">
			<Banner severity="error" message={worktreeError} dismissible onDismiss={() => { activeSession.clearWorktreeError(); }} />
		</div>
	{/if}
</div>
{/if}

<CreateBranchModal
	open={showCreateModal}
	onClose={() => showCreateModal = false}
	onCreated={handleBranchCreated}
/>

<style>
	/* There is no standalone bar any more: this component renders inline in the
	   ContextPillBar, which is now the composer island's top pill row. It flows as
	   a pill group next to the agent pill — the mode/device pill plus, in worktree
	   mode, the merged Auto/branch chip. align-self keeps the row vertically
	   centered against the agent pill; the optional error wraps underneath (the
	   pill row wraps, so a full-width banner drops to its own line). */
	.execution-mode-bar {
		position: relative;
		z-index: 10;
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		align-self: center;
		gap: 6px;
		min-width: 0;
		max-width: 100%;
		overflow: visible;
	}

	.sentence-part { display: inline-flex; position: static; }
	/* The branch word before its final value: one quiet bar of one width. */
	.branch-pending {
		display: inline-block;
		width: 7.5rem;
		height: 0.625rem;
		border-radius: 999px;
		background: color-mix(in oklch, var(--muted-foreground) 18%, transparent);
	}
	/* floatingMenu owns its position; it drops down from the word. */
	.branch-dropdown.sentence-menu {
		background: var(--popover);
		animation-name: branchDropdownDown;
	}
	@keyframes branchDropdownDown {
		from { opacity: 0; transform: translateY(-4px); }
		to { opacity: 1; transform: translateY(0); }
	}

	.execution-mode-bar.sheet-mode {
		display: contents;
		z-index: auto;
		width: 100%;
		align-items: stretch;
		align-self: stretch;
	}

	.sheet-mode .mode-bar-row {
		display: contents;
		width: 100%;
		flex-direction: column;
		align-items: stretch;
		gap: 8px;
	}

	.branch-wt-row {
		display: contents;
	}

	.sheet-mode .branch-wt-row {
		grid-column: 1 / -1;
		display: grid;
		/* The repository snippet spans both columns; branch and worktree share
		   the next row without competing with a full-width repository chip. */
		grid-template-columns: minmax(0, 1fr) auto;
		align-items: start;
		gap: 8px;
		min-width: 0;
		width: 100%;
	}

	.sheet-mode .mode-selector {
		position: relative;
		width: 100%;
	}

	.sheet-mode .branch-wt-row .branch-selector,
	.sheet-mode .branch-wt-row :global(.branch-selector) {
		position: relative;
		grid-column: 1;
		min-width: 0;
		width: auto;
	}

	.sheet-mode .mode-trigger,
	.sheet-mode .branch-trigger {
		width: 100%;
		height: 44px;
		padding: 0 12px;
		gap: 8px;
		border: 1px solid var(--border-subtle);
		border-radius: var(--composer-control-radius, 12px);
		background: var(--composer-control-bg, color-mix(in oklch, var(--muted) 55%, var(--card)));
		font-size: 0.8rem;
	}

	.sheet-mode .wt-chip {
		grid-column: 2;
		width: auto;
		height: 44px;
		padding: 0 12px;
		gap: 8px;
		border: 1px solid var(--border-subtle);
		border-radius: var(--composer-control-radius, 12px);
		background: var(--composer-control-bg, color-mix(in oklch, var(--muted) 55%, var(--card)));
		font-size: 0.8rem;
	}

	.sheet-mode .mode-trigger-label,
	.sheet-mode .branch-name {
		flex: 1;
		max-width: none;
		text-align: left;
	}

	.sheet-mode .branch-dropdown,
	.sheet-mode .mode-dropdown {
		position: static;
		width: 100%;
		min-width: 0;
		max-width: none;
		max-height: min(180px, calc(var(--app-viewport-height, 100dvh) * 0.28));
		touch-action: pan-y;
		overscroll-behavior: contain;
		margin-top: 6px;
	}

	/* The staged chip row's layout never reads the branch name.

	   Between Send and the session binding, the branch chip turns from "Auto
	   from main" into the generated name. When any width in this row came from
	   that text, the row broke its lines differently and the composer jumped
	   34px for that moment. So every width here comes from the container or
	   from text that does not change across Send:
	   - The bar takes all the room the agent chip leaves (`flex: 1 1 0`, not
	     its content width), and the row fills the bar. The agent keeps its own
	     width unless the bar would drop below half the row.
	   - The branch chip is a slot: an 88px basis that grows to a fixed cap. The
	     name ellipsizes inside it (full name in its title). Its width, its line
	     and where the row breaks are the same for any name.
	   - The repository chip has the same 88px basis and grows to its own name,
	     which Send does not change. The runner and Worktree keep their width,
	     each capped at the row so one alone on a line never pokes out.
	   A composer too narrow for the bases wraps, and each chip keeps at least
	   its basis (icon, a few characters, chevron), so nothing collapses or
	   overlaps. The phone sheet's rows (`display: contents`) lay out on their
	   own grid, so none of this applies there. */
	.execution-mode-bar:not(.sheet-mode) {
		flex: 1 1 0;
		min-width: 50%;
	}

	/* The slot cap is the label's own 180px allowance (`.branch-name`) plus the
	   chip's fixed chrome: 8px + 8px padding, the 14px branch icon, two 6px
	   gaps and the 12px chevron pulled in by 2px = 52px. The cap only limits
	   growth; lines break on the 88px basis, so it never moves a wrap. */
	.mode-bar-row {
		--chip-floor: 88px;
		--branch-slot-max: 232px;
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 6px;
		min-width: 0;
		max-width: 100%;
	}

	.execution-mode-bar:not(.sheet-mode) > .mode-bar-row {
		align-self: stretch;
	}

	.execution-mode-bar:not(.sheet-mode) .mode-bar-row :global(.workspace-selector),
	.execution-mode-bar:not(.sheet-mode) .mode-bar-row :global(.branch-selector) {
		display: flex;
		flex: 1 0 var(--chip-floor);
		min-width: 0;
		max-width: max-content;
	}

	/* After the rule above (same specificity): the cap is a constant, never the
	   name's max-content, so a short name can't pull the slot below its basis. */
	.execution-mode-bar:not(.sheet-mode) .mode-bar-row :global(.branch-selector) {
		max-width: min(var(--branch-slot-max), 100%);
	}

	.execution-mode-bar:not(.sheet-mode) .mode-bar-row :global(.workspace-selector > .ctx-chip),
	.execution-mode-bar:not(.sheet-mode) .mode-bar-row :global(.branch-selector > .ctx-chip) {
		flex: 1 1 auto;
		min-width: 0;
	}

	.execution-mode-bar:not(.sheet-mode) .mode-bar-row .wt-chip {
		flex: none;
		max-width: 100%;
	}

	/* Runner chip — `.ctx-chip` (app.css) carries the look. */
	.mode-selector {
		position: relative;
		flex-shrink: 0;
		min-width: 0;
		max-width: 100%;
	}

	.mode-trigger :global(svg) {
		flex-shrink: 0;
		color: var(--subtle-foreground);
	}

	.mode-trigger-label {
		max-width: min(160px, 40vw);
	}

	/* Mode dropdown — reuses .branch-dropdown visuals; anchored to the pill's left
	   edge (it's the leftmost pill) and opens upward like the branch dropdown. */
	/* Branch selector */
	.branch-selector {
		position: relative;
		min-width: 0;
	}

	.branch-trigger :global(svg) {
		flex-shrink: 0;
		color: var(--subtle-foreground);
	}

	/* "Auto": no branch staged yet — the name is generated from the first
	   message, so the chip reads as a placeholder rather than a choice. */
	.branch-trigger.auto-mode .branch-name {
		font-style: italic;
	}

	.branch-name {
		max-width: min(180px, 40vw);
	}

	/* Branch dropdown */
	.branch-dropdown {
		position: absolute;
		bottom: calc(100% + 6px);
		right: 0;
		min-width: 240px;
		max-width: calc(100vw - 24px);
		max-height: 300px;
		overflow-y: auto;
		background: var(--card);
		border: 1px solid var(--border);
		border-radius: var(--radius);
		box-shadow: var(--shadow-l);
		padding: 4px;
		z-index: 100;
		animation: branchDropdown 120ms cubic-bezier(0.16, 1, 0.3, 1);
	}

	/* Runner menu: the same surface as the active session's runner menu
	   (ContextPillBar `.runner-dropdown`), so the two pickers read as one
	   control. It must come AFTER `.branch-dropdown`: the menu carries both
	   classes at equal specificity, so source order decides. The sheet-mode
	   and phone rules further down still win (higher specificity / later). */
	.mode-dropdown {
		left: 0;
		right: auto;
		min-width: 220px;
		max-width: min(320px, calc(100vw - 24px));
		max-height: 320px;
		background: var(--popover);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
		border: 1px solid var(--menu-border);
	}

	@keyframes branchDropdown {
		from {
			opacity: 0;
			transform: translateY(4px);
		}
		to {
			opacity: 1;
			transform: translateY(0);
		}
	}

	.branch-item {
		display: flex;
		align-items: center;
		gap: 8px;
		width: 100%;
		padding: 8px 10px;
		background: transparent;
		border: none;
		border-radius: var(--menu-row-radius);
		color: var(--foreground);
		font-size: 13px;
		cursor: pointer;
		text-align: left;
		transition: background-color 120ms ease;
		min-height: var(--menu-row);
	}

	.branch-item:hover:not(:disabled) {
		background: var(--hover-overlay);
	}

	.branch-item:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}

	.branch-item:active:not(:disabled) { background: var(--selection-bg); }
	.branch-item:disabled { cursor: not-allowed; opacity: 0.8; }
	.stale-worktree { border-left: 2px solid var(--warning); margin: 6px 4px; }
	.stale-detail {
		margin: 0;
		padding: 0 10px 8px;
		font-size: 0.6875rem;
		line-height: 1.5;
		color: var(--muted-foreground);
		overflow-wrap: anywhere;
	}
	@media (max-width: 480px) { .branch-item { min-height: 44px; } }
	@media (prefers-reduced-motion: reduce) { .branch-dropdown { animation: none; } }

	.branch-item.active {
		background: var(--selection-bg);
		color: var(--selection-text);
	}

	.branch-item :global(svg) {
		color: var(--muted-foreground);
		flex-shrink: 0;
	}

	.branch-item.active :global(svg) {
		color: var(--selection-text);
	}

	.branch-item-name {
		flex: 1;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}

	.dirty-badge {
		font-size: 0.625rem;
		font-weight: 600;
		color: var(--warning);
		padding: 1px 4px;
		background: color-mix(in oklch, var(--warning) 15%, transparent);
		border-radius: 4px;
	}

	.broken-badge {
		font-size: 0.625rem;
		font-weight: 600;
		color: var(--destructive);
		padding: 1px 4px;
		background: color-mix(in oklch, var(--destructive) 15%, transparent);
		border-radius: 4px;
	}

	.branch-empty {
		padding: 12px;
		text-align: center;
		color: var(--muted-foreground);
		font-size: 0.75rem;
	}

	.branch-section-label {
		padding: 6px 10px 2px;
		font-size: 0.625rem;
		font-weight: 600;
		text-transform: uppercase;
		letter-spacing: 0.05em;
		color: var(--muted-foreground);
	}

	.branch-location-badge {
		font-size: 0.5625rem;
		font-weight: 500;
		padding: 1px 5px;
		border-radius: 4px;
		background: color-mix(in oklch, var(--muted-foreground) 15%, transparent);
		color: var(--muted-foreground);
	}

	.branch-location-badge.remote {
		background: color-mix(in oklch, var(--info) 15%, transparent);
		color: var(--info);
	}

	/* Error banner - displayed below the pills row */
	.wt-error-row {
		width: 100%;
		display: flex;
		justify-content: center;
		padding: 0 8px;
	}

	/* Loading state */
	.branch-loading {
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 6px;
		padding: 12px;
		color: var(--muted-foreground);
		font-size: 0.75rem;
	}

	.branch-loading :global(svg) {
		color: var(--primary);
	}

	/* Divider */
	.branch-divider {
		height: 1px;
		background: var(--border);
		margin: 4px 0;
	}

	/* Auto mode item */
	.auto-item :global(svg) {
		color: var(--primary);
	}

	.auto-hint {
		font-size: 0.5625rem;
		font-weight: 500;
		padding: 1px 5px;
		border-radius: 4px;
		background: color-mix(in oklch, var(--primary) 12%, transparent);
		color: var(--primary);
	}

	/* Create branch item */
	.create-branch-item {
		color: var(--primary) !important;
	}

	.create-branch-item :global(svg) {
		color: var(--primary) !important;
	}

	/* Animate spin for loader */
	:global(.animate-spin) {
		animation: spin 1s linear infinite;
	}

	@keyframes spin {
		from { transform: rotate(0deg); }
		to { transform: rotate(360deg); }
	}

	/* Mobile: tighter branch name limit + viewport-bounded dropdowns */
	@media (max-width: 639px) {
		.branch-name {
			max-width: min(120px, 30vw);
		}

		/* Branch dropdown can hold long branch names, so reanchor it to the
		   (relatively-positioned) .execution-mode-bar and stretch it edge-to-edge
		   within the viewport. The bar is wider in worktree mode (mode + branch
		   pills), which is the only state this dropdown appears in. */
		.branch-selector {
			position: static;
		}

		.branch-dropdown {
			left: 12px;
			right: 12px;
			min-width: 0;
			max-width: none;
		}

		/* Runner menu: keep it anchored to its OWN trigger (.mode-selector stays
		   position: relative), not the shrink-wrapped .execution-mode-bar the
		   shared .branch-dropdown rule above uses — that collapsed it to a
		   sliver. Same anchoring and width as the active session's runner menu
		   (left edge of the chip, 220px floor); keepInViewport shifts it back on
		   screen if it would overflow. */
		.mode-dropdown {
			left: 0;
			right: auto;
			width: auto;
			min-width: 220px;
			max-width: calc(100vw - 24px);
		}
	}

	/* Reduced motion */
	@media (prefers-reduced-motion: reduce) {
		.branch-dropdown,
		:global(.animate-spin) {
			animation: none;
		}
	}
</style>
