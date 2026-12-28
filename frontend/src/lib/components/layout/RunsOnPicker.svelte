<script lang="ts">
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import { ChevronDown, Monitor } from 'lucide-svelte';
	import WorkerStatusDot from '$lib/components/ui/WorkerStatusDot.svelte';
	/**
	 * RunsOnPicker — the worker control in the new-session row ("Runs on
	 * <worker> in …", NewChatStart). The trigger is the worker's name as
	 * a quiet label led by its status dot, as in the row under a running chat,
	 * and the menu drops down centred under it.
	 *
	 * Where a NEW session runs: this worker (the default) or another approved
	 * worker. It is the same choice and the same rows as the runner chip
	 * (ExecutionModeBar / WorkerMenuList): it sets `deviceIntent`, which the
	 * first send carries as `target_instance_id`. A session without a project
	 * can run on any online worker; with a project, workers that cannot run it
	 * are greyed with the reason (the cluster git-state eligibility map, fail
	 * open).
	 *
	 * With cross-worker project sync (the projects overview answers), each row
	 * says "ready", "not set up · set up" or "offline", and a worker without
	 * the project stays selectable (also with a worktree): the composer's
	 * "Set up & send" sets it up there first. Only offline or unapproved
	 * workers are blocked then.
	 */
	import { tick, untrack } from 'svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { getClusterGitState, type Install } from '$lib/api/installs';
	import { workerInstalls, refreshWorkerPresence, watchWorkerPresence, presenceOf } from '$lib/stores/worker-presence';
	import { loadProjectsOverview, projectsOverview, projectsOverviewSupported } from '$lib/stores/projects-overview';
	import {
		peerRunners, checkoutEligibility, isBlockedForNewChat, newChatRowNote, newChatRowTitle, overviewRowFor
	} from './execution-mode-eligibility';
	import WorkerMenuList, { type WorkerMenuRow } from '$lib/components/ui/WorkerMenuList.svelte';
	import { floatingMenu } from '$lib/components/ui/floating-menu';
	import { menuHost as hostMenu } from '$lib/components/ui/menu-host';
	import { closeDropdown, openDropdown, openHeaderDropdown } from '$lib/stores/header-dropdowns';
	import { isAdmin } from '$lib/stores/auth.svelte';
	import { ownerAgent } from '$lib/stores/agent.svelte';
	import { openSessionFromList } from '$lib/services/session-navigation';
	import { notify } from '$lib/stores/notifications';
	import { getErrorMessage } from '$lib/api/client';

	const LOCAL_ROW_ID = '__local__';

	interface Props {
		/** The phone sheet's stacked row, with its menu on the sheet's own page. */
		sheetMode?: boolean;
		menuHost?: HTMLElement | null;
		/** The New chat page: the worker's name alone, beside the branch and the worktree. Its menu opens as in `sheetMode`. */
		line?: boolean;
		/** A worker was picked. */
		onPicked?: () => void;
	}
	let { sheetMode: sheetRow = false, menuHost = null, line = false, onPicked }: Props = $props();
	const sheetMode = $derived(sheetRow || line);

	let open = $state(false);
	let triggerRef = $state<HTMLButtonElement | null>(null);
	let wrapRef = $state<HTMLDivElement | null>(null);
	let loading = $state(false);
	let failed = $state(false);
	let eligibility = $state<Record<string, boolean> | null>(null);

	const installs = $derived<Install[]>(failed ? [] : ($workerInstalls ?? []));
	const peers = $derived(peerRunners(installs));
	const selfName = $derived(selfWorkerName(installs));
	const intent = $derived($activeSession.deviceIntent);
	const worktreeOn = $derived($activeSession.worktreeIntent === 'worktree');
	const hasProject = $derived(!!($activeSession.project || $activeSession.projectV2Id));
	const label = $derived(intent ? workerDisplayName(intent.name) : selfName);
	const online = $derived.by((): boolean | null => (intent ? presenceOf(installs, [intent.id]) : true));
	// The picked project's per-worker state, when this worker can set projects up elsewhere.
	const syncRow = $derived(hasProject && $projectsOverviewSupported === true
		? overviewRowFor($projectsOverview, { project: $activeSession.project || null, projectV2Id: $activeSession.projectV2Id })
		: undefined);
	const selfInstall = $derived(installs.find((i) => i.is_self) ?? null);
	const selfNote = $derived(syncRow && selfInstall ? newChatRowNote(selfInstall, null, syncRow) : null);

	// Keep presence fresh while the menu is open or a peer is picked.
	const watching = $derived(open || !!intent);
	$effect(() => {
		if (!watching) return;
		return watchWorkerPresence();
	});
	$effect(() => {
		if ($workerInstalls) untrack(() => { failed = false; });
	});
	// The worker list names this worker; load it once so the chip says so.
	$effect(() => {
		if (!$workerInstalls) void refreshWorkerPresence().catch(() => {});
	});

	async function load() {
		loading = true;
		const projectId = $activeSession.project;
		const projectV2Id = $activeSession.projectV2Id;
		const gitState = (projectId || projectV2Id)
			? getClusterGitState(projectV2Id ? null : projectId || null, projectV2Id || null).catch(() => null)
			: Promise.resolve(null);
		// The per-worker project state rides along; it never blocks the list.
		if (projectId || projectV2Id) void loadProjectsOverview();
		try {
			await refreshWorkerPresence();
			failed = false;
		} catch {
			failed = true;
		} finally {
			loading = false;
		}
		eligibility = checkoutEligibility(await gitState);
	}

	const rows = $derived<WorkerMenuRow[]>([
		{
			id: LOCAL_ROW_ID, label: selfName, online: true, disabled: false,
			title: selfNote === 'not set up · set up' && syncRow
				? `${syncRow.name} isn't on ${selfName} yet — it's set up here when you send`
				: 'Run this session on this worker',
			note: selfNote,
			noteAction: selfNote === 'not set up · set up',
			checked: !intent
		},
		...peers.map((install): WorkerMenuRow => ({
			id: install.id,
			label: workerDisplayName(install.device_name),
			online: install.online,
			disabled: isBlockedForNewChat(install, worktreeOn, hasProject ? eligibility : null, syncRow),
			title: newChatRowTitle(install, worktreeOn, hasProject ? eligibility : null, syncRow),
			note: newChatRowNote(install, hasProject ? eligibility : null, syncRow),
			noteAction: newChatRowNote(install, hasProject ? eligibility : null, syncRow) === 'not set up · set up',
			checked: intent?.id === install.id
		}))
	]);

	let menuRef = $state<HTMLDivElement | null>(null);

	/** The menu's rows (workers, then Retry), in order. */
	function menuItems(): HTMLButtonElement[] {
		return Array.from(menuRef?.querySelectorAll<HTMLButtonElement>('[role^="menuitem"]:not(:disabled)') ?? []);
	}

	/** Roving tabindex: only the focused row is in the Tab order. */
	function focusItem(target: HTMLButtonElement | undefined, preventScroll = false) {
		if (!target) return;
		for (const el of menuItems()) el.tabIndex = el === target ? 0 : -1;
		target.focus({ preventScroll });
	}

	async function focusOnOpen() {
		await tick();
		const list = menuItems();
		// In the phone sheet the menu is on a page still sliding in from off
		// screen: scrolling it into view would shift the whole sheet sideways.
		focusItem(list.find((el) => el.getAttribute('aria-checked') === 'true') ?? list[0], sheetMode);
	}

	// In the sheet, its page's Back closes this menu through the shared coordinator.
	$effect(() => {
		if (sheetMode && open && $openHeaderDropdown !== 'sheet-new-runner') open = false;
	});

	function toggle() {
		open = !open;
		if (sheetMode) {
			if (open) openDropdown('sheet-new-runner');
			else closeDropdown('sheet-new-runner');
		}
		if (open) {
			void load();
			if ($isAdmin) void ownerAgent.refresh();
			void focusOnOpen();
		}
	}

	// "Start your agent on <worker>" (#2261): only once this worker has said
	// no agent exists, so a slow first answer never offers a start the server
	// would turn into "already exists". It is an action, not a worker choice:
	// it never changes the pick, and starts the agent on the worker shown.
	const offerAgent = $derived($isAdmin && ownerAgent.loaded && !ownerAgent.current);

	async function startAgent() {
		if (ownerAgent.starting) return;
		// Always the worker the menu names: with no id the server picks an
		// always-on worker itself, which may not be this one (or none exists).
		const target = intent?.id ?? selfInstall?.id ?? null;
		closeMenu(false);
		try {
			const agent = await ownerAgent.start(target);
			// As a pick from a chat list: open overlays (the phone's panel)
			// leave first, and Back returns to New chat.
			if (agent.conversation_session_id) openSessionFromList(agent.conversation_session_id);
		} catch (e) {
			notify.error(getErrorMessage(e, 'Your agent could not be started.'));
		}
	}

	function closeMenu(focusTrigger: boolean) {
		open = false;
		if (sheetMode) closeDropdown('sheet-new-runner');
		if (focusTrigger) triggerRef?.focus();
	}

	/** Arrow keys and Home/End move between rows; Tab leaves and closes. */
	function onMenuKeydown(e: KeyboardEvent) {
		const list = menuItems();
		if (!list.length) return;
		const at = list.indexOf(document.activeElement as HTMLButtonElement);
		if (e.key === 'ArrowDown') {
			e.preventDefault();
			focusItem(list[(at + 1) % list.length]);
		} else if (e.key === 'ArrowUp') {
			e.preventDefault();
			focusItem(list[(at - 1 + list.length) % list.length]);
		} else if (e.key === 'Home') {
			e.preventDefault();
			focusItem(list[0]);
		} else if (e.key === 'End') {
			e.preventDefault();
			focusItem(list[list.length - 1]);
		} else if (e.key === 'Tab') {
			closeMenu(false);
		}
	}

	// Rows arrive after the open (the worker list loads): keep exactly one of
	// them in the Tab order once they render.
	$effect(() => {
		// The start entry comes and goes (and disables while starting) too.
		void rows;
		void offerAgent;
		void ownerAgent.starting;
		if (!open) return;
		void tick().then(() => {
			const list = menuItems();
			// A freshly rendered button starts in the Tab order (tabIndex 0).
			if (list.length && list.filter((el) => el.tabIndex === 0).length !== 1) {
				const pick = list.find((el) => el === document.activeElement) ?? list.find((el) => el.getAttribute('aria-checked') === 'true') ?? list[0];
				for (const el of list) el.tabIndex = el === pick ? 0 : -1;
			}
		});
	});

	function select(row: WorkerMenuRow) {
		if (row.id === LOCAL_ROW_ID) {
			activeSession.setDeviceIntent(null);
		} else {
			const install = peers.find((i) => i.id === row.id);
			if (!install || isBlockedForNewChat(install, worktreeOn, hasProject ? eligibility : null, syncRow)) return;
			activeSession.setDeviceIntent({ id: install.id, name: install.device_name });
		}
		closeMenu(false);
		onPicked?.();
	}

	function onWindowClick(e: MouseEvent) {
		const target = e.target as Node;
		if (open && wrapRef && !wrapRef.contains(target) && !menuRef?.contains(target)) open = false;
	}
	function onKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape' && open) { e.preventDefault(); closeMenu(true); }
	}
