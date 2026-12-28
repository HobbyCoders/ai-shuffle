<script lang="ts">
	/**
	 * The panel behind the composer's tool button
	 * (docs/specs/phone-chat-controls.md). It springs out of the button and back
	 * into it.
	 *
	 * In a running chat: the tools on top (browser, terminal, Vault, tasks), and
	 * under them every setting with its current value. The model, the effort and
	 * the usage stay on the status line (ComposerLine). On the New chat page,
	 * which has no such line and no tools yet: the model with what is left of its
	 * plan, the effort bar, then permission, agent and Away; the worker is on the page.
	 *
	 * A setting opens its own picker: a sheet, or the shared selector's menu on a
	 * page of that sheet (picker-hosts). The panel stays under it, so a pick shows
	 * in place. A tool closes the panel. So do the button, a tap elsewhere, Escape
	 * and Android Back. On a desktop it is wider and shorter, and each list floats
	 * next to its tile (desktop-composer.css).
	 */
	import { onDestroy, tick, untrack } from 'svelte';
	import { FoldVertical, Globe, ListChecks, Moon, Shield, ShieldOff, SquareTerminal, Vault } from 'lucide-svelte';
	import { overlayEntry } from '$lib/navigation/app-history.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
	import { vaultSummary } from '$lib/stores/vault';
	import { clusterProjects, projects } from '$lib/stores/app-data.svelte';
	import ContextPillBar from '../ContextPillBar.svelte';
	import ProfileSelector from '../ProfileSelector.svelte';
	import WorkspaceFolderSelector from '../WorkspaceFolderSelector.svelte';
	import type { ComposerSpeed } from '../speed-tier';
	import type { ComposerSetupState, ComposerSheetKind, ComposerTasksState, ComposerUsageState, TerminalToggle } from '../composer-shell';
	import { panelBack, panelOut, vaultTool } from './composer-tools';
	import EffortControl from './EffortControl.svelte';
	import { phoneLayout } from './phone-layout.svelte';
	import { pickerHosts } from './picker-hosts.svelte';
	import { ACCESS_LABEL } from './quick-controls';

	interface Props {
		/** A new chat, before its first message. */
		newChat: boolean;
		open?: boolean;
		/** The button the panel comes out of. */
		toolButton?: () => HTMLElement | null;
		id: string;
		/** A sheet is open over the panel, and which one: for the expanded states. */
		sheetOpen: boolean;
		openSheet?: ComposerSheetKind | null;
		onOpenSheet: (kind: ComposerSheetKind) => void;
		/** What runs this chat. */
		setup?: ComposerSetupState | null;
		usage?: ComposerUsageState | null;
		onEffort?: (value: string) => void;
		onToggleFast?: () => void;
		onSelectSpeed?: (speed: ComposerSpeed) => void | Promise<unknown>;
		onToggleAway?: () => void;
		/** Compact this chat; the tile has asked twice. */
		onCompact?: () => void;
		/** Running tasks and watches; Tasks is a tool only while there are any. */
		tasks?: ComposerTasksState | null;
		/** The live browser view; absent where this chat has none (a new chat). */
		browserOpen?: boolean;
		onBrowserToggle?: () => void;
		onBrowserPreload?: () => void;
		/** The in-app terminal toggle; absent when this viewer can't open terminals. */
		terminal?: TerminalToggle;
		/** The sheet's DOM id, for the buttons' `aria-controls`. */
		sheetId?: string;
		/** Why Send waits for an agent (agentRequirement), or null. */
		agentNeeded?: string | null;
	}

	let {
		newChat, open = $bindable(false), toolButton = () => null, id, sheetOpen, openSheet = null, onOpenSheet, setup = null, usage = null,
		onEffort, onToggleFast, onSelectSpeed, onToggleAway, onCompact, tasks = null, browserOpen = false, onBrowserToggle, onBrowserPreload, terminal, sheetId, agentNeeded = null
	}: Props = $props();
	const uid = $props.id();
	/** A desktop: the lists float next to their tiles. */
	const floating = $derived(!phoneLayout.active);

	// ── The tools ─────────────────────────────────────────────────────────
	interface Tool {
		id: 'browser' | 'terminal' | 'vault' | 'tasks';
		icon: typeof Globe;
		text: string;
		label: string;
		run: () => void;
		/** A panel this tool opens and closes: whether it is open. */
		pressed?: boolean;
		/** A dialog this tool opens: whether it is, and its DOM id. */
		expanded?: boolean;
		controls?: string;
		preload?: () => void;
		count?: number;
		tone?: 'warning' | 'danger' | 'success';
		/** Why it cannot run here; it still answers a tap, and the terminal panel says it. */
		muted?: string | null;
	}
	const vault = $derived(vaultTool($vaultSummary, newChat));
	const tools = $derived.by<Tool[]>(() => {
		const all: Tool[] = [];
		if (onBrowserToggle) all.push({ id: 'browser', icon: Globe, text: 'Browser', label: 'Toggle live browser view', pressed: browserOpen, preload: onBrowserPreload, run: onBrowserToggle });
		if (terminal) all.push({ id: 'terminal', icon: SquareTerminal, text: 'Terminal', label: 'Toggle terminal', pressed: terminal.open, preload: terminal.preload, muted: terminal.disabledReason, run: terminal.toggle });
		if (vault) {
			const summary = $vaultSummary!;
			all.push({
				id: 'vault', icon: Vault, text: 'Vault', label: vault.label, expanded: $openHeaderDropdown === 'vault', controls: summary.panelId, run: () => summary.open(),
				count: vault.state === 'waiting' ? summary.pending : undefined,
				tone: vault.state === 'waiting' ? 'warning' : vault.state === 'error' ? 'danger' : vault.state === 'active' ? 'success' : undefined
			});
		}
		if (tasks?.shown) all.push({
			id: 'tasks', icon: ListChecks, text: 'Tasks', label: `${tasks.label}. Open the list`, count: tasks.running || undefined,
			expanded: sheetOpen && openSheet === 'tasks', controls: sheetId, run: () => onOpenSheet('tasks')
		});
		return all;
	});
	function run(tool: Tool) {
		// First: its own history step must not land on top of the tool's.
		open = false;
		tool.run();
	}

	// ── Compact ───────────────────────────────────────────────────────────
	// A compacted chat keeps less detail, so one press asks and a second one
	// does it. The question goes away by itself.
	const ASK_MS = 5000;
	/** A double click is one press. */
	const DOUBLE_MS = 400;
	let askedAt = $state(0);
	let askTimer: ReturnType<typeof setTimeout> | undefined;
	const canCompact = $derived(open && setup?.compact === 'ready' && !!usage?.read);
	const compactAsked = $derived(canCompact && askedAt > 0);
	const compactWord = $derived(
		compactAsked ? 'Compact this chat?'
			: setup?.compact === 'compacting' ? 'Compacting\u2026'
			: setup?.compact === 'turn' ? 'After this turn'
			: !usage?.read ? 'Nothing to compact'
			: usage.used == null && usage.over ? 'Context over limit'
			: `Context ${usage.used ?? `${usage.percent}%`}`
	);
	function dropQuestion() {
		clearTimeout(askTimer);
		askedAt = 0;
	}
	$effect(() => { if (!canCompact) untrack(dropQuestion); });
	function pressCompact() {
		if (!canCompact) return;
		const now = performance.now();
		if (!compactAsked) {
			askedAt = now;
			askTimer = setTimeout(dropQuestion, ASK_MS);
		} else if (now - askedAt > DOUBLE_MS) {
			dropQuestion();
			open = false;
			onCompact?.();
		}
	}
	onDestroy(() => clearTimeout(askTimer));

	const projectName = $derived(
		$projects.find((p) => p.id === $activeSession.project)?.name ?? $clusterProjects.find((p) => p.project_v2_id === $activeSession.projectV2Id)?.name ?? null
	);

	// ── In and out ────────────────────────────────────────────────────────
	let panel = $state<HTMLElement | null>(null);
	/** The panel stays in the page until it is back in the button. */
	let shown = $state(false);
	let wasOpen = false;
	let byKeys = false;
	$effect(() => {
		if (open === wasOpen) return;
		wasOpen = open;
		untrack(() => void (wasOpen ? show() : hide()));
	});
	async function show() {
		// The branch list closes from the same tap and gives up its own Back step first.
		setTimeout(() => { if (open) entry.opened(); });
		shown = true;
		await tick();
		if (!open || !panel) return;
		panelOut(panel, toolButton());
		if (byKeys) panel.querySelector<HTMLElement>('button:not(:disabled), input')?.focus({ preventScroll: true });
	}
	// The New chat page keeps its words above the panel, whatever it holds (phone-composer.css).
	$effect(() => {
		const box = panel;
		const area = box?.parentElement;
		if (!box || !area || typeof ResizeObserver === 'undefined') return;
		const measure = () => area.style.setProperty('--panel-height', `${box.offsetHeight}px`);
		// At once: the observer's first report would resize the words in the same pass that watches them.
		measure();
		const observer = new ResizeObserver(measure);
		observer.observe(box);
		return () => observer.disconnect();
	});
	async function hide() {
		entry.dismissed();
		if (panel?.contains(document.activeElement)) toolButton()?.focus({ preventScroll: true });
		await panelBack(panel, toolButton());
		if (!open) shown = false;
	}
	/** The tool button was pressed; `keys`: by a keyboard or a screen reader. */
	export function toggle(keys = false): void {
		byKeys = keys;
		open = !open;
	}

	/** A new chat's note asks for an agent: show the panel with the agents' list open. */
	export async function openAgent(): Promise<void> {
		open = true;
		// After the panel has asked for its own Back step (show), so the list's
		// stands on it, and after this tap, which the list would take for one outside.
		await tick();
		await new Promise((done) => setTimeout(done));
		panel?.querySelector<HTMLElement>('.context-selector-btn')?.click();
	}

	const entry = overlayEntry('composerPanel', () => { open = false; });
	// Another chat starts with its panel put away.
	let chat: string | null | undefined;
	$effect(() => {
		const next = $activeSession.sessionId ?? null;
		if (chat !== undefined && next !== chat) untrack(() => { open = false; });
		chat = next;
	});
	onDestroy(() => {
		if (untrack(() => open)) entry.dismissed();
		entry.release();
	});
	function pressElsewhere(event: PointerEvent) {
		if (!open || sheetOpen || !(event.target instanceof Element)) return;
		if (panel?.contains(event.target) || toolButton()?.contains(event.target)) return;
		// A dialog a setting opened (New branch, Add project) is not elsewhere.
		if (event.target.closest('[aria-modal="true"], [data-composer-owned-overlay]')) return;
		open = false;
	}
	function escape(event: KeyboardEvent) {
		if (!open || sheetOpen || event.key !== 'Escape' || event.defaultPrevented) return;
		// The branch and folder lists open in place: Escape is theirs first.
		if (panel?.querySelector('[aria-expanded="true"]') || document.querySelector('[aria-modal="true"]:not([inert], [aria-hidden="true"])')) return;
		event.preventDefault();
		event.stopPropagation();
		open = false;
	}
	const keepFocus = (event: MouseEvent) => event.preventDefault();
	const sheetProps = (kind: ComposerSheetKind) => ({
		'aria-haspopup': 'dialog' as const, 'aria-controls': sheetId, 'aria-expanded': sheetOpen && openSheet === kind, onmousedown: keepFocus, onclick: () => onOpenSheet(kind)
	});
	const adjusts = $derived(!!setup && !setup.modelLocked && (!!setup.effortOptions?.length || !!setup.speed));
