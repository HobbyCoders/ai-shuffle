<script lang="ts">
	/**
	 * The middle of the phone composer's control row
	 * (docs/specs/phone-chat-controls.md): the chat's tools on the left, Setup on
	 * the right. Attach sits before it, the mic and the circle after it.
	 *
	 * The tools are the desktop composer's, one tap each: Browser and Terminal
	 * toggle their panels, Vault opens its panel (shown, as on desktop, only once
	 * the chat has a request, access or a saved sign-in), and Tasks opens the list
	 * of running tasks and watches while there are any.
	 *
	 * Setup reads as the model that runs and its effort ("Sonnet 5.5 · Medium").
	 * Beside too many tools the effort goes first, then the name for an icon.
	 * Its accessible name also carries the agent, worker, project, branch and
	 * permission; its sheet changes them all. Bypass and Away change what happens
	 * without the person, so they mark the button.
	 */
	import { tick, untrack } from 'svelte';
	import { Globe, ListChecks, Moon, ShieldOff, SlidersHorizontal, SquareTerminal, Vault } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, profiles, projects, sessions } from '$lib/stores/app-data.svelte';
	import { gitStatus } from '$lib/stores/git.svelte';
	import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
	import { vaultSummary } from '$lib/stores/vault';
	import { refreshWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import type { ComposerSetupState, ComposerSheetKind, ComposerTasksState, TerminalToggle } from '../composer-shell';

	interface Props {
		/** A new chat, before its first message. */
		newChat: boolean;
		/** A sheet is open, so the sheet is the region now. */
		sheetOpen: boolean;
		/** The sheet this row opened ("Setup", the task list), while it is open. */
		openSheet?: ComposerSheetKind | null;
		/** Setup and Tasks: open that sheet. */
		onOpenSheet?: (kind: ComposerSheetKind) => void;
		/** What runs this chat: Setup's words and marks. */
		setup?: ComposerSetupState | null;
		/** Running tasks and watches; the Tasks button shows only while there are any. */
		tasks?: ComposerTasksState | null;
		/** The live browser view; absent where this chat has none (a new chat). */
		browserOpen?: boolean;
		onBrowserToggle?: () => void;
		onBrowserPreload?: () => void;
		/** The in-app terminal toggle; absent when this viewer can't open terminals. */
		terminal?: TerminalToggle;
		/** The sheet's DOM id, for the buttons' `aria-controls`. */
		panelId?: string;
		/** Why Send waits for an agent (agentRequirement), or null. */
		agentNeeded?: string | null;
	}

	let {
		newChat, sheetOpen, openSheet = null, onOpenSheet, setup = null, tasks = null, browserOpen = false, onBrowserToggle, onBrowserPreload, terminal,
		panelId, agentNeeded = null
	}: Props = $props();
	const uid = $props.id();

	// The Vault button follows the desktop chip's rule (VaultChip): a chat under
	// way whose Vault panel has something to show.
	const vault = $derived($vaultSummary);
	const vaultShown = $derived(!newChat && !!vault?.manageable && !!vault.toggle);
	const vaultState = $derived(
		!vault ? 'idle' : vault.pending > 0 ? 'waiting' : vault.error ? 'error' : vault.active > 0 ? 'active' : 'idle'
	);
	const vaultLabel = $derived(
		!vault ? 'Vault'
			: vaultState === 'waiting' ? `Vault: ${vault.pending} waiting for you`
			: vaultState === 'error' ? 'Vault: unavailable'
			: vaultState === 'active' ? `Vault: ${vault.active} active`
			: 'Vault'
	);
	const toolsShown = $derived(!!tasks?.shown || !!onBrowserToggle || !!terminal || vaultShown);

	const selfName = $derived(selfWorkerName($workerInstalls));
	// Durable ownership wins over both the connected device and stale compose intent.
	const sessionRow = $derived($sessions.find((s) => s.id === $activeSession.sessionId));
	const ownerName = $derived(sessionRow?.device_name ?? $activeSession.ownerDeviceName ?? null);
	// This worker keeps the header's naming rule ("Local" for a container ID), not
	// "Worker abcd". The row's flag decides; the name match is only for rows without one.
	const ownerIsSelf = $derived(
		typeof sessionRow?.is_remote === 'boolean'
			? !sessionRow.is_remote
			: !!ownerName && ownerName === $workerInstalls?.find((i) => i.is_self)?.device_name
	);
	const intentName = $derived(
		$activeSession.deviceIntent?.name ? workerDisplayName($activeSession.deviceIntent.name) : null
	);
	const projectName = $derived(
		$projects.find((p) => p.id === $activeSession.project)?.name ??
			$clusterProjects.find((p) => p.project_v2_id === $activeSession.projectV2Id)?.name ??
			null
	);
	const branch = $derived(
		$activeSession.selectedWorktreeBranch ||
			$activeSession.worktreeBranch ||
			($activeSession.project ? ($gitStatus?.current_branch ?? null) : null)
	);
	const agentName = $derived($profiles.find((p) => p.id === $activeSession.profile)?.name ?? null);
	const workerName = $derived(
		$activeSession.sessionId ? (!ownerName ? selfName : workerDisplayName(ownerName, ownerIsSelf ? 'Local' : 'Worker')) : intentName ?? selfName
	);
	const setupLabel = $derived(
		[
			`Setup: ${setup?.model || 'model loading'}`,
			setup?.effort ? `${setup.effort} effort` : '',
			setup?.access ?? '',
			setup?.away ? 'Away mode on' : '',
			agentName ?? agentNeeded ?? 'no agent',
			workerName ? `runs on ${workerName}` : '',
			projectName ?? 'no project',
			projectName && branch ? `branch ${branch}` : ''
		].filter(Boolean).join(', ')
	);

	// The names in Setup's label come from this list, on a new chat too.
	$effect(() => {
		if (!$workerInstalls) void refreshWorkerPresence().catch(() => {});
	});

	/** What of Setup's words fits beside the tools: model and effort, the model, or its icon. */
	let fit = $state<'all' | 'model' | 'icon'>('all');
	const tight = $derived(fit === 'icon');
	let rowRef = $state<HTMLElement | null>(null);
	let fitRun = 0;
	async function measureFit() {
		const row = rowRef;
		if (!row) return;
		const run = ++fitRun;
		for (const next of setup?.effort ? (['all', 'model'] as const) : (['model'] as const)) {
			fit = next;
			await tick();
			if (run !== fitRun || row.scrollWidth <= row.clientWidth + 0.5) return;
		}
		fit = 'icon';
	}
	$effect(() => {
		void [setup?.model, setup?.effort, setup?.bypass, setup?.away, tasks?.shown, !!onBrowserToggle, !!terminal, vaultShown];
		untrack(() => void measureFit());
	});
	$effect(() => {
		const row = rowRef;
		if (!row || typeof ResizeObserver === 'undefined') return;
		let width = row.clientWidth;
		const observer = new ResizeObserver(() => {
			if (row.clientWidth === width) return;
			width = row.clientWidth;
			void measureFit();
		});
		observer.observe(row);
		return () => observer.disconnect();
	});
	const named = $derived(!tight && !!setup?.model);
</script>

<div class="composer-context-line" class:tight bind:this={rowRef} data-no-drawer-swipe>
	<div class="ccl-tools" role={toolsShown ? 'group' : undefined} aria-label={toolsShown ? 'Chat tools' : undefined}>
		{#if onBrowserToggle}
			<button
				type="button"
				class="ccl-tool"
				data-tool="browser"
				aria-label="Toggle live browser view"
				aria-pressed={browserOpen}
				onpointerenter={onBrowserPreload}
				onfocus={onBrowserPreload}
				onclick={onBrowserToggle}
			>
				<span class="ccl-glyph" aria-hidden="true"><Globe size={20} strokeWidth={1.75} /></span>
			</button>
		{/if}
		{#if terminal}
			<!-- Muted when it cannot open here, and still answers a tap: the panel says why. -->
			<button
				type="button"
				class="ccl-tool"
				class:muted={!!terminal.disabledReason}
				data-tool="terminal"
				aria-label="Toggle terminal"
				aria-pressed={terminal.open}
				aria-describedby={terminal.disabledReason ? `${uid}-terminal-reason` : undefined}
				onpointerenter={terminal.preload}
				onfocus={terminal.preload}
				onclick={terminal.toggle}
			>
				<span class="ccl-glyph" aria-hidden="true"><SquareTerminal size={20} strokeWidth={1.75} /></span>
			</button>
			{#if terminal.disabledReason}<span class="sr-only" id={`${uid}-terminal-reason`}>{terminal.disabledReason}</span>{/if}
		{/if}
		{#if vaultShown && vault}
			<!-- The Vault panel is its own dialog. -->
			<button
				type="button"
				class="ccl-tool"
				data-tool="vault"
				data-vault-action
				data-state={vaultState}
				aria-haspopup="dialog"
				aria-controls={vault.panelId}
				aria-expanded={$openHeaderDropdown === 'vault'}
				aria-label={vaultLabel}
				onclick={() => vault.open()}
			>
				<span class="ccl-glyph" aria-hidden="true">
					<Vault size={20} strokeWidth={1.75} />
					{#if vaultState === 'waiting'}
						<span class="ccl-count warn">{vault.pending > 9 ? '9+' : vault.pending}</span>
					{:else if vaultState !== 'idle'}
						<span class="ccl-dot {vaultState}"></span>
					{/if}
				</span>
			</button>
		{/if}
		<!-- Last, so the tools before it keep their place when work starts or ends. -->
		{#if tasks?.shown && onOpenSheet}
			<button
				type="button"
				class="ccl-tool"
				class:live={tasks.running > 0}
				data-tool="tasks"
				data-tasks-trigger
				aria-haspopup="dialog"
				aria-controls={panelId}
				aria-expanded={sheetOpen && openSheet === 'tasks'}
				aria-label={`${tasks.label}. Open the list`}
				onclick={() => onOpenSheet('tasks')}
			>
				<span class="ccl-glyph" aria-hidden="true">
					<ListChecks size={20} strokeWidth={1.75} />
					{#if tasks.running > 0}<span class="ccl-count">{tasks.running > 9 ? '9+' : tasks.running}</span>{/if}
				</span>
			</button>
		{/if}
	</div>
	{#if onOpenSheet}
		<button
			type="button"
			class="ccl-setup"
			class:named
			data-controls-trigger
			aria-haspopup="dialog"
			aria-controls={panelId}
			aria-expanded={sheetOpen && openSheet === 'setup'}
			aria-label={setupLabel}
			onclick={() => onOpenSheet('setup')}
		>
			{#if setup?.bypass}<span class="ccl-mark danger" data-bypass-badge aria-hidden="true"><ShieldOff size={named ? 15 : 20} strokeWidth={1.75} /></span>
			{:else if setup?.away}<span class="ccl-mark" data-away-badge aria-hidden="true"><Moon size={named ? 14 : 20} strokeWidth={1.75} /></span>
			{:else if !named}<span class="ccl-mark" aria-hidden="true"><SlidersHorizontal size={20} strokeWidth={1.75} /></span>{/if}
			{#if named}<span class="ccl-word">{setup?.model}</span>{#if fit === 'all' && setup?.effort}<span class="ccl-word ccl-effort">{setup.effort}</span>{/if}{/if}
		</button>
	{/if}
</div>

<style>
	.composer-context-line {
		display: flex;
		align-items: center;
		justify-content: space-between;
		min-width: 0;
		height: 44px;
		color: var(--muted-foreground);
	}
	.ccl-tools { display: flex; flex: none; min-width: 0; }
	button {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: var(--composer-btn-radius, 22px);
		background: transparent;
		color: inherit;
		font: inherit;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	.ccl-tool { flex: none; width: 44px; }
	.ccl-glyph {
		position: relative;
		display: grid;
		place-items: center;
		width: 36px;
		height: 36px;
		border-radius: var(--composer-btn-radius, 18px);
		transition: background-color 0.12s ease;
	}
	@media (hover: hover) {
		.ccl-tool:hover, .ccl-setup:hover { color: var(--foreground); }
	}
	.ccl-tool:active .ccl-glyph { background: var(--active-overlay); }
	.ccl-tool[aria-pressed='true'] { color: var(--foreground); }
	.ccl-tool[aria-pressed='true'] .ccl-glyph { background: var(--active-overlay); }
	.ccl-tool.live, .ccl-tool[data-state='waiting'] { color: var(--foreground); }
	.ccl-tool.muted:not([aria-pressed='true']) { opacity: 0.5; }
	/* The ring in the card's own colour keeps the mark legible on the icon. */
	.ccl-count {
		position: absolute;
		top: 1px;
		left: 19px;
		box-sizing: border-box;
		min-width: 16px;
		height: 16px;
		padding: 0 4px;
		border-radius: 999px;
		background: var(--primary);
		color: var(--primary-foreground);
		box-shadow: 0 0 0 2px var(--composer-surface, var(--background));
		font-size: 0.625rem;
		font-weight: 700;
		line-height: 16px;
		text-align: center;
		font-variant-numeric: tabular-nums;
	}
	.ccl-count.warn { background: var(--warning); color: var(--warning-foreground); }
	.ccl-dot {
		position: absolute;
		top: 7px;
		right: 6px;
		width: 7px;
		height: 7px;
		border-radius: 50%;
		box-shadow: 0 0 0 2px var(--composer-surface, var(--background));
	}
	.ccl-dot.active { background: var(--success); }
	.ccl-dot.error { background: var(--destructive); }

	.ccl-setup { flex: none; gap: 5px; min-width: 44px; }
	.ccl-setup.named { padding: 0 8px 0 10px; }
	.ccl-setup:active { opacity: 0.6; }
	.ccl-word { font-size: 0.9375rem; line-height: 1.2; white-space: nowrap; }
	.ccl-effort::before { content: '·'; margin-right: 5px; }
	.ccl-mark { display: grid; place-items: center; }
	.ccl-mark.danger { color: var(--destructive); }

	/* Every tool at once on a 360px phone: each gives a few pixels of width
	   before any of them would leave the row. */
	.tight .ccl-tools { flex: 0 1 auto; }
	.tight .ccl-tool { flex: 0 1 44px; min-width: 32px; }

	@media (prefers-reduced-motion: reduce) {
		.ccl-glyph { transition: none; }
	}
</style>