</script>

<svelte:window onclick={onWindowClick} onkeydown={onKeydown} />

<div class="runs-on-wrap" bind:this={wrapRef}>
	<button
		bind:this={triggerRef}
		type="button"
		class={line ? 'where-tok where-worker' : sheetMode ? 'ctx-chip runner' : 'sentence-tok'}
		class:open
		onclick={toggle}
		aria-haspopup="menu"
		aria-expanded={open}
		aria-label="Runs on {label}{online === false ? ' (offline)' : ''}"
		title={intent ? `This session will run on ${intent.name}` : 'This session will run on this worker'}
	>{#if line}{#if online === false}<WorkerStatusDot {online} />{/if}<span>{label}</span><ChevronDown size={16} strokeWidth={1.75} aria-hidden="true" />{:else}{#if sheetMode || online === null}<Monitor size={sheetMode ? 16 : 14} strokeWidth={1.75} aria-hidden="true" />{:else}<WorkerStatusDot {online} />{/if}<span class={sheetMode ? 'ctx-chip-label' : 'sentence-tok-label'}>{label}</span>{/if}</button>
	{#if open}
		<!-- Floats to <body>: the hero is its own stacking context, so an
		     in-place menu painted under the composer below it. -->
		<div
			class="runs-on-menu"
			role="menu"
			tabindex="-1"
			aria-label="Where this session runs"
			bind:this={menuRef}
			onkeydown={onMenuKeydown}
			use:hostMenu={sheetMode ? menuHost : null}
			use:floatingMenu={{ anchor: triggerRef, align: 'start', enabled: !sheetMode }}
		>
			<WorkerMenuList
				items={rows}
				role="menuitemradio"
				loading={loading && peers.length === 0 && !failed}
				error={failed ? 'Could not load workers. Try again.' : null}
				onRetry={load}
				emptyText={!loading && peers.length === 0 ? 'No other workers available.' : null}
				onSelect={select}
			/>
			{#if offerAgent}
				<div class="agent-sep" role="separator"></div>
				<button
					type="button"
					class="agent-start"
					role="menuitem"
					data-agent-start
					disabled={ownerAgent.starting}
					onclick={startAgent}
				>Start your agent on {label}</button>
			{/if}
		</div>
	{/if}
</div>

<style>
	/* The look is `.sentence-tok` (app.css). */
	/* inline-flex: the markup's own whitespace never shows beside the word. */
	.runs-on-wrap { display: inline-flex; }
	.runs-on-wrap:has(.ctx-chip) { display: flex; width: 100%; }
	.runs-on-menu:focus { outline: none; }
	/* Position, z-index and the viewport cap come from floatingMenu. */
	.runs-on-menu {
		min-width: 220px;
		max-width: min(320px, calc(100vw - 24px));
		padding: 6px;
		background: var(--popover);
		border: 1px solid var(--menu-border);
		border-radius: var(--menu-radius);
		box-shadow: var(--menu-shadow);
		animation: runs-on-in 150ms cubic-bezier(0.16, 1, 0.3, 1);
	}
	.runs-on-menu:global([data-placement='top']) { animation-name: runs-on-in-up; }
	/* The menu's divider; below it an action, so no status dot and no check. */
	.agent-sep { height: 1px; margin: 4px 0; background: var(--border-subtle); }
	.agent-start {
		display: flex;
		align-items: center;
		width: 100%;
		min-height: var(--menu-row);
		padding: 7px 10px;
		background: transparent;
		border: none;
		border-radius: var(--menu-row-radius);
		color: var(--foreground);
		font-size: 13px;
		text-align: left;
		cursor: pointer;
		transition: background-color 120ms ease;
	}
	.agent-start:hover:not(:disabled) { background: var(--hover-overlay); }
	.agent-start:active:not(:disabled) { background: var(--selection-bg); }
	.agent-start:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.agent-start:disabled { cursor: progress; opacity: 0.6; }
	@keyframes runs-on-in { from { opacity: 0; transform: translateY(-4px) scale(0.98); } }
	@keyframes runs-on-in-up { from { opacity: 0; transform: translateY(4px) scale(0.98); } }
	@media (prefers-reduced-motion: reduce) {
		.runs-on-menu { animation: none; }
	}
</style>