</script>

<svelte:window onpointerdowncapture={pressElsewhere} onkeydowncapture={escape} />

{#snippet permission()}
	{#if setup}
		<button type="button" class="tile" class:danger={setup.bypass} data-setting="permissions" aria-busy={!setup.accessMode || undefined} aria-label={`Permission mode: ${ACCESS_LABEL[setup.accessMode ?? ''] ?? 'loading'}`} {...sheetProps('permissions')}>
			{#if setup.bypass}<ShieldOff size={20} strokeWidth={1.75} aria-hidden="true" />{:else}<Shield size={20} strokeWidth={1.75} aria-hidden="true" />{/if}
			<span><small>Permission</small>{ACCESS_LABEL[setup.accessMode ?? ''] ?? 'Loading'}</span>
		</button>
	{/if}
{/snippet}

{#snippet awayTile()}
	{#if setup && onToggleAway}
		<!-- Set for every chat, it is only read here: Settings turns it off. -->
		<button type="button" class="tile" class:lit={setup.away} data-setting="away" role="switch" aria-checked={setup.away} aria-label={setup.awayGlobal ? 'Away mode, on for all chats' : 'Away mode'}
			aria-disabled={setup.awayGlobal || undefined} aria-busy={setup.awayBusy || undefined} disabled={setup.awayBusy} aria-describedby={setup.away ? `${uid}-away` : undefined}
			onmousedown={keepFocus} onclick={() => { if (!setup?.awayGlobal) onToggleAway?.(); }}>
			<Moon size={20} strokeWidth={1.75} aria-hidden="true" />
			<span><small>Away</small>{setup.awayGlobal ? 'On for all chats' : setup.away ? 'On' : 'Off'}</span>
		</button>
		{#if setup.away}<p class="note" id={`${uid}-away`}>Answers questions for you. Approval requests are declined.</p>{/if}
	{/if}
{/snippet}

{#if shown}
	<div class="composer-panel" class:new-chat={newChat} {id} role="group" aria-label={newChat ? 'New chat settings' : 'Tools and settings'} inert={!open} bind:this={panel} data-no-drawer-swipe>
		<div class="inner">
			{#if tools.length}
				<div class="tools" role="group" aria-label="Chat tools">
					{#each tools as tool (tool.id)}
						{@const Icon = tool.icon}
						<button type="button" class="tool {tool.tone ?? ''}" class:muted={!!tool.muted} data-tool={tool.id} data-tasks-trigger={tool.id === 'tasks' ? '' : undefined}
							aria-label={tool.label} aria-pressed={tool.pressed} aria-haspopup={tool.expanded === undefined ? undefined : 'dialog'} aria-expanded={tool.expanded} aria-controls={tool.controls}
							aria-describedby={tool.muted ? `${uid}-${tool.id}-why` : undefined}
							onpointerdown={tool.preload} onfocus={tool.preload} onmousedown={keepFocus} onclick={() => run(tool)}>
							<i><Icon size={22} strokeWidth={1.75} aria-hidden="true" />
								{#if tool.count}<b class="count" aria-hidden="true">{tool.count > 9 ? '9+' : tool.count}</b>
								{:else if tool.id === 'vault' && tool.tone}<b class="dot" aria-hidden="true"></b>{/if}</i>
							{tool.text}
						</button>
						{#if tool.muted}<span class="sr-only" id={`${uid}-${tool.id}-why`}>{tool.muted}</span>{/if}
					{/each}
				</div>
			{/if}

			{#if newChat && setup}
				<div class="engine">
					<div class="engine-head">
						<button type="button" class="model" data-setting="model" aria-label={`Model: ${setup.model || 'none'}${setup.modelLocked ? ', locked for this chat' : ''}`} {...sheetProps('model')}><span>{setup.model || 'Choose a model'}</span></button>
						<button type="button" class="left" class:warning={usage?.plan && !usage.plan.over} class:danger={usage?.plan?.over} data-setting="usage" aria-label={['Usage', usage?.left].filter(Boolean).join(': ')} {...sheetProps('usage')}>{usage?.left ?? 'Usage'}</button>
					</div>
					{#if adjusts}<EffortControl {setup} notesInFlow {onEffort} {onToggleFast} {onSelectSpeed} />
					{:else if setup.effortNote}<p class="note" data-setting="effort">{setup.effortNote}</p>{/if}
				</div>
			{:else if setup?.effortNote}
				<p class="note" data-setting="effort">{setup.effortNote}</p>
			{/if}

			<div class="tiles" role="group" aria-label="Settings">
				{@render permission()}
				{#if newChat}
					<ProfileSelector sheetMode menuHost={pickerHosts.agent} />
					{#if agentNeeded}<p class="note needed" role="status" data-agent-requirement>{agentNeeded}</p>{/if}
				{:else}
					<ContextPillBar sheetMode {floating} menuHosts={pickerHosts} />
					{#if setup?.compact && onCompact}
						<button type="button" class="tile compact" class:lit={compactAsked} class:muted={!canCompact} data-setting="compact" aria-disabled={!canCompact || undefined}
							aria-label={compactAsked ? 'Press again to compact this chat' : `Compact this chat. ${compactWord}`} onmousedown={keepFocus} onclick={pressCompact}>
							<FoldVertical size={20} strokeWidth={1.75} aria-hidden="true" />
							<span><small>{compactWord}</small>{compactAsked ? (floating ? 'Click again' : 'Tap again') : canCompact ? 'Compact now' : 'Compact'}</span>
						</button>
						<span class="sr-only" role="status">{compactAsked ? 'Press again to compact this chat' : ''}</span>
					{/if}
				{/if}
				{@render awayTile()}
				{#if newChat && projectName}<WorkspaceFolderSelector sheetMode {floating} {projectName} />{/if}
			</div>
		</div>
	</div>
{/if}

<style>
	.composer-panel {
		position: absolute;
		/* Right above the row of buttons, whatever stands on it, and never past the 56px header. */
		inset: auto 0 58px;
		z-index: 23;
		max-height: calc(var(--app-viewport-height, 100dvh) - max(12px, env(safe-area-inset-bottom, 0px)) - env(safe-area-inset-top, 0px) - 122px);
		overflow: hidden;
		border-radius: 28px;
		background: var(--popover);
		color: var(--foreground);
		box-shadow: 0 0 0 1px var(--border), var(--shadow-l);
		display: flex;
	}
	.inner { flex: 1; min-width: 0; padding: 12px; overflow: hidden auto; overscroll-behavior: contain; scrollbar-width: none; }
	.inner::-webkit-scrollbar { display: none; }
	button { border: 0; background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; -webkit-tap-highlight-color: transparent; }
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }

	/* ── Tools ── */
	.tools { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin-bottom: 12px; }
	.tool { display: grid; justify-items: center; align-content: start; gap: 6px; padding: 2px 0; border-radius: 16px; font-size: 13px; line-height: 18px; text-align: center; overflow-wrap: anywhere; }
	.tool i { position: relative; display: grid; place-items: center; width: 54px; height: 54px; border-radius: 50%; background: var(--tile); font-style: normal; transition: background-color 0.2s; }
	.tool:active i { background: color-mix(in oklab, var(--foreground) 20%, var(--popover)); }
	.tool[aria-pressed='true'] i { background: var(--foreground); color: var(--background); }
	.tool.muted { color: var(--muted-foreground); }
	.tool.muted i { opacity: 0.6; }
	.count, .dot { position: absolute; top: -2px; right: -2px; box-shadow: 0 0 0 3px var(--popover); }
	.count { box-sizing: border-box; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 10px; background: var(--foreground); color: var(--background); font-size: 12px; font-weight: 650; line-height: 20px; text-align: center; font-variant-numeric: tabular-nums; }
	.warning .count { background: var(--warning); color: var(--warning-foreground); }
	.dot { top: 3px; right: 3px; width: 10px; height: 10px; border-radius: 50%; }
	.success .dot { background: var(--success); }
	.danger .dot { background: var(--destructive); }

	/* ── Model and effort ── */
	.composer-panel { --tile: color-mix(in oklab, var(--foreground) 7%, var(--popover)); }
	.engine { margin-bottom: 8px; padding: 2px 6px 8px; border-radius: 18px; background: var(--tile); }
	/* Fast and Ultrafast stream behind the whole card, not in a box of their own (speed-energy.css). */
	.engine { --under: var(--tile); --flow-inset: 0; --bar-y: 68px; position: relative; isolation: isolate; }
	.engine :global(.effort) { position: static; isolation: auto; }
	.engine-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; }
	.engine-head button { min-height: 44px; max-width: 100%; padding: 0 9px; border-radius: 12px; }
	.engine-head button:active { opacity: 0.55; }
	.model { min-width: 0; font-size: 17px; font-weight: 620; }
	.model span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.left { font-size: 14px; color: var(--muted-foreground); font-variant-numeric: tabular-nums; }
	.left.warning { color: color-mix(in oklab, var(--warning) 68%, var(--foreground)); }
	.left.danger { color: var(--destructive); }

	/* ── Settings: a name and its value ── */
	/* em: with large text the tiles take the full width before their words are cut. */
	.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, max(7.4em, 34%)), 1fr)); grid-auto-flow: dense; gap: 8px; font-size: 16px; }
	.tile, .tiles :global(.sheet-mode .ctx-chip) {
		position: relative;
		box-sizing: border-box;
		display: flex;
		align-items: center;
		gap: 11px;
		width: 100%;
		min-width: 0;
		height: auto;
		min-height: 58px;
		margin: 0;
		padding: 8px 13px;
		border: 0;
		border-radius: 18px;
		background: var(--tile);
		color: var(--foreground);
		font-size: 16px;
		font-weight: 580;
		line-height: 1.25;
		text-align: left;
		box-shadow: none;
	}
	.tile:active, .tiles :global(button.ctx-chip:active:not(:disabled)) { background: color-mix(in oklab, var(--foreground) 14%, var(--popover)); }
	.tiles :global(button.ctx-chip:not(:disabled)) { cursor: pointer; }
	.tiles :global(.ctx-chip:focus-visible) { outline: 2px solid var(--ring); outline-offset: 2px; }
	.tile > :global(svg), .tiles :global(.ctx-chip > svg) { flex: none; width: 20px; height: 20px; color: var(--muted-foreground); }
	.tile span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	.tile small { display: block; font-size: 13px; font-weight: 400; color: var(--muted-foreground); }
	.tile.danger, .tile.danger > :global(svg) { color: var(--destructive); }
	.tile.lit { background: var(--foreground); color: var(--background); }
	.tile.lit small, .tile.lit > :global(svg) { color: inherit; }
	.tile.compact { transition: background-color 0.18s, color 0.18s; }
	.tile.muted { color: var(--muted-foreground); cursor: default; }
	.tile.muted:active { background: var(--tile); }
	.note { grid-column: 1 / -1; margin: 0; padding: 2px 13px 4px; font-size: 13px; line-height: 18px; color: var(--muted-foreground); text-wrap: balance; }
	.inner > .note { padding-bottom: 10px; }
	.note.needed { color: color-mix(in oklab, var(--warning) 68%, var(--foreground)); }

	/* The New chat page's panel is words only. */
	.new-chat .tile > :global(svg), .new-chat .tiles :global(.ctx-chip > svg) { display: none; }

	/* The shared selectors (sheet mode), each drawn as a tile. Their wrappers
	   give way to the grid. A name is generated over the value, so the selectors
	   stay the shared components; their own aria-labels already say it. */
	.tiles :global(.sheet-mode:not(button, .ctx-chip)),
	.tiles :global(:is(.selector-wrapper, .execution-mode-bar, .mode-bar-row, .branch-wt-row, .mode-selector, .branch-selector, .workspace-selector)) { display: contents; }
	.tiles :global(.runner-badge-wrap) { position: relative; display: flex; gap: 4px; align-items: center; width: auto; min-width: 0; margin: 0; padding: 0; }
	.tiles :global(.runner-badge-wrap > .ctx-chip) { flex: 1; }
	.tiles :global(.ctx-chip::before) { position: absolute; top: calc(50% - 18px); left: 44px; right: 13px; overflow: hidden; font-size: 13px; font-weight: 400; line-height: 1.25; text-overflow: ellipsis; white-space: nowrap; color: var(--muted-foreground); }
	.new-chat .tiles :global(.ctx-chip::before) { left: 13px; }
	.tiles :global(.ctx-chip:is(.wt-indicator) .wt-value), .tiles :global(.ctx-chip:not(.wt-indicator) .ctx-chip-label) { flex: 1; min-width: 0; max-width: none; padding-top: 1.02em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 16px; font-weight: 580; color: inherit; text-align: left; }
	.tiles :global(.ctx-chip .folder-count) { padding-top: 1.35em; color: var(--muted-foreground); font-size: 13px; }
	.tiles :global(.context-selector-btn::before) { content: 'Agent'; }
	.tiles :global(.ctx-chip.runner::before), .tiles :global(.mode-trigger::before), .tiles :global(.degraded::before),
	.tiles :global(.ctx-chip.readonly:not(.wt-indicator):is(:has(.lucide-monitor), :has(.lucide-monitor-off))::before) { content: 'Runs on'; }
	.tiles :global(.repo-chip::before) { content: 'Project'; }
	.tiles :global(:is(.branch-btn, .branch-trigger)::before), .tiles :global(.ctx-chip.readonly:has(.branch-name)::before) { content: 'Branch'; }
	/* Worktree's name is real text: the row takes its own name from it. */
	.tiles :global(.wt-indicator .ctx-chip-label) { position: absolute; top: calc(50% - 18px); left: 44px; font-size: 13px; font-weight: 400; line-height: 1.25; color: var(--muted-foreground); }
	/* The Project tile names the project; the Branch tile the branch alone. */
	.tiles :global(.branch-btn :is(.project-name, .separator, .lucide-folder-closed)) { display: none; }
	/* No chevron. A fixed tile keeps its lock and lies flat. */
	.tiles :global(.ctx-chip > :is(.lucide-chevron-down, .ctx-chip-chev)) { display: none; }
	.tiles :global(.ctx-chip.readonly) { background: transparent; box-shadow: inset 0 0 0 1px var(--border); }
	.tiles :global(.ctx-chip.readonly > .lucide-lock) { width: 14px; height: 14px; }
	.tiles :global(.ctx-chip:is(.runner.busy, .degraded) .ctx-chip-label) { color: var(--warning); }
	/* "Fixed for this chat", "Move to another worker": heard, not shown. */
	.tiles :global(.ctx-chip > .ctx-chip-sub) { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
	.tiles :global(.queued-cancel) { flex: none; width: 44px; height: 44px; margin: 0; border-radius: 50%; }
	/* Three tiles: the last one takes the row. The New chat page names the project at its top: Folders is for more beside it. */
	.new-chat .tile[data-setting='away']:is(:last-child, :has(+ .note:last-child)) { grid-column: 1 / -1; }
	.new-chat .tiles :global(.repo-chip::before) { content: 'Folders'; }
	/* A selector that opens in place (folders, branch) takes a full row. */
	.tiles :global(:is(.branch-dropdown, .workspace-dropdown)) { position: static; grid-column: 1 / -1; width: auto; min-width: 0; max-width: none; max-height: none; margin: 0; box-shadow: none; animation: none; }

	.tiles :global(:is(.dropdown-item, .branch-search-input, .project-option, .add-project, .project-search input)) { min-height: 44px; }
	.tiles :global(.branch-search-input) { font-size: 16px; }
	.tiles :global(.remove-folder) { width: 44px; height: 44px; }

	@media (prefers-reduced-motion: reduce) { .tool i, .tile.compact { transition: none; } }
</style>
