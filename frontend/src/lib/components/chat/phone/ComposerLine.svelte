<script lang="ts">
	/**
	 * The line above the phone composer's box (docs/specs/phone-chat-controls.md).
	 *
	 * At rest it is the status line: the model, its effort and how full this
	 * chat's context is, each one tap from changing or reading more. The track
	 * under it fills with the context. A plan limit is named only when it is
	 * nearly used up. It never says that the agent works: the transcript does.
	 *
	 * The tools take its place while the tool button (ComposerToolButton) is open:
	 * one row that scrolls sideways. The effort bar takes it after a tap on the
	 * effort, with the speed's bolt at its end. Neither moves the box, the keyboard or the send button. Choosing,
	 * the button, a tap elsewhere, Escape and Android Back put the line back.
	 */
	import { onDestroy, tick, untrack } from 'svelte';
	import { Globe, ListChecks, Lock, Moon, Shield, ShieldOff, SlidersHorizontal, SquareTerminal, Vault } from 'lucide-svelte';
	import { overlayEntry } from '$lib/navigation/app-history.svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { clusterProjects, profiles, projects, sessions } from '$lib/stores/app-data.svelte';
	import { gitStatus } from '$lib/stores/git.svelte';
	import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
	import { vaultSummary } from '$lib/stores/vault';
	import { refreshWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
	import { selfWorkerName, workerDisplayName } from '$lib/components/ui/worker-name';
	import { fastAppliesNotice, speedAppliesNotice } from '$lib/utils/fast-outcome';
	import EffortBar from '../EffortBar.svelte';
	import SpeedBolt from '../SpeedBolt.svelte';
	import SpeedLabel from '../SpeedLabel.svelte';
	import { SPEED_NAMES, effortSpeedLabel, pickedSpeed, shownSpeed, ultrafastCost, type ComposerSpeed } from '../speed-tier';
	import '../speed-energy.css';
	import type { ComposerSetupState, ComposerSheetKind, ComposerTasksState, ComposerUsageState, TerminalToggle } from '../composer-shell';
	import { popBack, popOut, vaultTool } from './composer-tools';
	import { ACCESS_LABEL, ACCESS_SHORT } from './quick-controls';

	interface Props {
		/** A new chat, before its first message. */
		newChat: boolean;
		/** The tools are out. */
		toolsOpen?: boolean;
		/** The button the tools come out of. */
		toolButton?: () => HTMLElement | null;
		trayId?: string;
		/** A sheet is open, and which one: for the expanded states. */
		sheetOpen: boolean;
		openSheet?: ComposerSheetKind | null;
		onOpenSheet?: (kind: ComposerSheetKind) => void;
		/** What runs this chat. */
		setup?: ComposerSetupState | null;
		usage?: ComposerUsageState | null;
		onEffort?: (value: string) => void;
		/** The bolt, for a model with Fast alone and for one with Ultrafast too. */
		onToggleFast?: () => void;
		onSelectSpeed?: (speed: ComposerSpeed) => void | Promise<unknown>;
		/** Running tasks and watches; Tasks is in the row only while there are any. */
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
		newChat, toolsOpen = $bindable(false), toolButton = () => null, trayId = 'composer-tools', sheetOpen, openSheet = null, onOpenSheet,
		setup = null, usage = null, onEffort, onToggleFast, onSelectSpeed, tasks = null, browserOpen = false, onBrowserToggle, onBrowserPreload, terminal, panelId, agentNeeded = null
	}: Props = $props();
	const uid = $props.id();

	// ── The words on the line ─────────────────────────────────────────────
	const reading = $derived(usage?.read ? usage : null);
	const contextWords = $derived(
		!reading ? 'Usage' : reading.used !== null ? `Context ${reading.used}` : reading.over ? 'Context over limit' : `Context ${reading.percent}%`
	);
	const usageName = $derived(
		[
			!reading ? 'Usage'
				: reading.used !== null ? `Context and usage: ${reading.used} tokens in this chat's context`
				: reading.over ? "Context and usage: this chat's context is over the limit"
				: `Context and usage: this chat's context is ${reading.percent}% full`,
			usage?.plan?.text ?? ''
		].filter(Boolean).join(', ')
	);
	const filled = $derived(!reading || reading.used !== null ? 0 : reading.over ? 1 : Math.max(0.02, reading.percent / 100));

	// ── Where the chat runs, for Setup's name ─────────────────────────────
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
		'Setup: ' + [
			agentName ?? agentNeeded ?? 'no agent',
			workerName ? `runs on ${workerName}` : '',
			projectName ?? 'no project',
			projectName && branch ? `branch ${branch}` : '',
			setup?.away ? 'Away mode on' : ''
		].filter(Boolean).join(', ')
	);
	// The names in Setup's label come from this list, on a new chat too.
	$effect(() => {
		if (!$workerInstalls) void refreshWorkerPresence().catch(() => {});
	});

	// ── The tools ─────────────────────────────────────────────────────────
	interface Tool {
		id: 'browser' | 'terminal' | 'vault' | 'tasks' | 'permission' | 'setup';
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
		/** Why it cannot run here; it still answers a tap, and the panel says it. */
		muted?: string | null;
		away?: boolean;
	}
	const vault = $derived(vaultTool($vaultSummary, newChat));
	const sheetTool = (kind: ComposerSheetKind) => ({ expanded: sheetOpen && openSheet === kind, controls: panelId, run: () => onOpenSheet?.(kind) });
	const tools = $derived.by<Tool[]>(() => {
		const all: Tool[] = [];
		if (onBrowserToggle) all.push({ id: 'browser', icon: Globe, text: 'Browser', label: 'Toggle live browser view', pressed: browserOpen, preload: onBrowserPreload, run: onBrowserToggle });
		if (terminal) all.push({ id: 'terminal', icon: SquareTerminal, text: 'Terminal', label: 'Toggle terminal', pressed: terminal.open, preload: terminal.preload, muted: terminal.disabledReason, run: terminal.toggle });
		if (vault) {
			const summary = $vaultSummary!;
			const tool: Tool = {
				id: 'vault', icon: Vault, text: 'Vault', label: vault.label, expanded: $openHeaderDropdown === 'vault', controls: summary.panelId, run: () => summary.open(),
				count: vault.state === 'waiting' ? summary.pending : undefined,
				tone: vault.state === 'waiting' ? 'warning' : vault.state === 'error' ? 'danger' : vault.state === 'active' ? 'success' : undefined
			};
			// What the button's mark is about must not be off the screen's edge.
			if (vault.state === 'waiting' || vault.state === 'error') all.unshift(tool);
			else all.push(tool);
		}
		if (tasks?.shown && onOpenSheet) all.push({ id: 'tasks', icon: ListChecks, text: 'Tasks', label: `${tasks.label}. Open the list`, count: tasks.running || undefined, ...sheetTool('tasks') });
		if (setup && onOpenSheet) {
			const mode = setup.accessMode ?? '';
			all.push({
				id: 'permission', icon: setup.bypass ? ShieldOff : Shield, text: ACCESS_SHORT[mode] ?? 'Permission',
				label: `Permission mode: ${ACCESS_LABEL[mode] ?? 'loading'}`, tone: setup.bypass ? 'danger' : undefined, ...sheetTool('permissions')
			});
		}
		if (onOpenSheet) all.push({ id: 'setup', icon: SlidersHorizontal, text: 'Setup', label: setupLabel, away: setup?.away, ...sheetTool('setup') });
		return all;
	});

	let root = $state<HTMLElement | null>(null);
	let tray = $state<HTMLElement | null>(null);
	/** The row stays in the page until its last tool is back in the button. */
	let trayShown = $state(false);
	/** How far below the row the button is: the row's box reaches it, so nothing cuts the tools off on the way. */
	let drop = $state(0);
	const chips = () => [...(tray?.querySelectorAll<HTMLElement>('.tool') ?? [])];

	/** Which way the row can still scroll: the edge fades only there. */
	let more = $state({ before: false, after: false });
	function readEdges() {
		if (tray) more = { before: tray.scrollLeft > 2, after: tray.scrollLeft + tray.clientWidth < tray.scrollWidth - 2 };
	}

	let wasOpen = false;
	$effect(() => {
		const open = toolsOpen;
		if (open === wasOpen) return;
		wasOpen = open;
		untrack(() => void (open ? showTools() : hideTools()));
	});
	async function showTools() {
		effortOpen = false;
		entry.opened();
		const button = toolButton();
		drop = button && root ? Math.max(0, Math.round(button.getBoundingClientRect().bottom - root.getBoundingClientRect().bottom)) : 0;
		const fresh = !trayShown;
		trayShown = true;
		await tick();
		if (!toolsOpen || !tray) return;
		if (fresh) tray.scrollLeft = 0;
		readEdges();
		popOut(chips(), button);
		if (byKeys) chips()[0]?.focus({ preventScroll: true });
	}
	async function hideTools() {
		entry.dismissed();
		if (tray?.contains(document.activeElement)) toolButton()?.focus({ preventScroll: true });
		await popBack(chips(), toolButton());
		if (!toolsOpen) trayShown = false;
	}

	let byKeys = false;
	/** The tool button was pressed. */
	export function toggleTools(keys = false): void {
		byKeys = keys;
		toolsOpen = !toolsOpen;
	}
	function run(tool: Tool) {
		// First: its own history step must not land on top of the panel's.
		toolsOpen = false;
		tool.run();
	}

	// ── The effort bar ────────────────────────────────────────────────────
	let effortOpen = $state(false);
	let level = $state<{ text: string; down: boolean }>();
	let effortTimer: ReturnType<typeof setTimeout> | undefined;
	const effortAdjusts = $derived(!!onEffort && !setup?.modelLocked && (setup?.effortOptions?.length ?? 0) > 0);
	const speed = $derived(setup?.speed ?? null);
	const speedAdjusts = $derived(!!speed && !setup?.modelLocked);
	/** There is something to change on the bar. */
	const barAdjusts = $derived(effortAdjusts || speedAdjusts);
	/** The speed the next turn asks for, drawn into the effort word. */
	const lineSpeed = $derived(speed ? shownSpeed({ ...speed, fastSupported: true }) : 'standard');
	/** A model with Fast and no levels: the word names the setting, not its value, so it keeps one width.
	    Locked, there is nothing to set: it names the speed, when that is not Standard. */
	const effortWord = $derived(setup?.effort || (speedAdjusts ? 'Speed' : lineSpeed === 'standard' ? '' : SPEED_NAMES[lineSpeed]));
	/** The speed the bolt shows: the newest one asked for. */
	let stepped = $state<ComposerSpeed>();
	const speedNow = $derived(speed ? (stepped ?? pickedSpeed(speed)) : 'standard');
	/** What a speed costs and when a change counts: over the bar while it is open, and only when there is something to say. */
	const speedNotes = $derived.by(() => {
		if (!speed || !speedAdjusts || speed.fastPending) return [];
		const notes: { id: string; text: string }[] = [];
		if (speedNow !== 'standard') {
			notes.push(speed.ultrafastSupported ? { id: 'ultrafast-cost', text: ultrafastCost(speed.ultrafastBilling, true) } : { id: 'fast-cost', text: 'Fast costs more' });
		}
		if (speed.fastWaitsForNextMessage) {
			notes.push({ id: 'fast-applies-notice', text: speed.ultrafastSupported ? speedAppliesNotice(pickedSpeed(speed)) : fastAppliesNotice(speed.fastEnabled) });
		}
		return notes;
	});
	/** The bar shows where the thumb landed before the line comes back. */
	const EFFORT_REST_MS = 380;

	async function openEffort(keys: boolean) {
		if (!barAdjusts) return onOpenSheet?.('setup');
		clearTimeout(effortTimer);
		toolsOpen = false;
		effortOpen = true;
		entry.opened();
		await tick();
		if (keys) root?.querySelector<HTMLElement>('.effort :is(input, button)')?.focus({ preventScroll: true });
	}
	/** The bolt was reached for: a level that is resting no longer closes the bar. */
	const stay = () => clearTimeout(effortTimer);
	function closeEffort() {
		if (!effortOpen) return;
		clearTimeout(effortTimer);
		const held = root?.querySelector('.effort')?.contains(document.activeElement);
		effortOpen = false;
		entry.dismissed();
		if (held) void tick().then(() => root?.querySelector<HTMLElement>('[data-line="effort"]')?.focus({ preventScroll: true }));
	}
	function pickEffort(value: string) {
		if (value !== setup?.effortValue) onEffort?.(value);
		clearTimeout(effortTimer);
		effortTimer = setTimeout(closeEffort, EFFORT_REST_MS);
	}
	// Another model or chat may have other levels, or none.
	$effect(() => { if (!barAdjusts) untrack(closeEffort); });

	// ── Putting the line back ─────────────────────────────────────────────
	const busy = $derived(toolsOpen || effortOpen);
	function putBack() {
		toolsOpen = false;
		closeEffort();
	}
	const entry = overlayEntry('composerLine', putBack);
	// Another chat starts from its own line.
	let chat: string | null | undefined;
	$effect(() => {
		const next = $activeSession.sessionId ?? null;
		if (chat !== undefined && next !== chat) untrack(putBack);
		chat = next;
	});
	onDestroy(() => {
		clearTimeout(effortTimer);
		if (untrack(() => busy)) entry.dismissed();
		entry.release();
	});
	function pressElsewhere(event: PointerEvent) {
		if (!busy || !(event.target instanceof Element)) return;
		if (event.target.closest('.tool, .effort') && root?.contains(event.target)) {
			if (event.target.closest('.effort .fast-toggle')) stay();
			return;
		}
		if (toolButton()?.contains(event.target)) return;
		putBack();
	}
	function escape(event: KeyboardEvent) {
		if (!busy || event.key !== 'Escape' || event.defaultPrevented) return;
		event.preventDefault();
		event.stopPropagation();
		putBack();
	}
	function arrows(event: KeyboardEvent) {
		const step = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
		const all = chips();
		const at = all.indexOf(document.activeElement as HTMLElement);
		if (!step || at < 0) return;
		event.preventDefault();
		all[Math.max(0, Math.min(all.length - 1, at + step))].focus();
	}
	/** A press on the line keeps the focus, so an open keyboard stays open. */
	const keepFocus = (event: MouseEvent) => event.preventDefault();
