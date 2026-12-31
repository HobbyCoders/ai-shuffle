<script lang="ts">
	/**
	 * The phone's sheets (docs/specs/phone-chat-controls.md): one question each,
	 * in the shape of every phone submenu.
	 *
	 * The composer's status line opens Model and Usage; the panel behind the tool
	 * button (ComposerPanel) opens them on a new chat, and Permission, Tasks
	 * (RunningTasksList), Agent, "Runs on" and Project in any. Those last three
	 * host the shared selector's own menu (menuHost, picker-hosts): the selector
	 * on the panel opens it, and the sheet follows. A pick closes the sheet to
	 * what is under it. Bypass asks once more before it is on. Prompts never
	 * render here: they dock above the composer (MobilePromptDock).
	 *
	 * On a desktop (`floating`) the same lists float next to what opened them, with
	 * no scrim, grip or history entry of their own, and a press elsewhere closes them.
	 *
	 * ControlsDock (shared $lib) computes every value and owns the open state;
	 * this component only renders and reports intent.
	 */
	import { tick, untrack } from 'svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { appHistory, holdEntry, registerOverlayKeys } from '$lib/navigation/app-history.svelte';
	import { page } from '$app/state';
	import { Check, ChevronLeft, X } from 'lucide-svelte';
	import { activeSession, streamingSessions } from '$lib/stores/active-session';
	import { apiUserSessions, sessions } from '$lib/stores/app-data.svelte';
	import { launchRows, startedChats } from '$lib/utils/background-work';
	import { openChatRow, scheduledWake } from '$lib/components/chat/stoppable-work';
	import { wakeWord } from '$lib/components/layout/session-card-data';
	import { watches } from '$lib/stores/watches';
	import { swarms } from '$lib/stores/swarms';
	import { watchChats, chatAnswer } from '$lib/stores/watch-chats';
	import {
		buildRows,
		buildWatchRows,
		chatExistsFrom,
		chatsToConfirm,
		plural,
		watchCount,
		watchesForChat
	} from '$lib/components/chat/running-tasks';
	import { closeDropdown } from '$lib/stores/header-dropdowns';
	import ContextUsageBar from '$lib/components/chat/ContextUsageBar.svelte';
	import RunningTasksList from '$lib/components/chat/RunningTasksList.svelte';
	import ModelPickerPanel from '$lib/components/settings/ModelPickerPanel.svelte';
	import { pickerHoldsFocus } from '$lib/components/settings/model-picker-focus';
	import { wrapTabWithin } from '$lib/components/ui/focus-trap';
	import { shieldTaps } from '$lib/components/ui/tap-shield';
	import { portal } from '$lib/components/ui/portal';
	import { growsWithContent, provideSheetLayers } from '$lib/components/ui/sheet-layers';
	import '$lib/components/ui/phone-sheet.css';
	import type { PickerGroup } from '$lib/constants/model-picker';
	import type { ComposerPlanLow, ComposerSheetProps as Props } from '$lib/components/chat/composer-shell';
	import { usageSeverity } from '../context-usage';
	import {
		ACCESS_LABEL, ACCESS_LINE, BYPASS, VelocityTracker, dragAxis, settlesClosed, taskSummary
	} from './quick-controls';
	import type { ComposerSheetKind } from '$lib/components/chat/composer-shell';
	import { pickerHosts } from './picker-hosts.svelte';
	import { panelOut } from './composer-tools';
	import { computeFloatingPosition } from '$lib/components/ui/floating-menu';
	import type { UsagePane } from '$lib/components/chat/usage-account';

	let {
		open, floating = false, sheet = null, onTasksChange, onUsageChange, onClose, onOpenSheet, panelId = 'mobile-composer-panel',
		modelOptions, modelGroups, modelValue, modelLabel, modelNotice, onModelSelect, modelLocked = false,
		modelLockedNote = 'The model is locked for this chat.',
		contextChoice, onContextChoiceSelect, contextStandardTokens, onContextStandardChange,
		showCodeControls = true, permissionOptions, permissionValue, permissionPending = false, permissionUpdating = false, onPermissionSelect,
		onUsageOpenChange
	}: Props = $props();
	const uid = $props.id();

	/** The sheet that is up, or was last. */
	let kind = $state<ComposerSheetKind>('model');
	/** The control on the composer that opens each sheet: focus returns there. A tool closes the panel, so Tasks returns to the button that holds it. */
	const TOOLS = '.phone-composer [data-tools-toggle]';
	const PANEL = '.composer-panel';
	const KIND_OPENER: Record<ComposerSheetKind, string> = {
		model: `.composer-line [data-line="model"], ${PANEL} [data-setting="model"]`,
		usage: `.composer-line [data-line="usage"], ${PANEL} [data-setting="usage"]`,
		permissions: `${PANEL} [data-setting="permissions"]`,
		tasks: TOOLS,
		agent: `${PANEL} .context-selector-btn`,
		runner: `.new-chat-start .where-worker, ${PANEL} :is(.ctx-chip.runner, .mode-trigger)`,
		project: TOOLS
	};
	/** What the list belongs to: where a floating one stands, and where focus returns. */
	const opener = () => (floating && kind === 'project' ? document.querySelector<HTMLElement>('.project-names [data-name="More"]') : null)
		?? document.querySelector<HTMLElement>(KIND_OPENER[kind]) ?? document.querySelector<HTMLElement>(TOOLS);
	// ── Derived state ─────────────────────────────────────────────────────
	const railGroups = $derived.by<PickerGroup[]>(() => {
		if (modelGroups?.length) return modelGroups;
		const groups = new Map<string, PickerGroup>();
		for (const option of modelOptions) {
			if (!groups.has(option.groupKey)) groups.set(option.groupKey, {
				key: option.groupKey, name: option.group, subtext: option.groupSubtext,
				glyph: 'custom', isApi: false
			});
		}
		return [...groups.values()];
	});
	// Tool access exists in code chats; chat and voice run a fixed tool surface.
	const accessShown = $derived(showCodeControls);
	// While the chat's own access is still loading (#418) no mode is selected:
	// showing Ask would be a guess.
	const accessValue = $derived(permissionPending ? '' : (permissionValue ?? 'default'));
	// Count the rows the running-tasks list shows: a swarm is one row, and
	// chats this one started are rows of their own.
	const launches = $derived(launchRows($activeSession));
	const runRows = $derived(
		buildRows({
			tasks: $activeSession.activeTasks ?? [],
			swarms: Object.values($swarms.bySession[$activeSession.sessionId ?? ''] ?? {}),
			messages: launches,
			chats: startedChats({ messages: launches, sessions: $sessions ?? [], streaming: $streamingSessions ?? new Set<string>() }),
			defaultWorker: ''
		})
	);
	const runningTasks = $derived(runRows.filter((r) => r.type !== 'chat'));
	const runningChats = $derived(runRows.length - runningTasks.length);
	const runningCount = $derived(runRows.length);
	// This chat's watches (#371) open the same list: the ones it created, and
	// any whose creating chat is gone (watchesForChat, as the list itself does).
	// They are long-lived, so they get the chip but not the Controls badge,
	// which means work running now.
	const accountWatchRows = $derived(buildWatchRows($watches.list));
	const listedChats = $derived(new Set(($sessions ?? []).map((s) => s.id)));
	const chatWatchRows = $derived(
		watchesForChat(accountWatchRows, $activeSession.sessionId, chatExistsFrom(listedChats, (id) => chatAnswer($watchChats, id)))
	);
	$effect(() => watchChats.confirm(chatsToConfirm(accountWatchRows, $activeSession.sessionId, listedChats)));
	const liveWatches = $derived(chatWatchRows.length);
	const pausedWatches = $derived(chatWatchRows.filter((w) => w.state === 'paused').length);
	// A worker chosen for new watches stays changeable with no watch live on
	// the account (#565), as the list's preference-only state.
	// The wake-up a resting chat waits for is in the list too, and is no more
	// "running" than a watch.
	const wakeAt = $derived($streamingSessions?.has($activeSession.sessionId ?? '')
		? null
		: scheduledWake($activeSession, openChatRow($activeSession.sessionId, $sessions, $apiUserSessions)));
	const preferenceOnly = $derived(!runningCount && !accountWatchRows.length && !!$watches.preferredWorkerId);
	const runSummary = $derived(
		runningCount
			? [taskSummary(runningTasks), runningChats ? plural(runningChats, 'chat') : '', liveWatches ? watchCount(liveWatches) : ''].filter(Boolean).join(' · ')
			: wakeAt
				? [wakeWord(wakeAt, Date.now()), liveWatches ? watchCount(liveWatches) : ''].filter(Boolean).join(' · ')
			: preferenceOnly
				? 'Where new watches run'
				: pausedWatches
				? `${pausedWatches} paused`
				: 'Watching for changes'
	);
	const runHead = $derived(
		runningCount ? `${runningCount} running` : wakeAt ? 'Scheduled wake-up' : preferenceOnly ? 'Watches' : watchCount(liveWatches)
	);
	const runChipLabel = $derived(
		runningCount ? `${runningCount} ${runningCount === 1 ? 'task' : 'tasks'} running` : runHead
	);
	const showRunChip = $derived(runningCount > 0 || !!wakeAt || liveWatches > 0 || preferenceOnly);
	/**
	 * A saved chat's "Runs on" opens the shared Move menu (#645): its sheet says
	 * so. A new chat's picks where the chat will run.
	 */
	const TITLE = $derived<Record<ComposerSheetKind, string>>({
		model: 'Model',
		permissions: 'Permission',
		usage: 'Usage',
		tasks: runningCount || wakeAt ? 'Running tasks' : 'Watches',
		agent: 'Agent',
		runner: $activeSession.sessionId ? 'Move to another worker' : 'Runs on',
		project: 'Project'
	});	/** Measured by the sheet's own copy of the usage bar, whatever the composer shows. */
	let contextFull = $state(0);
	let contextOver = $state(false);
	let contextUsed = $state<string | null>(null);
	let contextRead = $state(false);
	let planLow = $state<ComposerPlanLow | null>(null);
	let planLeftText = $state<string | null>(null);
	/** The composer's status line shows the reading taken here. */
	$effect(() => {
		onUsageChange?.({ read: contextRead, percent: contextFull, over: contextOver, used: contextUsed, severity: usageSeverity(contextFull), plan: planLow, left: planLeftText });
	});
	/** Tell the composer whether Tasks is among its tools, and what it says. */
	$effect(() => {
		onTasksChange?.({ shown: showRunChip, running: runningCount, label: `${runChipLabel}: ${runSummary}` });
	});

	// ── Open state and Android Back ───────────────────────────────────────
	let panelRef = $state<HTMLElement | null>(null);
	let modelBody = $state<HTMLElement | null>(null);
	const layers = provideSheetLayers();
	/** Stays true through the closing slide so content does not vanish mid-move. */
	let rendered = $state(false);
	let renderTimer: ReturnType<typeof setTimeout> | undefined;
	/** The usage sheet has panes of its own: this header names the one that is open and goes back from it. */
	let openPane = $state<UsagePane | null>(null);
	/** Counts the openings: each starts on the usage sheet's main screen. */
	let opening = $state(0);
	const usagePane = $derived(kind === 'usage' ? openPane : null);
	const title = $derived(usagePane?.title ?? TITLE[kind]);
	/** The model list is full height so it does not resize while searching; the others fit their content. */
	const tall = $derived(kind === 'model');
	const mounted = (which: ComposerSheetKind) => kind === which && (rendered || open);

	function startOn(next: ComposerSheetKind) {
		kind = next;
		opening++;
		bypassAsked = false;
	}

	/** The dock polls provider limits while the usage details are on screen. */
	let usageShown = false;
	$effect(() => {
		const next = open && kind === 'usage';
		if (next === usageShown) return;
		usageShown = next;
		onUsageOpenChange?.(next);
	});

	/** Set from a close request until the panel opens again: the close pops every history entry itself. */
	let closingPanel = false;

	function closePanel() {
		if (open && !floating) shieldTaps();
		closingPanel = true;
		if (floating && isHosted(kind) && pickerHoldsFocus(panelRef)) lostFocus = true;
		dismissHostedMenus();
		onClose();
	}

	async function focusPanel() {
		await tick();
		if (floating) {
			if (!open || !panelRef) return;
			placeFloat();
			panelOut(panelRef, opener());
			// The model list has put the focus in its search already.
			if (!panelRef.contains(document.activeElement)) {
				(panelRef.querySelector<HTMLElement>('.mcp-page.active :is([aria-checked="true"], [aria-selected="true"])') ?? panelRef).focus({ preventScroll: true });
			}
			return;
		}
		// The sheet itself, not its Close: the keyboard may just have been in the
		// message, and the browser would ring Close under a finger.
		panelRef?.focus({ preventScroll: true });
	}

	// ── A desktop: next to what opened it ─────────────────────────────────
	/** Its edge nearest the opener stays put while the list grows or shrinks. */
	let spot = $state<{ left: number; room: number; top?: number; bottom?: number } | null>(null);
	let side: 'top' | 'bottom' | undefined;
	function placeFloat() {
		const anchor = opener()?.getBoundingClientRect();
		if (!panelRef || !anchor?.width) return;
		const view = { width: document.documentElement.clientWidth, height: window.innerHeight };
		// The natural height: what the list would take with the room to itself.
		const pages = panelRef.querySelector<HTMLElement>('.mcp-page.active > *');
		const natural = kind === 'model' ? 560 : panelRef.offsetHeight + Math.max(0, (pages?.scrollHeight ?? 0) - (pages?.clientHeight ?? 0));
		const at = computeFloatingPosition(anchor, { width: panelRef.offsetWidth, height: natural }, view, { align: kind === 'usage' ? 'end' : 'start', gap: 8, margin: 12, placement: side });
		side = at.placement;
		spot = { left: Math.round(at.left), room: Math.floor(at.maxHeight), ...(side === 'top' ? { bottom: Math.round(view.height - anchor.top + 8) } : { top: Math.round(anchor.bottom + 8) }) };
	}
	$effect(() => {
		if (!floating || !open || !panelRef) return;
		void kind;
		side = undefined;
		untrack(placeFloat);
		const place = () => placeFloat();
		window.addEventListener('resize', place);
		const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(place);
		observer?.observe(panelRef);
		return () => { window.removeEventListener('resize', place); observer?.disconnect(); };
	});
	function pressElsewhere(event: PointerEvent) {
		if (!floating || !open || !(event.target instanceof Element)) return;
		// Its opener closes it by itself, and a dialog it opened is not elsewhere.
		if (panelRef?.contains(event.target) || opener()?.contains(event.target) || event.target.closest('[aria-modal="true"]')) return;
		closePanel();
	}

	/** What is open in place (the Bypass question) closes before the sheet. */
	const closesInPlace = () => layers.closeTop();

	/** Escape. */
	function back() {
		if (!closesInPlace()) closePanel();
	}

	/**
	 * Close the selector menus hosted here. Each one's open state is a shared
	 * dropdown id: the agent menu, the saved chat's Move menu and the new chat's
	 * runner and project pickers.
	 */
	function dismissHostedMenus() {
		closeDropdown('sheet-profile');
		closeDropdown('runner');
		closeDropdown('sheet-mode-runner');
		closeDropdown('sheet-new-runner');
		closeDropdown('sheet-new-project');
	}

	/** The hosted menu, not a copy kept on screen while its page slides out. */
	function hostedMenuCount(host: HTMLElement | null): number {
		if (!host) return 0;
		let n = 0;
		for (const child of host.children) if (!(child as HTMLElement).dataset.mcpGhost) n++;
		return n;
	}

	/**
	 * A hosted menu leaves the DOM as soon as it closes (a pick, Back), while the
	 * sheet still has its slide to run. Put the removed node back as an inert
	 * copy until the sheet is off screen, so it does not go blank mid-move. The
	 * shared selector has already let go of it.
	 */
	function keepGhost(host: HTMLElement, removed: Node) {
		if (!(removed instanceof HTMLElement) || removed.dataset.mcpGhost) return;
		if ((!closingPanel && open) || !isHosted(kind) || host !== pickerHosts[kind]) return;
		removed.dataset.mcpGhost = 'true';
		removed.inert = true;
		removed.setAttribute('aria-hidden', 'true');
		host.appendChild(removed);
	}

	const HOSTED = ['agent', 'runner', 'project'] as const;
	type Hosted = (typeof HOSTED)[number];
	const isHosted = (which: ComposerSheetKind): which is Hosted => (HOSTED as readonly string[]).includes(which);

	function clearGhosts() {
		for (const which of HOSTED) pickerHosts[which]?.querySelectorAll(':scope > [data-mcp-ghost]').forEach((n) => n.remove());
	}

	/** A hosted menu opened (its setting was tapped) or closed (a pick, Escape). */
	function syncHosted() {
		const hosted = HOSTED.find((which) => hostedMenuCount(pickerHosts[which]));
		if (hosted) {
			if (!open || kind !== hosted) onOpenSheet?.(hosted);
		} else if (open && !closingPanel && isHosted(kind)) closePanel();
	}

	$effect(() => {
		const hosts = HOSTED.map((which) => pickerHosts[which]).filter((h): h is HTMLElement => !!h);
		if (!hosts.length || typeof MutationObserver === 'undefined') return;
		const observer = new MutationObserver((records) => {
			// Sync first: a menu that closed on a pick starts the sheet's slide here.
			syncHosted();
			for (const record of records) {
				for (const node of record.removedNodes) keepGhost(record.target as HTMLElement, node);
			}
		});
		for (const host of hosts) observer.observe(host, { childList: true });
		return () => observer.disconnect();
	});

	/** Set as the sheet closes with the focus in it or on the page, not on another control: a menu hosted here takes the focus with it. */
	let lostFocus = false;
	/** Set by an Android Back that closes the sheet: a finger's step, so the opener gets no ring. */
	let closedByBack = false;

	let historyEntry = false;
	// The sheet's entry is its own: a chat entry never copies it.
	registerOverlayKeys('mobileControls');

	/** Releases the panel's hold on its entry (`holdEntry`), while it has one. */
	let releaseHold: (() => void) | null = null;

	function popEntry() {
		void appHistory.back(1, (current) => !!current.mobileControls);
	}

	/**
	 * A navigation from inside the panel (the Runs on menu's "Start your agent"
	 * opens the agent's chat): the panel's entries are popped first, queued
	 * ahead of the chat's own, then it closes.
	 */
	function leaveForNavigation() {
		releaseHold = null;
		if (historyEntry) {
			historyEntry = false;
			popEntry();
		}
		closePanel();
	}

	function pushPanelEntry() {
		historyEntry = true;
		void appHistory.push((current) => ({ ...current, mobileControls: true }), undefined, { cover: true }).then((ok) => {
			// Router not ready (tests): Back just won't close the panel.
			if (!ok) historyEntry = false;
		});
	}

	$effect(() => {
		const isOpen = open;
		untrack(() => {
			clearTimeout(renderTimer);
			if (isOpen) {
				closingPanel = false;
				lostFocus = false;
				if (sheet) startOn(sheet);
				clearGhosts();
				rendered = true;
				void focusPanel();
				if (!historyEntry && !floating) {
					releaseHold?.();
					releaseHold = holdEntry(leaveForNavigation);
					pushPanelEntry();
				}
			} else {
				releaseHold?.();
				releaseHold = null;
				dismissHostedMenus();
				renderTimer = setTimeout(() => {
					rendered = false;
					clearGhosts();
					bypassAsked = false;
				}, 400);
				// Focus on another control is never taken back.
				const holds = lostFocus ? pickerHoldsFocus(panelRef) : panelRef?.contains(document.activeElement);
				lostFocus = false;
				if (holds) {
					// Focus goes back to the control that opened this sheet, or to the
					// tool button once that one is gone (the panel was put away).
					opener()?.focus({ preventScroll: true, ...(closedByBack ? { focusVisible: false } : {}) });
				}
				closedByBack = false;
				if (historyEntry) {
					historyEntry = false;
					popEntry();
				}
			}
		});
	});

	// Another one is asked for while this one is up (a setting's menu opened).
	$effect(() => {
		const next = sheet;
		untrack(() => { if (open && next && next !== kind) startOn(next); });
	});

	$effect(() => () => {
		clearTimeout(renderTimer);
		releaseHold?.();
	});

	// Android Back pops the entry the panel pushed: close without popping again.
	$effect(() => {
		const inHistory = !!page.state?.mobileControls;
		untrack(() => {
			if (appHistory.busy) return;
			if (!inHistory && historyEntry && open) {
				historyEntry = false;
				// Back closed something inside: the sheet stands on a new entry.
				if (closesInPlace()) pushPanelEntry();
				else {
					closedByBack = true;
					closePanel();
				}
			}
		});
	});

	function handleKeydown(event: KeyboardEvent) {
		if (event.key !== 'Escape' || event.defaultPrevented) return;
		if (!open) return;
		event.preventDefault();
		event.stopPropagation();
		// A touch tap on plain panel text drops focus to the page; Escape from
		// a keyboard still hands it back to the opener when this closes the panel.
		lostFocus = pickerHoldsFocus(panelRef);
		back();
	}

	// ── Drag: the grip or header down to close ──
	interface Drag {
		id: number;
		x: number;
		y: number;
		kind: 'pending' | 'close';
		height: number;
		offset: number;
		tracker: VelocityTracker;
		/** The element that started the drag; it captures the pointer once the drag is real. */
		el: Element | null;
	}
	let drag: Drag | null = null;
	/** Panel offset (px from fully open) while a finger holds it; null otherwise. */
	let dragOffset = $state<number | null>(null);
	let dragHeight = $state(0);

	function panelHeight(): number {
		return panelRef?.offsetHeight || Math.round(window.innerHeight * 0.86);
	}

	function startHeadDrag(event: PointerEvent) {
		if (event.button !== 0 || !open || drag) return;
		if ((event.target as Element | null)?.closest('button')) return;
		drag = { id: event.pointerId, x: event.clientX, y: event.clientY, kind: 'pending', height: panelHeight(), offset: 0, tracker: new VelocityTracker(), el: event.currentTarget as Element };
	}

	function handlePointerMove(event: PointerEvent) {
		const d = drag;
		if (!d || event.pointerId !== d.id) return;
		const dx = event.clientX - d.x;
		const dy = event.clientY - d.y;
		if (d.kind === 'pending') {
			const axis = dragAxis(dx, dy);
			if (!axis) return;
			if (axis !== 'vertical') { drag = null; return; }
			d.kind = 'close';
			try { d.el?.setPointerCapture?.(event.pointerId); } catch { /* synthetic pointer */ }
		}
		if (event.cancelable) event.preventDefault();
		if (d.kind === 'close') {
			d.offset = dy < 0 ? dy * 0.15 : dy;
			dragOffset = d.offset;
			dragHeight = d.height;
			d.tracker.add(event.clientY, event.timeStamp || performance.now());
		}
	}

	function handlePointerEnd(event: PointerEvent) {
		const d = drag;
		if (!d || event.pointerId !== d.id) return;
		drag = null;
		const cancelled = event.type === 'pointercancel';
		if (d.kind === 'close') {
			const shut = !cancelled && settlesClosed(d.offset, d.height, d.tracker.velocity());
			dragOffset = null;
			if (shut) closePanel();
		}
	}

	$effect(() => {
		window.addEventListener('pointermove', handlePointerMove, { passive: false });
		window.addEventListener('pointerup', handlePointerEnd);
		window.addEventListener('pointercancel', handlePointerEnd);
		return () => {
			window.removeEventListener('pointermove', handlePointerMove);
			window.removeEventListener('pointerup', handlePointerEnd);
			window.removeEventListener('pointercancel', handlePointerEnd);
		};
	});

	/** translateY for the panel: the finger while dragging, else open or closed. */
	const panelShift = $derived(dragOffset !== null ? `${dragOffset}px` : open ? '0px' : 'calc(100% + 40px)');
	const scrimOpacity = $derived(dragOffset !== null && dragHeight > 0 ? Math.max(0, Math.min(1, 1 - dragOffset / dragHeight)) : open ? 1 : 0);
	const panelVisible = $derived(open || dragOffset !== null);

	// ── Panel actions ─────────────────────────────────────────────────────
	// Watch counts for as long as the composer is up: the Tasks button on the
	// tool row reads them with every sheet closed, and a new chat has no
	// transcript list to load them (the store counts its users).
	$effect(() => watches.track());

	/** Bypass runs everything unasked, so its row only asks a finger: the button under it turns it on. A double tap on the row must not. */
	let bypassAsked = $state(false);
	$effect(() => {
		if (!bypassAsked) return;
		return untrack(() => layers.add(() => (bypassAsked = false)));
	});
	function pickAccess(value: string, confirmed = false) {
		if (permissionUpdating) return;
		if (!floating && value === BYPASS && accessValue !== BYPASS && !confirmed) {
			bypassAsked = true;
			// The button grows in under the finger: a double tap must not press it.
			shieldTaps();
			return;
		}
		bypassAsked = false;
		if (value !== accessValue) onPermissionSelect(value);
		closePanel();
	}

	/** Arrow keys move focus between a list's options without choosing one. */
	function roveFocus(event: KeyboardEvent) {
		const step = event.key === 'ArrowDown' || event.key === 'ArrowRight' ? 1 : event.key === 'ArrowUp' || event.key === 'ArrowLeft' ? -1 : 0;
		if (!step) return;
		const items = [...(event.currentTarget as HTMLElement).querySelectorAll<HTMLElement>('[role="radio"]:not(:disabled)')];
		const at = items.indexOf(document.activeElement as HTMLElement);
		if (at < 0 || !items.length) return;
		event.preventDefault();
		items[(at + step + items.length) % items.length]?.focus({ preventScroll: true });
	}

	function pickModel(value: string) {
		onModelSelect(value);
		closePanel();
	}
