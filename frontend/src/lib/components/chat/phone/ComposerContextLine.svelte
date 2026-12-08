<script lang="ts">
	/**
	 * The one line under the phone composer (docs/specs/phone-chat-controls.md):
	 * the chat's tool buttons on the left, the names in the centre, "Setup" on
	 * the right.
	 *
	 * The names say where this chat runs, in words: in a chat, "Dev sandbox ·
	 * feature/second" with a project and "Dev agent · Local" without; on a new
	 * chat the header names the worker, so "Dev agent · Dev sandbox" or "Dev
	 * agent · No project". Each name is its own button: a tap opens Setup straight
	 * on that name's selector (the agent list, the project picker, Runs on).
	 * "Setup" opens the whole Setup sheet. On a small phone screen a chat under
	 * way shows no names, only the tool buttons and Setup's icon (iconsOnly).
	 *
	 * The tool buttons are the desktop composer's, one tap each: Browser and
	 * Terminal toggle their panels, Vault opens its panel (shown, as on desktop,
	 * only once the chat has a request, access or a saved sign-in), and Tasks
	 * opens the list of running tasks and watches while there are any.
	 * Under a new chat the line is the `New chat` region until a sheet takes over.
	 */
	import { tick, untrack } from 'svelte';
	import { ChevronDown, Globe, ListChecks, SlidersHorizontal, SquareTerminal, TriangleAlert, Vault } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, profiles, projects, sessions } from '$lib/stores/app-data.svelte';
	import { gitStatus } from '$lib/stores/git.svelte';
	import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
	import { vaultSummary } from '$lib/stores/vault';
	import { refreshWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import type { ComposerSetupRow, ComposerSheetKind, ComposerTasksState, TerminalToggle } from '../composer-shell';
	import { composerContextLine } from './context-line';

	interface Props {
		/** A new chat, before its first message. */
		newChat: boolean;
		/** A sheet is open, so the sheet is the region now. */
		sheetOpen: boolean;
		/** The sheet this line opened ("Setup", the task list), while it is open. */
		openSheet?: ComposerSheetKind | null;
		/** Open Setup on the selector for the tapped name. */
		onOpen: (row: ComposerSetupRow) => void;
		/** "Setup" and Tasks: open that sheet. */
		onOpenSheet?: (kind: ComposerSheetKind) => void;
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
		newChat, sheetOpen, openSheet = null, onOpen, onOpenSheet, tasks = null, browserOpen = false, onBrowserToggle, onBrowserPreload, terminal,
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

	/** What each name is, for its button's accessible name. */
	const ROW_LABELS: Record<ComposerSetupRow, string> = {
		agent: 'Agent',
		project: 'Project',
		branch: 'Branch',
		worker: 'Runs on'
	};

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
	const parts = $derived(
		composerContextLine({
			newChat,
			projectName,
			branch,
			agentName,
			agentNeeded,
			workerName,
			pickedWorkerName: !$activeSession.sessionId && intentName !== selfName ? intentName : null
		})
	);
	/** Setup's accessible name carries the values, also the ones the line has no room to name. */
	const setupLabel = $derived(
		[
			`Setup: ${agentName ?? agentNeeded ?? 'no agent'}`,
			workerName ? `runs on ${workerName}` : '',
			projectName ?? 'no project',
			projectName && branch ? `branch ${branch}` : ''
		].filter(Boolean).join(', ')
	);
	const label = $derived(parts.map((part) => part.text).join(' · '));
	/**
	 * The order the names shorten in: the branch, then the project, a picked
	 * worker, the agent. Each name's place in that order is its `data-give`.
	 */
	const GIVE_ORDER: ComposerSetupRow[] = ['branch', 'project', 'worker', 'agent'];
	const giveOrder = $derived(GIVE_ORDER.filter((row) => parts.some((part) => part.row === row)));
	const hasNeeded = $derived(!!agentNeeded && parts.some((part) => part.row === 'agent'));
	/**
	 * A chat under way on a small phone screen (480px or narrower, the phone
	 * layout's own width) is icons only: the tool buttons and Setup's icon. The
	 * names stay in a new chat, where they are how the chat gets set up, and
	 * beside a reason Send waits for. Setup's accessible name and its sheet carry
	 * the names.
	 */
	const iconsOnly = $derived(!newChat && !hasNeeded);

	// The list names this worker. The new chat's picker that used to load it now
	// lives in the sheet, which mounts when opened.
	$effect(() => {
		if (!$workerInstalls) void refreshWorkerPresence().catch(() => {});
	});

	/**
	 * How far the line has given way to fit its width (`data-fit`):
	 * 1 the names lose their chevrons and the first name in the order above may
	 *   shorten, down to six characters;
	 * 2 only Setup's icon remains;
	 * 3 beside a reason Send waits for, a name's floor drops from six characters
	 *   to its 44px target (still only the first name shortens);
	 * 4 the second name in the order may shorten;
	 * 5 so may the rest (a reason Send waits for wraps here, never sooner);
	 * 6 only the first name stays (Setup's accessible name and its sheet carry
	 *   the rest).
	 * One name shortens at a time: a name whose turn has not come keeps its own
	 * width exactly, so it never loses characters to a rounding error while
	 * another name still has room to give. The tool buttons never give way.
	 */
	let lineRef = $state<HTMLElement | null>(null);
	let rowRef = $state<HTMLElement | null>(null);
	let fit = $state(0);
	const FIT_STEPS = 6;
	let fitRun = 0;
	/** The line is wider than its box, or the names are wider than the room between the two sides. */
	function overflows(line: HTMLElement): boolean {
		if (line.scrollWidth > line.clientWidth + 0.5) return true;
		const row = rowRef;
		if (!row) return false;
		let needed = 0;
		for (const child of row.children) needed += child.getBoundingClientRect().width;
		return needed > row.getBoundingClientRect().width + 0.5;
	}
	async function measureFit() {
		const line = lineRef;
		if (!line) return;
		const run = ++fitRun;
		fit = 0;
		await tick();
		while (run === fitRun && fit < FIT_STEPS && overflows(line)) {
			fit += 1;
			await tick();
		}
	}
	$effect(() => {
		void [label, agentNeeded, tasks?.shown, !!onBrowserToggle, !!terminal, vaultShown];
		untrack(() => void measureFit());
	});
	$effect(() => {
		const line = lineRef;
		if (!line || typeof ResizeObserver === 'undefined') return;
		let width = line.clientWidth;
		const observer = new ResizeObserver(() => {
			if (line.clientWidth === width) return;
			width = line.clientWidth;
			void measureFit();
		});
		observer.observe(line);
		return () => observer.disconnect();
	});
</script>

<section class="composer-context-line" class:ccl-icons-only={iconsOnly} bind:this={lineRef} data-fit={fit} aria-label={newChat && !sheetOpen ? 'New chat' : undefined}>
	<div class="ccl-side ccl-tools" role={toolsShown ? 'group' : undefined} aria-label={toolsShown ? 'Chat tools' : undefined}>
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
					<ListChecks size={16} strokeWidth={1.75} />
					{#if tasks.running > 0}<span class="ccl-count">{tasks.running > 9 ? '9+' : tasks.running}</span>{/if}
				</span>
			</button>
		{/if}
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
				<span class="ccl-glyph" aria-hidden="true"><Globe size={16} strokeWidth={1.75} /></span>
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
				<span class="ccl-glyph" aria-hidden="true"><SquareTerminal size={16} strokeWidth={1.75} /></span>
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
					<Vault size={16} strokeWidth={1.75} />
					{#if vaultState === 'waiting'}
						<span class="ccl-count warn">{vault.pending > 9 ? '9+' : vault.pending}</span>
					{:else if vaultState !== 'idle'}
						<span class="ccl-dot {vaultState}"></span>
					{/if}
				</span>
			</button>
		{/if}
	</div>
	<div class="ccl-row" bind:this={rowRef} class:ccl-has-needed={hasNeeded} role="group" aria-label={`Chat context: ${label}`}>
		{#each parts as part, index (part.row)}
			{@const needed = part.row === 'agent' && !!agentNeeded}
			{#if index > 0}<span class="ccl-sep" aria-hidden="true">·</span>{/if}
			<button
				type="button"
				class="ccl-btn"
				class:ccl-needed={needed}
				class:ccl-first={index === 0}
				data-row={part.row}
				data-give={giveOrder.indexOf(part.row)}
				data-agent-requirement={needed ? '' : undefined}
				style:--min={`${Math.min(6, part.text.length)}ch`}
				aria-haspopup="dialog"
				aria-label={`${ROW_LABELS[part.row]}: ${part.text}`}
				onclick={() => onOpen(part.row)}
			>
				<!-- The warning mark is part of the reason's first line: a second line wraps under it. -->
				<span class="ccl-part">{#if needed}<TriangleAlert size={13} strokeWidth={2} aria-hidden="true" class="ccl-warn" />{/if}{part.text}</span>
				{#if !needed}<ChevronDown size={12} strokeWidth={2} aria-hidden="true" class="ccl-chev" />{/if}
			</button>
		{/each}
	</div>
	<div class="ccl-side ccl-end">
		{#if onOpenSheet}
			<button
				type="button"
				class="ccl-edge ccl-setup"
				data-controls-trigger
				aria-haspopup="dialog"
				aria-controls={panelId}
				aria-expanded={sheetOpen && openSheet === 'setup'}
				aria-label={setupLabel}
				onclick={() => onOpenSheet('setup')}
			>
				<SlidersHorizontal size={14} strokeWidth={2} aria-hidden="true" />
				<span class="ccl-word">Setup</span>
			</button>
		{/if}
	</div>
</section>

<style>
	/* A 32px row. Each button is a 44px target: the row's 32px plus 12px that
	   reach DOWN into the composer's bottom padding. Nothing reaches up into the
	   quick bar, so no two targets overlap. */
	.composer-context-line {
		display: flex;
		align-items: flex-start;
		gap: 1px;
		min-width: 0;
		min-height: 32px;
		margin-top: 4px;
		padding: 0 2px;
		color: var(--muted-foreground);
		font-size: 13px;
		line-height: 1.3;
	}
	.composer-context-line button {
		display: inline-flex;
		align-items: center;
		gap: 3px;
		min-width: 44px;
		height: 44px;
		margin-bottom: -12px;
		padding: 0 6px 12px;
		border: 0;
		border-radius: var(--radius-control);
		background: transparent;
		color: inherit;
		font: inherit;
		font-size: 13px;
		line-height: 1.3;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	.composer-context-line button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* The two sides take equal shares of what the names leave, so the names sit
	   in the middle of the line. A side never gets narrower than its buttons:
	   with more tools than room, the names shift toward Setup and shorten. */
	.ccl-side { display: flex; flex: 1 1 0; align-items: flex-start; }
	.ccl-end { justify-content: flex-end; }

	/* Browser, Terminal, Vault, Tasks: the desktop composer's icon buttons. */
	.ccl-tool { flex: none; justify-content: center; padding-inline: 0; transition: color 0.12s ease; }
	.ccl-glyph {
		position: relative;
		display: grid;
		place-items: center;
		width: 28px;
		height: 28px;
		border-radius: var(--radius-control);
		transition: background-color 0.12s ease;
	}
	@media (hover: hover) {
		.ccl-tool:hover { color: var(--foreground); }
		.ccl-tool:hover .ccl-glyph { background: var(--hover-overlay); }
	}
	.ccl-tool:active .ccl-glyph { background: var(--active-overlay); }
	.ccl-tool[aria-pressed='true'] { color: var(--foreground); }
	.ccl-tool[aria-pressed='true'] .ccl-glyph { background: var(--muted); }
	.ccl-tool.live, .ccl-tool[data-state='waiting'] { color: var(--foreground); }
	.ccl-tool.muted:not([aria-pressed='true']) { opacity: 0.5; }
	/* The ring in the surface's own colour keeps the mark legible on the icon. */
	.ccl-count {
		position: absolute;
		top: -1px;
		left: 15px;
		box-sizing: border-box;
		min-width: 15px;
		height: 15px;
		padding: 0 4px;
		border-radius: 999px;
		background: var(--primary);
		color: var(--primary-foreground);
		box-shadow: 0 0 0 2px var(--background);
		font-size: 0.59375rem;
		font-weight: 700;
		line-height: 15px;
		text-align: center;
		font-variant-numeric: tabular-nums;
	}
	.ccl-count.warn { background: var(--warning); color: var(--warning-foreground); }
	.ccl-dot {
		position: absolute;
		top: 4px;
		right: 3px;
		width: 7px;
		height: 7px;
		border-radius: 50%;
		box-shadow: 0 0 0 2px var(--background);
	}
	.ccl-dot.active { background: var(--success); }
	.ccl-dot.error { background: var(--destructive); }

	/* Setup: the line's right edge, in the text colour. */
	.ccl-edge { flex: none; gap: 5px; color: var(--foreground); font-weight: 500; white-space: nowrap; }
	.ccl-edge :global(svg) { flex: none; opacity: 0.85; }
	@media (hover: hover) {
		.ccl-edge:hover { background: var(--hover-overlay); }
	}
	.ccl-edge:active { background: var(--active-overlay); }

	.ccl-row { display: flex; flex: 0 1 auto; align-items: flex-start; justify-content: center; min-width: 0; }
	/* A name keeps its own width until its turn to shorten comes (data-give, and
	   the steps at the end of this sheet). --min is the name's own length,
	   capped at six characters; no name is ever narrower than its 44px target. */
	.ccl-btn {
		flex: 0 0 auto;
		justify-content: center;
		min-width: max(44px, calc(var(--min, 6ch) + 27px));
		transition: color 0.15s ease;
	}
	@media (hover: hover) {
		.ccl-btn:hover { color: var(--foreground); }
	}
	.ccl-btn:active { color: var(--foreground); }
	.ccl-part { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.ccl-sep { flex: none; opacity: 0.6; line-height: 32px; }
	.ccl-btn :global(.ccl-chev) { flex: none; opacity: 0.7; }

	/* Send waits for this choice: a warning mark, the words in the text colour,
	   never cut short. Everything else gives way first; then it wraps. Two
	   lines fit the 32px line. */
	.composer-context-line .ccl-btn.ccl-needed {
		min-width: min-content;
		height: auto;
		min-height: 44px;
		color: var(--foreground);
	}
	.ccl-btn.ccl-needed .ccl-part { white-space: normal; overflow: visible; text-overflow: clip; line-height: 1.15; text-align: start; }
	.ccl-btn :global(.ccl-warn) { display: inline-block; vertical-align: -2px; margin-right: 4px; color: var(--warning); }

	/* Out of room (data-fit, the steps in the script above): chevrons first,
	   then one name, then Setup's word, then the other names one at a time. */
	.composer-context-line:not([data-fit='0']) .ccl-btn :global(.ccl-chev) { display: none; }
	.composer-context-line:not([data-fit='0']) .ccl-btn { padding-inline: 5px; }
	.composer-context-line:not([data-fit='0']) .ccl-btn:not(.ccl-needed) { min-width: max(44px, calc(var(--min, 6ch) + 10px)); }
	/* The weights keep the order strict once a second name may shorten: the
	   earlier name is at its floor before the later one gives a pixel. */
	.composer-context-line:not([data-fit='0']) .ccl-btn[data-give='0'] { flex-shrink: 100000000; }
	.composer-context-line:not([data-fit='0'], [data-fit='1']) .ccl-setup .ccl-word { display: none; }
	.composer-context-line:not([data-fit='0'], [data-fit='1']) .ccl-setup { justify-content: center; }
	.composer-context-line:not([data-fit='0'], [data-fit='1'], [data-fit='2']) .ccl-row.ccl-has-needed .ccl-btn:not(.ccl-needed) { min-width: 44px; }
	.composer-context-line:is([data-fit='4'], [data-fit='5'], [data-fit='6']) .ccl-btn[data-give='1'] { flex-shrink: 10000; }
	.composer-context-line:is([data-fit='5'], [data-fit='6']) .ccl-btn:is([data-give='2'], [data-give='3']) { flex-shrink: 1; }
	.composer-context-line[data-fit='6'] .ccl-btn:not(.ccl-first):not(.ccl-needed),
	.composer-context-line[data-fit='6'] .ccl-sep { display: none; }

	/* A chat under way on a small phone screen: icons only (iconsOnly above).
	   480px is PHONE_LAYOUT_QUERY, so a wider phone-app screen (a tablet, a
	   Fold's inner screen) keeps its names. */
	@media (max-width: 480px) {
		.ccl-icons-only .ccl-row { display: none; }
		.ccl-icons-only .ccl-setup .ccl-word { display: none; }
		.ccl-icons-only .ccl-setup { justify-content: center; }
	}

	@media (prefers-reduced-motion: reduce) {
		.ccl-tool, .ccl-glyph, .ccl-btn { transition: none; }
	}
</style>