</script>

<svelte:window onpointerdowncapture={pressElsewhere} onkeydowncapture={escape} />

<div class="composer-line" class:out={trayShown || effortOpen} bind:this={root} data-no-drawer-swipe>
	<div class="status" class:aside={busy} role="group" aria-label="Model and usage" inert={busy}>
		<div class="words">
			{#if setup?.model}
				<button type="button" class="word model" data-line="model" aria-haspopup="dialog" aria-controls={panelId} aria-expanded={sheetOpen && openSheet === 'model'}
					aria-label={`Model: ${setup.model}${setup.modelLocked ? ', locked for this chat' : ''}`} onmousedown={keepFocus} onclick={() => onOpenSheet?.('model')}
				>{#if setup.modelLocked}<Lock size={13} strokeWidth={2} aria-hidden="true" />{/if}<span class="cut">{setup.model}</span></button>
			{/if}
			{#if effortWord}
				<button type="button" class="word" data-line="effort" aria-label={setup?.effort ? effortSpeedLabel('Effort: ', setup.effort, lineSpeed) : `Speed: ${speed?.fastPending ? 'loading' : SPEED_NAMES[lineSpeed]}`} aria-expanded={barAdjusts ? effortOpen : undefined}
					disabled={setup?.modelLocked} onmousedown={keepFocus} onclick={(event) => void openEffort(event.detail === 0)}><SpeedLabel text={effortWord} speed={lineSpeed} bolt={!!speed} /></button>
			{/if}
			<button type="button" class="word usage" data-line="usage" class:warning={reading?.severity === 'warning'} class:danger={reading?.severity === 'danger' || reading?.over}
				aria-haspopup="dialog" aria-controls={panelId} aria-expanded={sheetOpen && openSheet === 'usage'} aria-label={usageName} onmousedown={keepFocus} onclick={() => onOpenSheet?.('usage')}
			>{#if usage?.plan}<span class="plan" class:danger={usage.plan.over}>{usage.plan.text}</span>{/if}<span class="context" class:yields={!!usage?.plan}>{contextWords}</span></button>
		</div>
		{#if !newChat}<div class="track" data-context-track aria-hidden="true"><i class={reading?.over ? 'danger' : reading?.severity} style:transform={`scaleX(${filled})`}></i></div>{/if}
	</div>

	{#if effortOpen && setup}
		<div class="effort speed-energy" role="group" aria-label={effortAdjusts ? 'Reasoning effort' : 'Speed'}
			class:fast-active={speedAdjusts && !!speed?.fastEnabled && !speed.fastPending} class:ultrafast-active={speedAdjusts && lineSpeed === 'ultrafast'}>
			{#if effortAdjusts && setup.effortOptions}
				<span class="level" aria-hidden="true">{level?.text}</span>
				<EffortBar options={setup.effortOptions} value={setup.effortValue} defaultValue={setup.effortDefault} deferred names={false} bind:level onSelect={pickEffort} />
			{:else}
				<span class="level alone">{[setup.effort, speed?.fastPending ? 'Speed' : SPEED_NAMES[speedNow]].filter(Boolean).join(', ')}</span>
			{/if}
			{#if speed && speedAdjusts}
				<SpeedBolt {...speed} size={18} onmousedown={keepFocus} bind:shown={stepped}
					onToggleFast={() => { stay(); onToggleFast?.(); }} onSelectSpeed={(next) => { stay(); return onSelectSpeed?.(next); }} />
			{/if}
			<div class="notes" role="status">
				{#each speedNotes as note (note.id)}<p data-testid={note.id}>{note.text}</p>{/each}
			</div>
		</div>
	{/if}

	{#if trayShown}
		<!-- svelte-ignore a11y_no_noninteractive_element_interactions, a11y_interactive_supports_focus -->
		<div class="tray" id={trayId} role="toolbar" aria-label="Chat tools" inert={!toolsOpen} bind:this={tray} class:before={more.before} class:after={more.after}
			style:--drop={`${drop}px`} onscroll={readEdges} onkeydown={arrows}>
			{#each tools as tool (tool.id)}
				{@const Icon = tool.icon}
				<button
					type="button"
					class="tool {tool.tone ?? ''}"
					class:muted={!!tool.muted}
					data-tool={tool.id}
					data-controls-trigger={tool.id === 'setup' ? '' : undefined}
					data-tasks-trigger={tool.id === 'tasks' ? '' : undefined}
					aria-label={tool.label}
					aria-pressed={tool.pressed}
					aria-haspopup={tool.expanded === undefined ? undefined : 'dialog'}
					aria-expanded={tool.expanded}
					aria-controls={tool.controls}
					aria-describedby={tool.muted ? `${uid}-${tool.id}-why` : undefined}
					onpointerdown={tool.preload}
					onfocus={tool.preload}
					onmousedown={keepFocus}
					onclick={() => run(tool)}
				>
					<Icon size={18} strokeWidth={1.75} aria-hidden="true" />
					{tool.text}
					{#if tool.count}<span class="count" aria-hidden="true">{tool.count > 9 ? '9+' : tool.count}</span>
					{:else if tool.id === 'vault' && tool.tone}<span class="dot" aria-hidden="true"></span>{/if}
					{#if tool.away}<Moon size={14} strokeWidth={2} aria-hidden="true" />{/if}
				</button>
				{#if tool.muted}<span class="sr-only" id={`${uid}-${tool.id}-why`}>{tool.muted}</span>{/if}
			{/each}
		</div>
	{/if}
</div>

<style>
	.composer-line { position: relative; container-type: inline-size; }
	/* Over the box while the tools pass it on their way out of the button, and over
	   what stands above the line while the effort bar has a note to show there. */
	.composer-line.out { z-index: 21; }

	button {
		border: 0;
		background: transparent;
		color: inherit;
		font: inherit;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
	}
	button:focus-visible { outline: 2px solid var(--ring); outline-offset: -3px; border-radius: 12px; }

	/* ── Status ─────────────────────────────────────────────────────────── */
	.status {
		padding: 0 14px 6px;
		transition: opacity 0.16s ease, transform var(--dur-move) var(--spring-move), visibility 0s;
	}
	.status.aside { visibility: hidden; opacity: 0; transform: translateY(-6px); transition: opacity 0.12s ease, transform var(--dur-quick) ease, visibility 0s linear 0.12s; }
	/* With very large text the reading takes a second line rather than being cut. */
	.words { display: flex; flex-wrap: wrap; align-items: center; margin: 0 -8px; }
	.word {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
		flex: none;
		min-width: 44px;
		min-height: 44px;
		padding: 0 8px;
		color: var(--muted-foreground);
		font-size: 15px;
		line-height: 20px;
		white-space: nowrap;
		font-variant-numeric: tabular-nums;
	}
	.word:active { opacity: 0.55; }
	.word:disabled { cursor: default; opacity: 1; }
	.word.model { max-width: 46%; color: var(--foreground); font-weight: 550; }
	.cut { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	.usage { gap: 12px; margin-left: auto; }
	.usage.warning .context, .plan { color: color-mix(in oklab, var(--warning) 68%, var(--foreground)); }
	.usage.danger .context, .plan.danger { color: var(--destructive); }
	/* Narrow, with a limit to name: the track and the button's name keep the reading. */
	@container (max-width: 21.5rem) { .context.yields { display: none; } }

	.track { height: 2px; overflow: hidden; border-radius: 1px; background: color-mix(in oklab, var(--foreground) 12%, transparent); }
	.track i { display: block; height: 100%; border-radius: inherit; background: var(--foreground); transform-origin: 0 50%; transition: transform var(--dur-move) var(--spring-move), background-color 0.2s ease; }
	.track i.warning { background: var(--warning); }
	.track i.danger { background: var(--destructive); }

	/* ── Effort ─────────────────────────────────────────────────────────── */
	.effort {
		--slider-height: 34px;
		/* The bar is 14px from the screen's edges; the glow (speed-energy.css) reaches past it. */
		position: absolute;
		inset: auto 6px 4px;
		display: flex;
		align-items: center;
		gap: 14px;
		padding: 5px 8px;
		border-radius: 14px;
		isolation: isolate;
		animation: line-in var(--dur-move) var(--spring-move);
	}
	.effort .level { flex: none; min-width: 4.4em; font-size: 15px; font-weight: 550; color: var(--foreground); }
	.effort :global(.effort-bar) { flex: 1; min-width: 0; }
	.effort .level.alone { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	/* A model with one level: the level is a button. */
	.effort :global(.single) { min-height: 44px; margin-block: -5px; border-radius: 12px; font-size: 15px; }
	/* The desktop's bolt, as high as the bar, on a 44px target of one width in every speed. */
	.effort :global(.fast-toggle) { position: relative; flex: none; width: 44px; height: 34px; border-radius: 8px; }
	.effort :global(.fast-toggle)::after { content: ''; position: absolute; inset: -5px 0; }
	.effort :global(.fast-toggle svg + svg) { margin-left: -7px; }
	/* A touch screen keeps :hover on what was tapped last. */
	@media (hover: none) { .effort :global(.fast-toggle:not(.on):hover) { color: var(--muted-foreground); } }
	/* Floats: it takes no room and no taps. */
	.notes {
		position: absolute;
		inset: auto 8px calc(100% + 6px);
		pointer-events: none;
	}
	.notes:not(:empty) { padding: 8px 10px; border-radius: 12px; background: var(--popover); box-shadow: 0 0 0 1px var(--menu-border), var(--menu-shadow); }
	.notes p { margin: 0; font-size: 13px; line-height: 18px; text-wrap: balance; color: var(--muted-foreground); }
	.notes p + p { margin-top: 4px; }
	@keyframes line-in { from { opacity: 0; transform: translateX(-10px) scaleX(0.96); } }

	/* ── Tools ──────────────────────────────────────────────────────────── */
	.tray {
		--l: 0px;
		--r: 0px;
		position: absolute;
		/* To the screen's own edges, and down over the button they come from. */
		inset: auto -10px calc(var(--drop, 0px) * -1);
		display: flex;
		gap: 6px;
		padding: 0 14px calc(var(--drop, 0px) + 4px);
		overflow: auto hidden;
		overscroll-behavior-x: contain;
		scrollbar-width: none;
		pointer-events: none;
		mask-image: linear-gradient(to right, transparent, black var(--l), black calc(100% - var(--r)), transparent);
	}
	.tray::-webkit-scrollbar { display: none; }
	.tray.before { --l: 36px; }
	.tray.after { --r: 36px; }
	.tool {
		display: inline-flex;
		align-items: center;
		flex: none;
		gap: 7px;
		min-width: 44px;
		height: 44px;
		padding: 0 14px 0 12px;
		border-radius: var(--composer-btn-radius, 22px);
		/* A step above the box's own fill: they pass over it, and a docked prompt puts the box behind them. */
		background: color-mix(in oklab, var(--foreground) 11%, var(--background));
		color: var(--foreground);
		font-size: 15px;
		white-space: nowrap;
		pointer-events: auto;
	}
	.tool:active, .tool[aria-pressed='true'] { background: color-mix(in oklab, var(--foreground) 20%, var(--background)); }
	.tool > :global(svg) { flex: none; color: var(--muted-foreground); }
	.tool[aria-pressed='true'] > :global(svg) { color: var(--foreground); }
	.tool.muted { color: var(--muted-foreground); }
	.tool.muted > :global(svg) { opacity: 0.6; }
	.tool[data-tool='permission'].danger, .tool[data-tool='permission'].danger > :global(svg) { color: var(--destructive); }
	.count {
		box-sizing: border-box;
		min-width: 18px;
		height: 18px;
		padding: 0 5px;
		border-radius: 999px;
		background: color-mix(in oklab, var(--foreground) 16%, transparent);
		font-size: 12px;
		font-weight: 650;
		line-height: 18px;
		text-align: center;
		font-variant-numeric: tabular-nums;
	}
	.warning .count { background: var(--warning); color: var(--warning-foreground); }
	.dot { width: 7px; height: 7px; border-radius: 50%; }
	.success .dot { background: var(--success); }
	.danger .dot { background: var(--destructive); }

	@media (prefers-reduced-motion: reduce) {
		.status, .status.aside, .track i { transition: none; }
		.effort { animation: none; }
	}
</style>