</script>

<svelte:window onkeydown={handleKeydown} onpointerdowncapture={pressElsewhere} />

<!-- The sheet, portaled to <body>. -->
<div class="mcp-portal" use:portal data-composer-owned-overlay="true" data-no-drawer-swipe>
	<!-- Measures this chat's context in every chat, sheet open or not. -->
	<div hidden><ContextUsageBar bind:percent={contextFull} bind:overLimit={contextOver} bind:unknownWindowUsed={contextUsed} bind:hasReading={contextRead} bind:planLow bind:planLeftText /></div>
	{#if !floating && (panelVisible || rendered)}
		<!-- svelte-ignore a11y_click_events_have_key_events -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<div class="mcp-scrim" class:live={panelVisible} class:dragging={dragOffset !== null} style:opacity={scrimOpacity} onclick={closePanel}></div>
	{/if}
	<div
		id={panelId}
		bind:this={panelRef}
		use:obscuresTranscript={!floating && (panelVisible || rendered)}
		use:growsWithContent
		class="mcp"
		class:floating
		class:dragging={dragOffset !== null}
		class:shown={panelVisible}
		class:tall
		data-sheet={kind}
		role="dialog"
		aria-modal={floating ? undefined : 'true'}
		aria-label={title}
		aria-hidden={!panelVisible}
		inert={!open}
		tabindex="-1"
		onkeydown={(e) => { if (open && panelRef) wrapTabWithin(panelRef, e); }}
		style:transform={floating ? undefined : `translateY(${panelShift})`}
		style:left={floating && spot ? `${spot.left}px` : undefined}
		style:top={floating && spot?.top !== undefined ? `${spot.top}px` : undefined}
		style:bottom={floating && spot?.bottom !== undefined ? `${spot.bottom}px` : undefined}
		style:--float-room={floating && spot ? `${spot.room}px` : undefined}
	>
		{#if floating}
			<!-- The model list and the usage name themselves. -->
			{#if kind !== 'model' && kind !== 'usage'}<h2 class="float-title">{title}</h2>{/if}
		{:else}
		<!-- Grip and title: dragging either down closes the sheet from any page. -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<header class="phone-sheet-head mcp-head" onpointerdown={startHeadDrag}>
			<span class="phone-sheet-grab" aria-hidden="true"></span>
			<div class="phone-sheet-bar">
				{#if usagePane}
					<button type="button" class="phone-sheet-btn back" aria-label="Back" onclick={() => usagePane?.back()}><ChevronLeft size={20} strokeWidth={1.8} aria-hidden="true" /></button>
				{/if}
				<div class="phone-sheet-titles"><h2 class="phone-sheet-title" aria-live="polite">{title}{#if usagePane?.subtitle}{' '}<span class="phone-sheet-subtitle">{usagePane.subtitle}</span>{/if}</h2></div>
				<button type="button" class="phone-sheet-btn close" aria-label="Close" onclick={closePanel}><X size={20} strokeWidth={1.8} aria-hidden="true" /></button>
			</div>
		</header>
		{/if}

		<div class="mcp-pages">
			<section class="mcp-page" data-page="model" class:active={kind === 'model'} inert={kind !== 'model'} aria-label="Model">
				<div class="mcp-scroll phone-sheet-body" bind:this={modelBody}>
					{#if mounted('model') && modelLocked}
						<p class="phone-menu-lead" data-row="model-locked">{modelLabel}</p>
						<p class="phone-menu-note" data-testid="model-locked-note">{modelLockedNote}</p>
					{:else if mounted('model')}
						<div class="mcp-model">
							<ModelPickerPanel
								sheet={!floating}
								focusSearchOnOpen={floating}
								scrollRoot={floating ? undefined : modelBody}
								groups={railGroups}
								options={modelOptions}
								value={modelValue}
								notice={modelNotice}
								{contextChoice}
								{onContextChoiceSelect}
								{contextStandardTokens}
								{onContextStandardChange}
								onSelect={pickModel}
								onRequestClose={back}
							/>
						</div>
					{/if}
				</div>
			</section>

			<section class="mcp-page" data-page="permissions" class:active={kind === 'permissions'} inert={kind !== 'permissions'} aria-label="Permission">
				<div class="mcp-scroll phone-sheet-body">
					{#if mounted('permissions') && accessShown}
						<!-- What each mode does is read before the tap, not after it. -->
						<!-- svelte-ignore a11y_no_static_element_interactions, a11y_interactive_supports_focus -->
						<div role="radiogroup" aria-label="Permission" aria-busy={permissionUpdating || permissionPending || undefined} onkeydown={roveFocus}>
							{#each permissionOptions as option (option.value)}
								{@const on = option.value === accessValue}
								<button type="button" role="radio" class="phone-sheet-row mcp-mode" class:danger={option.value === BYPASS && (on || bypassAsked)} aria-checked={on}
									aria-label={ACCESS_LABEL[option.value] ?? option.label} aria-describedby={`${uid}-access-${option.value}`}
									disabled={permissionUpdating || permissionPending} onclick={() => pickAccess(option.value)}>
									<span class="grow">{ACCESS_LABEL[option.value] ?? option.label}<small id={`${uid}-access-${option.value}`}>{ACCESS_LINE[option.value] ?? option.description ?? ''}</small></span>
									{#if on}<Check size={20} strokeWidth={1.8} aria-hidden="true" />{/if}
								</button>
							{/each}
						</div>
						{#if bypassAsked}<button type="button" class="phone-sheet-action danger mcp-bypass" onclick={(e) => { if (e.detail < 2) pickAccess(BYPASS, true); }}>Turn on Bypass</button>{/if}
					{/if}
				</div>
			</section>

			<section class="mcp-page" data-page="usage" class:active={kind === 'usage'} inert={kind !== 'usage'} aria-label="Usage">
				<div class="mcp-scroll phone-sheet-body">
					{#if mounted('usage')}{#key opening}<ContextUsageBar inline {floating} bind:pane={openPane} />{/key}{/if}
				</div>
			</section>

			<section class="mcp-page" data-page="agent" class:active={kind === 'agent'} inert={kind !== 'agent'} aria-label="Agent">
				<div class="mcp-scroll phone-sheet-body">
					<div class="mcp-host agent-host" bind:this={pickerHosts.agent}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="runner" class:active={kind === 'runner'} inert={kind !== 'runner'} aria-label={TITLE.runner}>
				<div class="mcp-scroll phone-sheet-body">
					<div class="mcp-host runner-host" bind:this={pickerHosts.runner}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="project" class:active={kind === 'project'} inert={kind !== 'project'} aria-label="Project">
				<div class="mcp-scroll phone-sheet-body">
					<div class="mcp-host project-host" bind:this={pickerHosts.project}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="tasks" class:active={kind === 'tasks'} inert={kind !== 'tasks'} aria-label={TITLE.tasks}>
				{#if mounted('tasks')}
					<RunningTasksList sessionId={$activeSession.sessionId} variant="page" onClose={closePanel} />
				{/if}
			</section>
		</div>
	</div>
</div>

<style>
	/* ── Sheet: PhoneSheet's look (phone-sheet.css) on an element that stays ── */
	.mcp-scrim {
		position: fixed;
		inset: 0;
		z-index: 120;
		background: var(--modal-overlay);
		opacity: 0;
		pointer-events: none;
		transition: opacity var(--dur-move) ease;
	}
	.mcp-scrim.live { pointer-events: auto; }
	.mcp-scrim.dragging { transition: none; }
	.mcp {
		/* Ends at the keyboard's top edge, and never covers the 56px chat header. */
		--mcp-bottom: calc(max(env(safe-area-inset-bottom, 0px), 100dvh - var(--app-viewport-height, 100dvh)) + 8px);
		--mcp-room: calc(100dvh - var(--mcp-bottom) - env(safe-area-inset-top, 0px) - 60px);
		position: fixed;
		inset-inline: 8px;
		bottom: var(--mcp-bottom);
		z-index: 121;
		display: flex;
		flex-direction: column;
		max-width: 560px;
		max-height: var(--mcp-room);
		margin-inline: auto;
		overflow: hidden;
		border-radius: 28px;
		background: var(--popover);
		color: var(--foreground);
		box-shadow: 0 0 0 1px var(--border), var(--shadow-l);
		outline: none;
		visibility: hidden;
		transition: transform 0.24s cubic-bezier(0.4, 0, 1, 1), visibility 0s linear 0.24s;
	}
	/* The model list keeps one height while a search shortens it. */
	.mcp.tall { height: var(--mcp-room); max-height: none; }
	.mcp.shown { visibility: visible; transition: transform var(--dur-move) var(--spring-move), visibility 0s; }
	/* Only a dragged sheet keeps its own layer: a settled one's text stays crisp. */
	.mcp.dragging { transition: none; will-change: transform; }
	.mcp-head { touch-action: none; user-select: none; -webkit-user-select: none; }
	/* An account's name is read here in full. */
	.mcp[data-sheet='usage'] .phone-sheet-title { padding: 6px 0; white-space: normal; overflow-wrap: anywhere; }
	.mcp[data-sheet='usage'] .phone-sheet-subtitle { margin-left: 2px; }

	/* The menus' pages stay in the document: a selector's menu mounts in one before the sheet opens. */
	.mcp-pages { display: flex; flex: 1 1 auto; min-height: 0; overflow: hidden; overflow: clip; }
	.mcp-page { display: none; }
	.mcp-page.active { display: flex; flex: 1 1 auto; flex-direction: column; min-width: 0; min-height: 0; }

	.mcp-mode { min-height: 64px; }
	.mcp-mode > :global(svg) { color: currentColor; }
	.mcp-bypass { margin: 10px 0 6px; }

	/* ── Pages hosting a selector's own menu, as a plain list ──────────── */
	.mcp-page .mcp-host:empty { display: none; }
	.mcp-page .mcp-host :global(:is(.selector-dropdown, .runner-dropdown, .mode-dropdown, .runs-on-menu)) {
		position: static;
		inset: auto;
		translate: none;
		width: 100%;
		min-width: 0;
		max-width: none;
		max-height: none;
		margin: 0;
		padding: 0;
		border: 0;
		border-radius: 0;
		background: transparent;
		box-shadow: none;
		animation: none;
		--selector-scroll-height: none;
	}
	.mcp-page .mcp-host :global(:is(.menu-item, .runner-item)) {
		display: flex;
		align-items: center;
		gap: 16px;
		width: 100%;
		min-height: 52px;
		margin: 0;
		padding: 8px 0;
		border-radius: 0;
		background: transparent;
		font-size: 17px;
	}
	.mcp-page .mcp-host :global(:is(.menu-item, .runner-item):active:not(:disabled)) { opacity: 0.45; }
	.mcp-page .mcp-host :global(.menu-item.selected), .mcp-page .mcp-host :global(.runner-item.checked) { color: var(--foreground); font-weight: 600; }
	.mcp-page .mcp-host :global(.menu-item .check-icon), .mcp-page .mcp-host :global(.worker-row-check) { width: 18px; height: 18px; color: var(--foreground); }
	/* Names only: the page's title already says what they are. */
	.mcp-page .mcp-host :global(:is(.menu-item, .runner-item) > svg:not(.check-icon, .worker-row-check, .spin, .conn-spin)) { display: none; }
	.mcp-page .mcp-host :global(.sentence-hint) { display: none; }
	.mcp-page .mcp-host :global(.menu-divider) { height: 8px; margin: 0; border: 0; background: transparent; }
	.mcp-page .mcp-host :global(.menu-item .item-desc) { overflow: hidden; font-size: 15px; font-weight: 400; margin-top: 1px; text-overflow: ellipsis; white-space: nowrap; }
	.mcp-page .mcp-host :global(.panel-label) { padding: 10px 0 2px; font-size: 15px; font-weight: 400; }
	/* A worker that cannot take the chat keeps its greyed name and says why. */
	.mcp-page .mcp-host :global(.worker-row-note) { padding: 0; border: 0; background: transparent; font-size: 15px; }
	.mcp-page .mcp-host :global(:is(.runner-busy, .runner-error, .runner-loading)) { padding: 12px 0; font-size: 15px; }
	.mcp-page .mcp-host :global(.runner-item.primary) { color: var(--primary); }
	.mcp-page .mcp-host :global(.runner-item.danger) { color: var(--destructive); }

	/* ── Model ─────────────────────────────────────────────────────────── */
	/* Never shorter than the sheet's body: a tap on the search box can always
	   bring it to the top, with one result as with thirty. */
	.mcp-model { display: flex; align-items: flex-start; min-height: 100%; --mpp-width: 100%; --mpp-height: none; }
	.mcp-model :global(.mpp) { flex: 1; min-width: 0; }

	/* ── A desktop: a floating panel, sized for a mouse ────────────────── */
	.mcp.floating {
		inset: auto;
		width: 300px;
		max-width: calc(100vw - 24px);
		height: auto;
		max-height: var(--float-room, 60dvh);
		margin: 0;
		border-radius: var(--float-radius, 20px);
		box-shadow: var(--float-edge, 0 0 0 1px var(--border)), var(--float-shadow, var(--shadow-l));
		opacity: 0;
		transition: opacity var(--dur-quick) ease, visibility 0s linear var(--dur-quick);
	}
	.mcp.floating.shown { opacity: 1; transition: none; }
	.mcp.floating.tall { width: 380px; height: min(560px, var(--float-room, 60dvh)); }
	.mcp.floating[data-sheet='usage'] { width: 340px; }
	.mcp.floating[data-sheet='tasks'] { width: 380px; }
	.float-title { flex: none; margin: 0; padding: 14px 16px 6px; font-size: 13px; font-weight: 400; line-height: 18px; color: var(--muted-foreground); }
	/* The first row starts 4px down, below the edge that would cut it. */
	.mcp.floating .mcp-scroll { padding: 4px 8px 8px; }
	.mcp.floating:is(.tall, [data-sheet='usage']) .mcp-scroll { display: flex; flex-direction: column; padding: 0; }
	.mcp.floating .mcp-model { flex: 1; align-items: stretch; min-height: 0; --mpp-height: 100%; }
	.mcp.floating .mcp-model :global(.mpp) { border-radius: inherit; }
	.mcp.floating .phone-menu-lead, .mcp.floating .phone-menu-note { padding: 14px 16px 0; font-size: 14px; }
	.mcp.floating .phone-menu-note { padding: 4px 16px 14px; color: var(--muted-foreground); }
	.mcp.floating .mcp-mode { min-height: 48px; padding: 6px 10px; border-radius: 12px; font-size: 14px; line-height: 1.35; }
	.mcp.floating :is(.mcp-mode, .mcp-host :global(.menu-item)):focus-visible { outline-offset: -2px; }
	.mcp.floating .mcp-mode small { font-size: 12.5px; }
	.mcp.floating .mcp-mode > :global(svg) { width: 16px; height: 16px; }
	.mcp.floating .mcp-host :global(:is(.menu-item, .runner-item)) { gap: 10px; min-height: 36px; padding: 6px 10px; border-radius: 12px; font-size: 14px; }
	.mcp.floating :is(.mcp-mode, .mcp-host :global(:is(.menu-item, .runner-item))):active:not(:disabled) { opacity: 1; }
	.mcp.floating .mcp-host :global(.menu-item .item-desc), .mcp.floating .mcp-host :global(.worker-row-note), .mcp.floating .mcp-host :global(:is(.runner-busy, .runner-error, .runner-loading)) { font-size: 12.5px; }
	.mcp.floating .mcp-host :global(:is(.runner-busy, .runner-error, .runner-loading)) { padding: 6px 10px; }
	.mcp.floating .mcp-host :global(.panel-label) { padding: 8px 10px 2px; font-size: 12.5px; }
	.mcp.floating .mcp-host :global(.menu-item .check-icon), .mcp.floating .mcp-host :global(.worker-row-check) { width: 16px; height: 16px; }
	@media (hover: hover) {
		.mcp.floating .mcp-mode:hover:not(:disabled), .mcp.floating .mcp-host :global(:is(.menu-item, .runner-item):hover:not(:disabled)) { background: var(--hover-overlay); }
	}

	:global(.mcc-spin) { animation: mcc-spin 0.9s linear infinite; }
	@keyframes mcc-spin { to { transform: rotate(360deg); } }

	@media (prefers-reduced-motion: reduce) {
		.mcp, .mcp.shown, .mcp.floating, .mcp-scrim { transition: none; }
		:global(.mcc-spin) { animation-duration: 2.4s; }
	}
</style>
