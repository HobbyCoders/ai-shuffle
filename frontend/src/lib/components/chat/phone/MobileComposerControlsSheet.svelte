<script lang="ts">
	/**
	 * The phone's chat controls, split by question (docs/specs/phone-chat-controls.md):
	 * a quick bar under the composer's text field and one bottom sheet per question.
	 *
	 * Quick bar: three cells, the same three in every chat. The model chip (model,
	 * the effort level that runs, a bolt for Fast) opens Model; the permission
	 * chip opens Permissions; the usage ring opens Context and usage. A sideways
	 * swipe on the permission chip steps one mode in a new chat, never onto Bypass.
	 * "Setup" sits on the context line under the bar (ComposerContextLine),
	 * beside the Browser, Terminal and Vault buttons and, while tasks or watches
	 * exist, a Tasks button that opens their list.
	 *
	 * One sheet shell (scrim, grab handle, title, Close, drag to close, focus
	 * trap, Android Back) is portaled to <body>; `kind` says which body it shows:
	 *   Model            speed or Fast mode, reasoning effort, then the app's
	 *                    ModelPickerPanel in one scroll;
	 *   Permissions      tool access as a radio list, then Away mode;
	 *   Context/usage    the shared ContextUsageBar details, inline;
	 *   Setup            the shared ContextPillBar selectors drawn as rows; Agent,
	 *                    Runs on and Project open a page hosting the selector's
	 *                    own menu (menuHost);
	 *   Tasks            running tasks and watches (RunningTasksList).
	 * A pick goes back one step; a switch stays. Prompts never render here: they
	 * dock above the composer (MobilePromptDock).
	 *
	 * ControlsDock (shared $lib) computes every value and owns the open state;
	 * this component only renders and reports intent.
	 */
	import { tick, untrack } from 'svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { appHistory, holdEntry, registerOverlayKeys } from '$lib/navigation/app-history.svelte';
	import { page } from '$app/state';
	import {
		Check, ChevronDown, ChevronLeft, FilePen, Gauge, Hand, LoaderCircle, Lock,
		Moon, ShieldOff, Sparkles, X, Zap
	} from 'lucide-svelte';
	import { activeSession, streamingSessions } from '$lib/stores/active-session';
	import { sessions } from '$lib/stores/app-data.svelte';
	import { launchRows, startedChats } from '$lib/utils/background-work';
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
	import ContextPillBar from '$lib/components/chat/ContextPillBar.svelte';
	import ContextUsageBar from '$lib/components/chat/ContextUsageBar.svelte';
	import RunningTasksList from '$lib/components/chat/RunningTasksList.svelte';
	import ModelPickerPanel from '$lib/components/settings/ModelPickerPanel.svelte';
	import { pickerHoldsFocus } from '$lib/components/settings/model-picker-focus';
	import { wrapTabWithin } from '$lib/components/ui/focus-trap';
	import { shieldTaps } from '$lib/components/ui/tap-shield';
	import { portal } from '$lib/components/ui/portal';
	import ProviderGlyph from '$lib/components/settings/ProviderGlyph.svelte';
	import type { PickerGroup } from '$lib/constants/model-picker';
	import type { ComposerSetupRow, ComposerSheetProps as Props } from '$lib/components/chat/composer-shell';
	import { fastAppliesNotice, speedAppliesNotice } from '$lib/utils/fast-outcome';
	import SpeedLabel from '$lib/components/chat/SpeedLabel.svelte';
	import { SPEED_NAMES, SPEED_OPTIONS, pickedSpeed, shownSpeed, ultrafastCost } from '$lib/components/chat/speed-tier';
	import { NO_ADJUSTABLE_EFFORT, UNKNOWN_EFFORT, autoEffortLabel } from '$lib/constants/model-effort';
	import {
		ACCESS_LABEL, ACCESS_LINE, ACCESS_SHORT, BYPASS, VelocityTracker, chipEffort, dragAxis, settlesClosed,
		stepValue, taskSummary
	} from './quick-controls';
	import type { ComposerSheetKind } from '$lib/components/chat/composer-shell';

	let {
		open, sheet = null, setupRow = null, onTasksChange, newChat = false, onClose, onOpenChange, panelId = 'mobile-composer-panel', inertToolbar = false,
		modelOptions, modelGroups, modelValue, modelLabel, modelNotice, onModelSelect, modelLocked = false,
		contextChoice, onContextChoiceSelect, contextStandardTokens, onContextStandardChange, effortOptions, effortValue, onEffortSelect,
		effortKnown = true, effortDefaultValue = null,
		fastSupported = false, fastEnabled = false, fastPending = false, fastWaitsForNextMessage = false, onToggleFast, showCodeControls = true,
		ultrafastSupported = false, ultrafastEnabled = false, ultrafastBilling = 'api', onSelectSpeed,
		showSetup = true, permissionOptions, permissionValue, permissionPending = false, permissionUpdating = false, onPermissionSelect,
		awayEnabled = false, awayAvailable = false, awayBusy = false, awayGlobal = false, onToggleAway,
		onUsageOpenChange
	}: Props = $props();
	const uid = $props.id();
	const effortDefaultNoteId = `${uid}-effort-default`;

	type Page = 'main' | 'agent' | 'runner' | 'project' | 'tasks';
	/** Which question the sheet answers: its title and its main body. */
	let kind = $state<ComposerSheetKind>('setup');
	/** The context-line name that opened the sheet, so closing returns focus to it. */
	let openedFromRow: ComposerSetupRow | null = null;
	const KIND_TITLES: Record<ComposerSheetKind, string> = {
		model: 'Model',
		permissions: 'Permissions',
		usage: 'Context and usage',
		setup: 'Setup',
		tasks: 'Tasks'
	};
	/** The control on the composer that opens each sheet: focus returns there. */
	const KIND_OPENER: Record<ComposerSheetKind, string> = {
		model: '.mobile-composer-controls [data-cell="model"]',
		permissions: '.mobile-composer-controls [data-cell="access"]',
		usage: '.mobile-composer-controls [data-cell="usage"] .usage-indicator',
		setup: '.composer-context-line [data-controls-trigger]',
		tasks: '.composer-context-line [data-tasks-trigger]'
	};
	/**
	 * A saved chat's "Runs on" row opens the shared Move menu (#645): its page
	 * says so. A new chat's row picks where the chat will run.
	 */
	const PAGE_TITLE = $derived<Record<Exclude<Page, 'main' | 'tasks'>, string>>({
		agent: 'Agent',
		runner: $activeSession.sessionId ? 'Move to another worker' : 'Runs on',
		project: 'Project'
	});
	/** How long a page takes to slide; content stays mounted until it is off screen. */
	const PAGE_SLIDE_MS = 320;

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
	/** The current model's provider mark; ProviderGlyph draws its own default for anything unknown. */
	const modelGlyph = $derived.by(() => {
		const key = modelOptions.find((o) => o.value === modelValue)?.groupKey;
		return railGroups.find((g) => g.key === key)?.glyph ?? 'custom';
	});

	const effortLocked = $derived(modelLocked || !effortKnown || effortOptions.length === 0);
	/** The level the model chip reads out; only said while there is a level to choose. */
	const effortLabel = $derived(
		(effortValue ? effortOptions.find((o) => o.value === effortValue)?.label : undefined)
			?? autoEffortLabel(effortOptions, effortDefaultValue)
	);
	const effortPinned = $derived(effortOptions.some((o) => o.value === effortValue));
	/** The level that runs: the pinned one, else the model's default (#1526). */
	const effortChecked = $derived(effortPinned ? effortValue : effortDefaultValue);
	/**
	 * Capability refreshes may arrive after the sheet opens. Keep one effort slot
	 * in every state, with the truthful explanation replacing its controls. All
	 * explanations share a grid cell and size it even when invisible: neither a
	 * lost row nor newly wrapped help text can move Permissions/Setup underneath.
	 */
	const effortNotes = $derived([
		{ text: UNKNOWN_EFFORT, current: !effortKnown },
		{ text: NO_ADJUSTABLE_EFFORT, current: effortKnown && !effortOptions.length },
		{ text: 'The model is locked for this chat.', current: effortKnown && !!effortOptions.length && modelLocked }
	]);
	/** The model chip's effort word: the level that runs, muted when Auto picked it. */
	const effortChip = $derived(effortLocked ? null : chipEffort(effortOptions, effortValue, effortDefaultValue));
	// Tool access exists in code chats; chat and voice run a fixed tool surface.
	const accessShown = $derived(showCodeControls);
	/** The permission chip steps sideways only before the first message. */
	const accessSteps = $derived(accessShown && newChat);
	const accessValues = $derived(permissionOptions.map((o) => o.value));
	// While the chat's own access is still loading (#418) no mode is selected:
	// showing Ask would be a guess, and stepping from a guess picks the wrong one.
	const accessValue = $derived(permissionPending ? '' : (permissionValue ?? 'default'));
	const accessIcons: Record<string, typeof Hand> = { default: Hand, auto: Sparkles, acceptEdits: FilePen, bypassPermissions: ShieldOff };
	const awayShown = $derived(accessShown && !!onToggleAway);
	/** Away as the quick bar shows it: the desktop composer's "· Away" badge. */
	const awayChecked = $derived(awayGlobal || (awayEnabled && awayAvailable));
	const awayOn = $derived(awayShown && awayChecked);
	const fastShown = $derived(fastSupported && !modelLocked);
	// Where the route carries Ultrafast, Fast becomes a Standard / Fast /
	// Ultrafast pick; elsewhere the Fast switch stays as it is.
	const speedPickerShown = $derived(fastShown && ultrafastSupported);
	const sheetSpeed = $derived(pickedSpeed({ fastEnabled, ultrafastSupported, ultrafastEnabled }));
	/** The tier the next turn asks for, which the quick bar and effort value show. */
	const labelSpeed = $derived(fastShown ? shownSpeed({ fastSupported, fastEnabled, fastPending, ultrafastSupported, ultrafastEnabled }) : 'standard');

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
	const preferenceOnly = $derived(!runningCount && !accountWatchRows.length && !!$watches.preferredWorkerId);
	const runSummary = $derived(
		runningCount
			? [taskSummary(runningTasks), runningChats ? plural(runningChats, 'chat') : '', liveWatches ? watchCount(liveWatches) : ''].filter(Boolean).join(' · ')
			: preferenceOnly
				? 'Where new watches run'
				: pausedWatches
				? `${pausedWatches} paused`
				: 'Watching for changes'
	);
	const runHead = $derived(
		runningCount ? `${runningCount} running` : preferenceOnly ? 'Watches' : watchCount(liveWatches)
	);
	const runChipLabel = $derived(
		runningCount ? `${runningCount} ${runningCount === 1 ? 'task' : 'tasks'} running` : runHead
	);
	const showRunChip = $derived(runningCount > 0 || liveWatches > 0 || preferenceOnly);
	/** The task list's title says what its button promised: tasks, or watches only. */
	const tasksTitle = $derived(runningCount ? 'Running tasks' : 'Watches');
	/** The chosen model's own name: the label over the Model sheet's first card. */
	const chosenModelLabel = $derived(modelOptions.find((o) => o.value === modelValue)?.label ?? modelLabel);
	/** Rerouted, with effort levels from the model that answered: the row names it. */
	const effortFor = $derived(modelNotice && modelLabel !== chosenModelLabel ? modelLabel : null);

	// ── Quick bar: the permission chip's sideways step ────────────────────
	/** A swipe's preview, shown on the chip until the finger lifts. */
	let preview = $state<string | null>(null);
	let barRef = $state<HTMLElement | null>(null);
	/** Read back from the shared ring: the bar refits when what the ring shows changes. */
	let usagePercent = $state(0);
	let usageOverLimit = $state(false);
	/** Tokens used when the model's context window is unknown (no percentage then). */
	let usageUnknownUsed = $state<string | null>(null);

	const shownAccess = $derived(preview ?? accessValue);

	/**
	 * How far the bar has given way to fit its width (0 = nothing, see the
	 * styles): chevrons, the usage number, the permission icon, the model name
	 * shortening, then the effort level. Measured, never a fixed width.
	 */
	let fit = $state(0);
	const FIT_STEPS = 5;
	let fitRun = 0;
	async function measureFit() {
		const bar = barRef;
		if (!bar) return;
		const run = ++fitRun;
		fit = 0;
		await tick();
		while (run === fitRun && fit < FIT_STEPS && bar.scrollWidth > bar.clientWidth + 0.5) {
			fit += 1;
			await tick();
		}
	}
	$effect(() => {
		void [modelLabel, effortChip?.label, shownAccess, labelSpeed, awayOn, usagePercent, usageOverLimit, usageUnknownUsed, permissionUpdating, permissionPending, modelLocked, accessShown];
		untrack(() => void measureFit());
	});
	$effect(() => {
		const bar = barRef;
		if (!bar || typeof ResizeObserver === 'undefined') return;
		let width = bar.clientWidth;
		const observer = new ResizeObserver(() => {
			if (bar.clientWidth === width) return;
			width = bar.clientWidth;
			void measureFit();
		});
		observer.observe(bar);
		return () => observer.disconnect();
	});

	/** Tell the context line whether its Tasks button shows, and what it says. */
	$effect(() => {
		onTasksChange?.({ shown: showRunChip, running: runningCount, label: `${runChipLabel}: ${runSummary}` });
	});

	// ── Panel open state, pages and Android Back ──────────────────────────
	let pageName = $state<Page>('main');
	/** The page sliding out after Back: kept mounted until it is off screen. */
	let leaving = $state<Page | null>(null);
	let leaveTimer: ReturnType<typeof setTimeout> | undefined;
	/** Opened straight to a page from a name on the context line: Escape and Android Back close the sheet. */
	let direct = $state(false);
	/** The row that opened the current page, focused again on the way back. */
	let opener: HTMLElement | null = null;
	let panelRef = $state<HTMLElement | null>(null);
	let bodyRef = $state<HTMLElement | null>(null);
	let backRef = $state<HTMLButtonElement | null>(null);
	let closeRef = $state<HTMLButtonElement | null>(null);
	/** The Agent and "Runs on" pages host the shared selectors' own menus. */
	let agentHost = $state<HTMLElement | null>(null);
	let runnerHost = $state<HTMLElement | null>(null);
	let projectHost = $state<HTMLElement | null>(null);
	const menuHosts = $derived({ agent: agentHost, runner: runnerHost, project: projectHost });
	/** Stays true through the closing slide so content does not vanish mid-move. */
	let rendered = $state(false);
	let renderTimer: ReturnType<typeof setTimeout> | undefined;
	const onSubPage = $derived(pageName !== 'main');
	const pageTitle = $derived(pageName === 'main' ? KIND_TITLES[kind] : pageName === 'tasks' ? tasksTitle : PAGE_TITLE[pageName]);
	/** The Model sheet is full height so it does not resize while searching; the others fit their content. */
	const tall = $derived(kind === 'model' && !modelLocked);
	const mounted = (p: Page) => pageName === p || leaving === p;

	function requestOpen(next: boolean) {
		if (onOpenChange) onOpenChange(next);
		else if (!next) onClose();
	}

	/** Set from a close until the page state goes back to the list (after the slide, or on reopening). */
	let resetPending = false;
	function resetPages() {
		resetPending = false;
		setPage('main');
		leaving = null;
		direct = false;
		opener = null;
	}

	/** Open one sheet from the quick bar. */
	function openSheet(next: ComposerSheetKind) {
		// The bar picks its own sheet: a pending reset must not undo it.
		resetPending = false;
		kind = next;
		setPage('main');
		direct = false;
		opener = null;
		// Close returns focus to the bar, not to a name that opened an earlier sheet.
		openedFromRow = null;
		// Reported while open too: the composer names the open sheet from this,
		// and a sheet the context line opened is no longer the one showing.
		requestOpen(true);
		if (open) void focusPanel();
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
		if (open) shieldTaps();
		closingPanel = true;
		dismissHostedMenus();
		requestOpen(false);
	}

	async function focusPanel() {
		await tick();
		if (pageName === 'main') panelRef?.focus({ preventScroll: true });
		// A page opened straight from the context line has no way back, only out.
		else (direct ? closeRef : backRef)?.focus({ preventScroll: true });
	}

	function setPage(next: Page) {
		pageName = next;
	}

	function goTo(target: Page, from: HTMLElement | null = null) {
		clearTimeout(leaveTimer);
		leaving = null;
		clearGhosts();
		if (from) opener = from;
		setPage(target);
		direct = false;
		pushPageEntry(target);
		void tick().then(() => {
			panelRef?.querySelector<HTMLElement>(`[data-page="${target}"] .mcp-scroll`)?.scrollTo?.({ top: 0 });
			backRef?.focus({ preventScroll: true });
		});
	}

	/** Back from a page to the main list; `fromHistory` when Android Back already popped its entry. */
	function backToMain(fromHistory = false) {
		if (pageName === 'main') return;
		if (pageEntry && !closingPanel) {
			pageEntry = false;
			if (!fromHistory) void appHistory.back(1, (current) => !!current.mobileControlsPage);
		}
		const from = pageName;
		dismissHostedMenus();
		leaving = from;
		setPage('main');
		direct = false;
		clearTimeout(leaveTimer);
		leaveTimer = setTimeout(() => {
			if (leaving !== from) return;
			leaving = null;
			clearGhosts();
		}, PAGE_SLIDE_MS);
		const row = opener;
		opener = null;
		void tick().then(() => (row?.isConnected ? row : panelRef)?.focus({ preventScroll: true }));
	}

	/** Escape and Android Back: a page opened straight from the context line closes the sheet. */
	function back() {
		if (direct || pageName === 'main') { closePanel(); return; }
		backToMain();
	}

	/**
	 * Close the selector menus hosted on the Agent and "Runs on" pages. Each
	 * one's open state is a shared dropdown id: the agent menu, the saved
	 * chat's Move menu and the new chat's runner picker.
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
	 * A hosted menu leaves the DOM as soon as it closes (a pick, Back, closing
	 * the panel), while its page still has a slide to run. Put the removed node
	 * back as an inert copy until the page is off screen, so the page does not
	 * go blank mid-move. The shared selector has already let go of it.
	 */
	function keepGhost(host: HTMLElement, removed: Node) {
		if (!(removed instanceof HTMLElement) || removed.dataset.mcpGhost) return;
		const hostPage: Page = host === agentHost ? 'agent' : host === projectHost ? 'project' : 'runner';
		const sliding = leaving === hostPage || ((closingPanel || !open) && pageName === hostPage);
		if (!sliding) return;
		removed.dataset.mcpGhost = 'true';
		removed.inert = true;
		removed.setAttribute('aria-hidden', 'true');
		host.appendChild(removed);
	}

	function clearGhosts() {
		for (const host of [agentHost, runnerHost, projectHost]) host?.querySelectorAll(':scope > [data-mcp-ghost]').forEach((n) => n.remove());
	}

	/** A hosted menu opened (its row was tapped) or closed (a pick, Escape). */
	function syncHostedPage() {
		const hosted: Page | null = hostedMenuCount(runnerHost) ? 'runner' : hostedMenuCount(agentHost) ? 'agent' : hostedMenuCount(projectHost) ? 'project' : null;
		if (hosted && pageName !== hosted) {
			if (setupDirect) {
				// Opened from the composer's context line: show the page at once,
				// with no Back to the list (Escape and Android Back close the panel).
				setupDirect = false;
				setPage(hosted);
				direct = true;
				opener = null;
				void focusPanel();
				return;
			}
			const row = panelRef?.querySelector<HTMLElement>(
				hosted === 'agent' ? '.mcp-setup .context-selector-btn'
					: hosted === 'project' ? '.mcp-setup .repo-chip'
					: '.mcp-setup .ctx-chip.runner, .mcp-setup .mode-trigger'
			);
			goTo(hosted, row ?? null);
		} else if (!hosted && (pageName === 'agent' || pageName === 'runner' || pageName === 'project')) {
			// A pick on a page opened from the context line is done: back to the composer.
			if (direct) {
				if (open && !closingPanel) closePanel();
			} else {
				backToMain();
			}
		}
	}

	/** Each context-line name's row in Setup: the shared selectors' triggers. */
	const SETUP_TRIGGERS: Record<ComposerSetupRow, string> = {
		agent: '.context-selector-btn',
		project: '.repo-chip',
		branch: '.branch-btn, .branch-trigger, .ctx-chip.readonly:has(.branch-name)',
		worker: '.ctx-chip.runner, .mode-trigger, .ctx-chip.readonly:has(.lucide-monitor), .ctx-chip.readonly:has(.lucide-monitor-off)'
	};
	/** Set while a context-line tap opens its row: the hosted page it opens shows directly. */
	let setupDirect = false;

	/**
	 * Open the Setup row a context-line name stands for, as a tap on that row
	 * would: a selector whose menu has a page opens it straight away; one whose
	 * menu opens in place (workspace folders, branch) or a fixed row is brought
	 * into view on the list.
	 */
	async function openSetupRow(row: ComposerSetupRow) {
		// After the tap that opened the sheet has finished: it is still bubbling,
		// and the menus close on any document click outside them.
		await new Promise((resolve) => setTimeout(resolve));
		if (!open || closingPanel || pageName !== 'main') return;
		const trigger = panelRef?.querySelector<HTMLElement>(`.mcp-setup :is(${SETUP_TRIGGERS[row]})`);
		if (!trigger) return;
		const actionable = trigger instanceof HTMLButtonElement && !trigger.disabled && trigger.getAttribute('aria-disabled') !== 'true';
		if (actionable) {
			setupDirect = true;
			trigger.click();
			// The hosted page, if any, shows once its menu mounts (syncHostedPage).
			await new Promise((resolve) => setTimeout(resolve));
			if (!setupDirect) return;
			setupDirect = false;
		}
		if (!open || pageName !== 'main') return;
		// Scroll the list only (scrollIntoView would also move the page behind).
		const list = bodyRef?.getBoundingClientRect();
		const rowBox = trigger.getBoundingClientRect();
		if (bodyRef && list && (rowBox.bottom > list.bottom || rowBox.top < list.top)) {
			bodyRef.scrollTop += rowBox.top - list.top - Math.max(0, (list.height - rowBox.height) / 2);
		}
		// A fixed row takes focus too (it is focusable from code only): the ring
		// marks the row the tapped name stands for.
		if (actionable || trigger.hasAttribute('tabindex')) trigger.focus({ preventScroll: true });
	}

	$effect(() => {
		const hosts = [agentHost, runnerHost, projectHost].filter((h): h is HTMLElement => !!h);
		if (!hosts.length || typeof MutationObserver === 'undefined') return;
		const observer = new MutationObserver((records) => {
			// Sync first: a menu that closed on a pick starts its page's slide here.
			syncHostedPage();
			for (const record of records) {
				for (const node of record.removedNodes) keepGhost(record.target as HTMLElement, node);
			}
		});
		for (const host of hosts) observer.observe(host, { childList: true });
		return () => observer.disconnect();
	});

	/** Set by an Escape that closes the panel while focus is on the page, not a control. */
	let escapeLostFocus = false;

	let historyEntry = false;
	/** A page has its own history entry over the panel's, so Android Back returns to the list. */
	let pageEntry = false;

	// The panel's entries are its own: a chat entry never copies them.
	registerOverlayKeys('mobileControls', 'mobileControlsPage');

	/** Releases the panel's hold on its entry (`holdEntry`), while it has one. */
	let releaseHold: (() => void) | null = null;

	/**
	 * Pop the panel's entry and what stands on it: its page, or the Workspace
	 * folders list, which a tap outside closes together with the panel.
	 */
	function popPanelEntries(hadPage: boolean) {
		void appHistory.back(
			() => 1 + (hadPage && page.state?.mobileControlsPage ? 1 : 0) + (page.state?.workspaceFolders ? 1 : 0),
			(current) => !!current.mobileControls
		);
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
			popPanelEntries(pageEntry);
		}
		pageEntry = false;
		closePanel();
	}

	function pushPageEntry(target: Page) {
		if (!historyEntry || pageEntry) return;
		pageEntry = true;
		void appHistory.push((current) => ({ ...current, mobileControls: true, mobileControlsPage: target }), undefined, { cover: true }).then((ok) => {
			// Router not ready (tests): Back closes the panel instead.
			if (!ok) pageEntry = false;
		});
	}

	$effect(() => {
		const isOpen = open;
		untrack(() => {
			clearTimeout(renderTimer);
			if (isOpen) {
				closingPanel = false;
				escapeLostFocus = false;
				// Reopened inside the closing slide by a trigger outside the sheet
				// (Setup on the context line): start from the list, not the page
				// it closed on, which would close it again (a direct page with no menu).
				if (resetPending) resetPages();
				// The context line asked for a sheet; the bar's cells set their own.
				if (setupRow) kind = 'setup';
				else if (sheet) kind = sheet;
				openedFromRow = setupRow;
				// The task list is the whole sheet: its page, with no list behind it.
				if (!setupRow && sheet === 'tasks') {
					setPage('tasks');
					direct = true;
					opener = null;
				}
				clearGhosts();
				rendered = true;
				void focusPanel();
				if (!historyEntry) {
					historyEntry = true;
					releaseHold?.();
					releaseHold = holdEntry(leaveForNavigation);
					void appHistory.push((current) => ({ ...current, mobileControls: true }), undefined, { cover: true }).then((ok) => {
						// Router not ready (tests): Back just won't close the panel.
						if (!ok) historyEntry = false;
					});
				}
				void tick().then(() => {
					if (bodyRef && pageName === 'main') bodyRef.scrollTop = 0;
				});
				// A name on the composer's context line: go straight to its selector.
				if (setupRow && kind === 'setup' && pageName === 'main') void openSetupRow(setupRow);
			} else {
				releaseHold?.();
				releaseHold = null;
				setupDirect = false;
				dismissHostedMenus();
				resetPending = true;
				renderTimer = setTimeout(() => {
					rendered = false;
					clearGhosts();
					resetPages();
				}, 400);
				// Focus on another control is never taken back.
				const holds = escapeLostFocus ? pickerHoldsFocus(panelRef) : panelRef?.contains(document.activeElement);
				escapeLostFocus = false;
				if (holds) {
					// Focus goes back to the control that opened this sheet: the name
					// that was tapped, else the sheet's own button. Tasks leaves the
					// line with its last task: "Setup" is the nearest then.
					const opener = (openedFromRow && document.querySelector<HTMLElement>(`.composer-context-line .ccl-btn[data-row="${openedFromRow}"]`))
						|| document.querySelector<HTMLElement>(KIND_OPENER[kind])
						|| document.querySelector<HTMLElement>(KIND_OPENER.setup);
					opener?.focus({ preventScroll: true });
				}
				if (historyEntry) {
					historyEntry = false;
					// Pop the page's entry too, so no dead Back press is left behind.
					popPanelEntries(pageEntry);
				}
				pageEntry = false;
			}
		});
	});

	$effect(() => () => {
		clearTimeout(leaveTimer);
		clearTimeout(renderTimer);
		releaseHold?.();
	});

	// Android Back on a page pops that page's entry: return to the list.
	$effect(() => {
		const pageInHistory = !!page.state?.mobileControlsPage;
		untrack(() => {
			// A step the shared queue is still landing is the app's, not Back.
			if (appHistory.busy) return;
			if (!pageInHistory && pageEntry && open) backToMain(true);
		});
	});

	// Android Back pops the entry the panel pushed: close without popping again.
	$effect(() => {
		const inHistory = !!page.state?.mobileControls;
		untrack(() => {
			if (appHistory.busy) return;
			if (!inHistory && historyEntry && open) {
				historyEntry = false;
				closePanel();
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
		escapeLostFocus = (direct || pageName === 'main') && pickerHoldsFocus();
		back();
	}

	// ── Drag: the grip or header down to close; the permission chip sideways ──
	interface Drag {
		id: number;
		x: number;
		y: number;
		kind: 'pending' | 'close' | 'step' | 'none';
		cell: string | null;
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
	let suppressClick = false;

	function panelHeight(): number {
		return panelRef?.offsetHeight || Math.round(window.innerHeight * 0.86);
	}

	/** A press on the permission chip may become a sideways step (a new chat only). */
	function startBarDrag(event: PointerEvent) {
		if (event.button !== 0 || open || drag) return;
		const cell = (event.target as Element | null)?.closest<HTMLElement>('[data-cell]')?.dataset.cell ?? null;
		suppressClick = false;
		if (cell !== 'access' || !accessSteps) return;
		drag = { id: event.pointerId, x: event.clientX, y: event.clientY, kind: 'pending', cell, height: 0, offset: 0, tracker: new VelocityTracker(), el: event.currentTarget as Element };
	}

	function startHeadDrag(event: PointerEvent) {
		if (event.button !== 0 || !open || drag) return;
		if ((event.target as Element | null)?.closest('button')) return;
		drag = { id: event.pointerId, x: event.clientX, y: event.clientY, kind: 'pending', cell: 'head', height: panelHeight(), offset: 0, tracker: new VelocityTracker(), el: event.currentTarget as Element };
	}

	function handlePointerMove(event: PointerEvent) {
		const d = drag;
		if (!d || event.pointerId !== d.id) return;
		const dx = event.clientX - d.x;
		const dy = event.clientY - d.y;
		if (d.kind === 'pending') {
			const axis = dragAxis(dx, dy);
			if (!axis) return;
			if (d.cell === 'head') d.kind = axis === 'vertical' ? 'close' : 'none';
			else d.kind = axis === 'horizontal' && !permissionUpdating ? 'step' : 'none';
			if (d.kind === 'none') { drag = null; return; }
			suppressClick = true;
			try { d.el?.setPointerCapture?.(event.pointerId); } catch { /* synthetic pointer */ }
		}
		if (event.cancelable) event.preventDefault();
		if (d.kind === 'close') {
			d.offset = dy < 0 ? dy * 0.15 : dy;
			dragOffset = d.offset;
			dragHeight = d.height;
			d.tracker.add(event.clientY, event.timeStamp || performance.now());
		} else if (d.kind === 'step') {
			const next = permissionPending ? null : stepValue(accessValues, accessValue, dx, BYPASS);
			preview = next && next !== accessValue ? next : null;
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
		} else if (d.kind === 'step') {
			const chosen = preview;
			preview = null;
			if (!cancelled && chosen) onPermissionSelect(chosen);
		}
		if (suppressClick) setTimeout(() => { suppressClick = false; }, 0);
	}

	function guardClick(event: MouseEvent) {
		if (!suppressClick) return;
		event.preventDefault();
		event.stopPropagation();
		suppressClick = false;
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
	// context line reads them with every sheet closed, and a new chat has no
	// transcript list to load them (the store counts its users).
	$effect(() => watches.track());

	function toggleAway() {
		if (!awayGlobal && awayAvailable && !awayBusy) onToggleAway?.();
	}

	/**
	 * An effort pick: a level pins it, null goes back to Auto. The sheet closes
	 * either way, also when the tap changes nothing.
	 */
	function pickEffort(value: string | null) {
		if (value === null ? effortPinned : value !== effortValue || !effortPinned) onEffortSelect(value);
		closePanel();
	}

	/** A tool access pick closes the sheet; the chip shows the result. */
	function pickAccess(value: string) {
		if (permissionUpdating) return;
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

	/** Picking a model closes the sheet. */
	function pickModel(value: string) {
		onModelSelect(value);
		closePanel();
	}
</script>

<svelte:window onkeydown={handleKeydown} />

<!-- The quick bar: the composer's bottom edge on the phone. Three cells, the
     same three in every chat: model, permission, usage. -->
<div class="mobile-composer-controls" inert={inertToolbar}>
	<!-- The cells are the tab stops; the bar itself takes the permission chip's sideways step. -->
	<!-- svelte-ignore a11y_interactive_supports_focus -->
	<div
		bind:this={barRef}
		class="qbar"
		role="toolbar"
		aria-label="Quick controls"
		data-fit={fit}
		data-no-drawer-swipe
		onpointerdown={startBarDrag}
		onclickcapture={guardClick}
	>
		<button
			type="button"
			class="qcell model"
			class:locked={modelLocked}
			data-cell="model"
			aria-haspopup="dialog"
			aria-expanded={open && kind === 'model'}
			aria-controls={panelId}
			aria-label={`Model: ${modelLabel}${effortChip ? `, reasoning effort ${effortLabel}` : ''}${labelSpeed !== 'standard' ? `, ${SPEED_NAMES[labelSpeed].toLowerCase()} mode` : ''}${modelLocked ? ', locked' : ''}`}
			onclick={() => openSheet('model')}
		>
			<span class="ql"><SpeedLabel text={modelLabel} speed={labelSpeed} bolt={false} /></span>
			{#if effortChip}<span class="qeffort" class:auto={effortChip.auto} data-effort-level aria-hidden="true"><span class="qdot">·</span>{effortChip.label}</span>{/if}
			{#if labelSpeed !== 'standard'}<span class="qi" data-fast-badge data-speed={labelSpeed} aria-hidden="true"><Zap size={12} fill="currentColor" />{#if labelSpeed === 'ultrafast'}<Zap size={12} fill="currentColor" />{/if}</span>{/if}
			{#if modelLocked}<Lock size={14} class="qchev qlock" aria-hidden="true" />{:else}<ChevronDown size={14} class="qchev" aria-hidden="true" />{/if}
		</button>

		{#if accessShown}
			{@const AccessIcon = accessIcons[shownAccess] ?? Hand}
			<button
				type="button"
				class="qcell access"
				class:stepping={preview !== null}
				class:danger={shownAccess === BYPASS}
				data-cell="access"
				aria-haspopup="dialog"
				aria-expanded={open && kind === 'permissions'}
				aria-controls={panelId}
				aria-busy={permissionUpdating || permissionPending || undefined}
				aria-label={`Permission mode: ${shownAccess ? (ACCESS_LABEL[shownAccess] ?? shownAccess) : 'loading'}${permissionUpdating ? ', saving' : ''}${awayOn ? ', Away mode on' : ''}`}
				onclick={() => openSheet('permissions')}
			>
				{#if shownAccess}<span class="qicon" aria-hidden="true"><AccessIcon size={14} /></span>{/if}
				<span class="ql">{shownAccess ? (ACCESS_SHORT[shownAccess] ?? shownAccess) : 'Access'}</span>
				{#if awayOn}<span class="qi" data-away-badge aria-hidden="true"><Moon size={12} fill="currentColor" /></span>{/if}
				{#if permissionUpdating || (permissionPending && !shownAccess)}<LoaderCircle size={14} class="mcc-spin qspin" aria-hidden="true" />{:else}<ChevronDown size={14} class="qchev" aria-hidden="true" />{/if}
			</button>
		{/if}

		<!-- Always mounted, in every chat: this cell measures usage and its ring
		     opens the Context and usage sheet (the details are drawn there). -->
		<div class="qcell usage" class:over={usageOverLimit} data-cell="usage">
			<ContextUsageBar bind:percent={usagePercent} bind:overLimit={usageOverLimit} bind:unknownWindowUsed={usageUnknownUsed} onTrigger={() => openSheet('usage')} expanded={open && kind === 'usage'} showPercent />
		</div>
	</div>
</div>

<!-- The sheet shell, portaled to <body>: one at a time, `kind` picks its body. -->
<div class="mcp-portal" use:portal data-composer-owned-overlay="true" data-no-drawer-swipe>
	{#if panelVisible || rendered}
		<!-- svelte-ignore a11y_click_events_have_key_events -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<div class="mcp-scrim" class:live={panelVisible} class:dragging={dragOffset !== null} style:opacity={scrimOpacity} onclick={closePanel}></div>
	{/if}
	<div
		id={panelId}
		bind:this={panelRef}
		use:obscuresTranscript={panelVisible || rendered}
		class="mcp"
		class:dragging={dragOffset !== null}
		class:shown={panelVisible}
		class:sub={onSubPage && !direct}
		class:fit={!tall}
		data-sheet={kind}
		role="dialog"
		aria-modal="true"
		aria-label={pageTitle}
		aria-hidden={!panelVisible}
		inert={!open}
		tabindex="-1"
		onkeydown={(e) => { if (open && panelRef) wrapTabWithin(panelRef, e); }}
		style:transform={`translateY(${panelShift})`}
	>
		<!-- Grip and title: dragging either down closes the sheet from any page. -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<header class="mcp-head" onpointerdown={startHeadDrag}>
			<span class="mcp-grab" aria-hidden="true"></span>
			<div class="mcp-head-row">
				<button bind:this={backRef} type="button" class="mcp-back" aria-label={`Back to ${KIND_TITLES[kind]}`} tabindex={onSubPage && !direct ? 0 : -1}
					aria-hidden={!onSubPage || direct} onclick={() => backToMain()}><ChevronLeft size={20} strokeWidth={1.8} aria-hidden="true" /></button>
				<h2 class="mcp-title" aria-live="polite">{pageTitle}</h2>
				<button bind:this={closeRef} type="button" class="mcp-close" aria-label="Close" onclick={closePanel}><X size={20} strokeWidth={1.8} aria-hidden="true" /></button>
			</div>
		</header>

		<div class="mcp-pages">
			<!-- ═══ Main: this sheet's own body ═══ -->
			<section class="mcp-page no-foot" data-page="main" class:active={!onSubPage} class:under={onSubPage} inert={onSubPage} aria-label={KIND_TITLES[kind]}>
				<div class="mcp-scroll" class:model-scroll={tall} bind:this={bodyRef}>
					{#if rendered || panelVisible}
						{#if kind === 'model'}
							{#if modelLocked}
								<!-- Nothing to pick: the model, and why. -->
								<div class="mcp-group">
									<div class="mcp-row static" data-row="model-locked">
										<span class="mcp-ic glyph" aria-hidden="true"><ProviderGlyph kind={modelGlyph} size={18} /></span>
										<span class="mcp-lbl"><span>{modelLabel}</span></span>
										<Lock size={18} class="mcp-chev" aria-hidden="true" />
									</div>
								</div>
								<p class="mcp-note" data-testid="model-locked-note">The model is locked for this chat.</p>
							{:else}
								<!-- The sheet covers the chip: this names whose speed, effort and context limit follow. -->
								<h3 class="mcp-glabel mcp-model-name" data-model-in-use>
									<span class="glyph" aria-hidden="true"><ProviderGlyph kind={modelGlyph} size={14} /></span>{chosenModelLabel}
								</h3>
								<div class="mcp-group" data-model-settings>
									{#if speedPickerShown}
										<div class="mcp-stack" data-row="speed">
											<div class="mcp-rowhead">
												<span class="mcp-ic" aria-hidden="true"><Zap size={18} /></span>
												<span class="mcp-lbl"><span>Speed</span><small data-testid="ultrafast-cost">{ultrafastCost(ultrafastBilling, true)}</small></span>
												{#if fastPending}<LoaderCircle size={18} class="mcc-spin mcp-chev" aria-hidden="true" />{/if}
											</div>
											<!-- While the chat's own value loads, no tier is checked. -->
											<div class="mcp-seg" role="radiogroup" aria-label="Speed" aria-busy={fastPending || undefined} style:--n={SPEED_OPTIONS.length}>
												{#each SPEED_OPTIONS as option (option.value)}
													<button type="button" role="radio" aria-checked={!fastPending && sheetSpeed === option.value}
														disabled={fastPending} title={option.title} data-speed={option.value}
														onclick={() => { if (!fastPending && option.value !== sheetSpeed) onSelectSpeed?.(option.value); }}>{option.label}</button>
												{/each}
											</div>
											{#if fastWaitsForNextMessage}<p class="mcp-help" data-testid="fast-applies-notice" role="status">{speedAppliesNotice(sheetSpeed)}</p>{/if}
										</div>
									{:else if fastShown}
										<div class="mcp-stack flush" data-row="fast">
											<button type="button" class="mcp-row" role="switch" aria-label={fastPending ? 'Fast mode: loading' : 'Fast mode'}
												aria-checked={fastPending ? false : fastEnabled} aria-busy={fastPending || undefined} disabled={fastPending}
												onclick={() => { if (!fastPending) onToggleFast?.(); }}>
												<span class="mcp-ic" aria-hidden="true"><Zap size={18} /></span>
												<span class="mcp-lbl"><span>Fast mode</span><small>Higher price</small></span>
												{#if fastPending}<LoaderCircle size={18} class="mcc-spin mcp-chev" aria-hidden="true" />{:else}<span class="mcp-sw" aria-hidden="true"></span>{/if}
											</button>
											{#if fastWaitsForNextMessage}<p class="mcp-help in-row" data-testid="fast-applies-notice" role="status">{fastAppliesNotice(fastEnabled)}</p>{/if}
										</div>
									{/if}
									<div class="mcp-stack" data-row="effort">
										<div class="mcp-rowhead">
											<span class="mcp-ic" aria-hidden="true"><Gauge size={18} /></span>
											<span class="mcp-lbl"><span>{effortFor ? `Reasoning effort for ${effortFor}` : 'Reasoning effort'}</span></span>
											{#if !effortKnown && effortValue}
												<!-- A level pinned before the model's levels are known still runs: say it. -->
												<span class="mcp-val" data-effort-pinned>{effortValue}</span>
											{/if}
											{#if !effortLocked}
												<!-- Auto is an effort pick like the levels: it closes the sheet too. -->
												<button type="button" class="mcp-chip mcp-auto" aria-pressed={!effortPinned}
													title={effortPinned ? "Back to Auto: run at the model's default" : "Auto: the model's default is in use"}
													onclick={() => pickEffort(null)}>Auto</button>
											{/if}
										</div>
										<div class="mcp-effort-body">
											{#each effortNotes as note}
												<p class="mcp-effort-note" class:current={note.current} aria-hidden={!note.current}>{note.text}</p>
											{/each}
											{#if !effortLocked}
												<!-- The outlined segment is the model's default, said for screen readers too. -->
												<!-- svelte-ignore a11y_no_static_element_interactions, a11y_interactive_supports_focus -->
												<div class="mcp-seg accent" role="radiogroup" aria-label="Reasoning effort" style:--n={effortOptions.length} onkeydown={roveFocus}>
													<span id={effortDefaultNoteId} hidden>Model default</span>
													{#each effortOptions as option (option.value)}
														<button type="button" role="radio" aria-checked={option.value === effortChecked}
															class:auto={!effortValue && option.value === effortDefaultValue}
															aria-describedby={!effortValue && option.value === effortDefaultValue ? effortDefaultNoteId : undefined}
															title={option.description} onclick={() => pickEffort(option.value)}>{option.label}</button>
													{/each}
												</div>
											{/if}
										</div>
									</div>
								</div>
								<div class="mcp-model">
									<ModelPickerPanel
										sheet
										scrollRoot={bodyRef}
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
						{:else if kind === 'permissions'}
							<!-- svelte-ignore a11y_no_static_element_interactions, a11y_interactive_supports_focus -->
							<div class="mcp-group mcp-access" role="radiogroup" aria-label="Tool access" aria-busy={permissionUpdating} onkeydown={roveFocus}>
								{#each permissionOptions as option (option.value)}
									{@const Icon = accessIcons[option.value] ?? Hand}
									{@const lineId = `${uid}-access-${option.value}`}
									<button type="button" class="mcp-row" role="radio" class:danger={option.value === BYPASS}
										aria-checked={option.value === accessValue} aria-label={ACCESS_LABEL[option.value] ?? option.label}
										aria-describedby={lineId} disabled={permissionUpdating} onclick={() => pickAccess(option.value)}>
										<span class="mcp-ic" aria-hidden="true"><Icon size={18} /></span>
										<span class="mcp-lbl wrap"><span>{ACCESS_LABEL[option.value] ?? option.label}</span><small id={lineId}>{ACCESS_LINE[option.value] ?? option.description ?? ''}</small></span>
										{#if option.value === accessValue}<Check size={18} class="mcp-chev mcp-check" aria-hidden="true" />{/if}
									</button>
								{/each}
							</div>
							{#if permissionUpdating}
								<p class="mcp-note access-help" role="status"><LoaderCircle size={13} class="mcc-spin" aria-hidden="true" />Saving</p>
							{:else if !accessValue}
								<p class="mcp-note access-help" role="status">Loading…</p>
							{/if}
							{#if awayShown}
								<!-- Apart from the list: the one control on this sheet that stays. -->
								<div class="mcp-group mcp-apart">
									<button type="button" class="mcp-row" role="switch" aria-label={awayGlobal ? 'Away mode, on for all chats' : 'Away mode'} aria-checked={awayChecked}
										aria-disabled={awayGlobal || !awayAvailable || awayBusy || undefined} onclick={toggleAway}>
										<span class="mcp-ic" aria-hidden="true"><Moon size={18} /></span>
										<span class="mcp-lbl"><span>Away mode</span><small>{awayGlobal ? 'On for all chats' : awayAvailable ? 'Answers questions for you. Approval requests are declined.' : 'Available after the first message'}</small></span>
										{#if awayBusy}<LoaderCircle size={18} class="mcc-spin mcp-chev" aria-hidden="true" />{:else}<span class="mcp-sw" aria-hidden="true"></span>{/if}
									</button>
								</div>
							{/if}
						{:else if kind === 'usage'}
							<div class="mcp-usage"><ContextUsageBar inline /></div>
						{:else if kind === 'setup'}
							{#if showSetup && rendered}
								<section class="mcp-group mcp-setup" aria-label={newChat ? 'New chat' : 'Setup'}><ContextPillBar sheetMode {menuHosts} /></section>
							{/if}
						{/if}
					{/if}
				</div>
			</section>

			<!-- ═══ Pages: slide in from the right ═══ -->
			<section class="mcp-page" data-page="agent" class:active={pageName === 'agent'} inert={pageName !== 'agent'} aria-label="Agent">
				<div class="mcp-scroll">
					<div class="mcp-host agent-host" bind:this={agentHost}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="runner" class:active={pageName === 'runner'} inert={pageName !== 'runner'} aria-label={PAGE_TITLE.runner}>
				<div class="mcp-scroll">
					<div class="mcp-host runner-host" bind:this={runnerHost}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="project" class:active={pageName === 'project'} inert={pageName !== 'project'} aria-label="Project">
				<div class="mcp-scroll">
					<div class="mcp-host project-host" bind:this={projectHost}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="tasks" class:active={pageName === 'tasks'} inert={pageName !== 'tasks'} aria-label={tasksTitle}>
				{#if mounted('tasks')}
					<RunningTasksList sessionId={$activeSession.sessionId} variant="page" onClose={closePanel} />
				{/if}
			</section>
		</div>
	</div>
</div>

<style>
	/* ── Quick bar ───────────────────────────────────────────────────── */
	.mobile-composer-controls { position: relative; min-width: 0; }
	/* One quiet line along the composer's bottom edge: model, permission, usage. */
	.qbar {
		position: relative;
		display: flex;
		align-items: center;
		gap: 2px;
		min-width: 0;
		min-height: 44px;
		padding: 0 4px;
		user-select: none;
		-webkit-user-select: none;
	}
	.qcell {
		position: relative;
		flex: none;
		min-width: 44px;
		min-height: 44px;
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
		padding: 0 8px;
		border: 0;
		border-radius: var(--radius);
		background: transparent;
		color: color-mix(in oklab, var(--foreground) 86%, var(--background));
		font: inherit;
		white-space: nowrap;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: background-color 0.15s, transform 0.15s;
	}
	@media (hover: hover) {
		.qcell:hover { background: var(--hover-overlay); }
	}
	.qcell:active { background: var(--active-overlay); }
	.qcell[aria-expanded='true'] { background: var(--muted); }
	/* The permission chip takes a sideways step in a new chat: the browser keeps vertical pans. */
	.qcell.access { touch-action: pan-y; }
	.ql {
		min-width: 0;
		font-size: 13px;
		font-weight: 500;
		line-height: 1.2;
		font-variant-numeric: tabular-nums;
	}
	/* Model · effort: the level that runs. A pinned level is in the full text
	   colour; the one Auto picks is muted. */
	.qeffort { display: inline-flex; gap: 4px; flex: none; font-size: 13px; font-weight: 500; line-height: 1.2; }
	/* Picked by Auto, not pinned: lighter and muted, so it reads as a report. */
	.qeffort.auto { color: var(--muted-foreground); font-weight: 400; }
	.qdot { color: var(--muted-foreground); opacity: 0.8; }
	.qi { display: inline-flex; align-items: center; flex: none; color: var(--primary); }
	.qi :global(svg + svg) { margin-left: -5px; }
	.qicon { display: grid; place-items: center; flex: none; color: var(--muted-foreground); }
	.qcell :global(.qchev), .qcell :global(.qspin) { flex: none; color: var(--muted-foreground); opacity: 0.8; }
	.qcell.locked { color: var(--subtle-foreground, var(--muted-foreground)); }
	.qcell.danger, .qcell.danger .qicon { color: var(--destructive); }
	.qcell.stepping { background: var(--muted); transform: scale(1.04); }
	.qcell:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* The usage cell hosts the shared ring button, stretched over the cell, at the right edge. */
	.qcell.usage { cursor: default; padding: 0; margin-left: auto; }
	.qcell.usage :global(.usage-context-wrapper) { position: static; display: contents; }
	.qcell.usage :global(.usage-indicator) {
		width: 100%;
		height: 100%;
		min-height: 44px;
		margin: 0;
		padding: 0 8px;
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
		border-radius: var(--radius);
		color: inherit;
	}
	.qcell.usage :global(.usage-indicator[aria-expanded='true']) { background: var(--muted); }
	.qcell.usage :global(.usage-ring) { width: 18px; height: 18px; }
	.qcell.usage :global(.usage-percent) { font-size: 13px; font-weight: 500; line-height: 1.2; font-variant-numeric: tabular-nums; }

	/* When the bar runs out of room, parts give way in order and only as far as
	   measured (measureFit): decoration before information. The permission word
	   never shortens and never hides. */
	/* 1. The chevrons; a hairline then stands between the two chips. */
	.qbar:not([data-fit='0']) .qcell :global(.qchev:not(.qlock)) { display: none; }
	.qbar:not([data-fit='0']) .qcell.model + .qcell.access::before {
		content: '';
		position: absolute;
		left: -1px;
		top: 13px;
		bottom: 13px;
		width: 1px;
		background: var(--border-strong);
	}
	/* 2. The usage number ("Over" is a warning, not a number: it stays). */
	.qbar:is([data-fit='2'], [data-fit='3'], [data-fit='4'], [data-fit='5']) .qcell.usage:not(.over) :global(.usage-percent) { display: none; }
	/* 3. The permission icon, except Bypass's crossed shield. */
	.qbar:is([data-fit='3'], [data-fit='4'], [data-fit='5']) .qcell.access:not(.danger) .qicon { display: none; }
	/* 4. The model name shortens, down to eight characters. */
	.qbar:is([data-fit='4'], [data-fit='5']) .qcell.model { flex: 0 1 auto; min-width: 0; }
	.qbar:is([data-fit='4'], [data-fit='5']) .qcell.model .ql { min-width: 8ch; overflow: hidden; text-overflow: ellipsis; }
	/* 5. The effort level leaves the chip (it stays in the accessible name). */
	.qbar[data-fit='5'] .qeffort { display: none; }

	/* ── Panel ───────────────────────────────────────────────────────── */
	.mcp-scrim {
		position: fixed;
		inset: 0;
		z-index: 120;
		background: var(--modal-overlay);
		opacity: 0;
		pointer-events: none;
		transition: opacity 0.3s ease;
	}
	.mcp-scrim.live { pointer-events: auto; }
	.mcp-scrim.dragging { transition: none; }
	.mcp {
		--mcp-ease: cubic-bezier(0.22, 1, 0.36, 1);
		--mcp-row-radius: calc(var(--radius) * 1.15);
		position: fixed;
		left: 0;
		right: 0;
		/* Ends at the keyboard's top edge; its own top edge does not move. */
		bottom: max(0px, calc(100dvh - var(--app-viewport-height, 100dvh)));
		/* Never over the 56px chat header, on either phone surface. */
		top: calc(env(safe-area-inset-top, 0px) + 56px);
		z-index: 121;
		display: flex;
		flex-direction: column;
		overflow: hidden;
		background: var(--popover);
		color: var(--foreground);
		border-top: 1px solid var(--border-strong);
		border-radius: calc(var(--radius) * 2) calc(var(--radius) * 2) 0 0;
		box-shadow: var(--shadow-l);
		outline: none;
		visibility: hidden;
		transition: transform 0.36s var(--mcp-ease), visibility 0s linear 0.36s;
	}
	.mcp.shown { visibility: visible; transition: transform 0.36s var(--mcp-ease), visibility 0s; }
	/* Only a dragged sheet keeps its own layer: a settled one's text stays crisp. */
	.mcp.dragging { transition: none; will-change: transform; }

	/* Header: the grip, then one row with the title centred. */
	.mcp-head { flex-shrink: 0; padding: 8px 18px 0; touch-action: none; cursor: grab; user-select: none; -webkit-user-select: none; }
	.mcp-grab { display: block; width: 38px; height: 5px; margin: 0 auto 6px; border-radius: 3px; background: var(--border-strong); transition: width 0.15s, background-color 0.15s; }
	.mcp.dragging .mcp-grab { width: 48px; background: var(--muted-foreground); }
	.mcp.dragging .mcp-head { cursor: grabbing; }
	.mcp-head-row { position: relative; display: grid; grid-template-columns: 44px minmax(0, 1fr) 44px; align-items: center; min-height: 44px; }
	.mcp-title {
		grid-column: 2;
		margin: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		text-align: center;
		font-size: 17px;
		font-weight: 650;
		letter-spacing: -0.01em;
	}
	.mcp-back {
		grid-column: 1;
		grid-row: 1;
		display: grid;
		place-items: center;
		width: 44px;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: 50%;
		background: transparent;
		color: var(--foreground);
		cursor: pointer;
		opacity: 0;
		pointer-events: none;
		transform: translateX(6px);
		transition: opacity 0.2s ease, transform 0.3s var(--mcp-ease), background-color 0.15s;
	}
	.mcp.sub .mcp-back { opacity: 1; pointer-events: auto; transform: none; }
	@media (hover: hover) {
		.mcp-back:hover { background: var(--hover-overlay); }
	}
	.mcp-back:active { background: var(--active-overlay); }
	/* Close: in the title's row, centred on the cards' chevron column. Drag and
	   the backdrop still dismiss. */
	.mcp-close {
		grid-column: 3;
		grid-row: 1;
		display: grid;
		place-items: center;
		width: 44px;
		height: 44px;
		padding: 0;
		border: 0;
		border-radius: 50%;
		background: transparent;
		color: var(--muted-foreground);
		cursor: pointer;
		transition: background-color 0.15s, color 0.15s;
	}
	@media (hover: hover) {
		.mcp-close:hover { background: var(--hover-overlay); color: var(--foreground); }
	}
	.mcp-close:active { background: var(--active-overlay); color: var(--foreground); }
	.mcp-close:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }

	/* Pages: the active one in place, the main list shifted left and dimmed
	   under a sub-page, the rest waiting off to the right. `clip`, not only
	   `hidden`: a hidden box can still be scrolled by script, and focusing a
	   control on a page that is still sliding in would push every page sideways. */
	.mcp-pages { position: relative; flex: 1; min-height: 0; overflow: hidden; overflow: clip; }
	.mcp-page {
		position: absolute;
		inset: 0;
		display: flex;
		flex-direction: column;
		background: var(--popover);
		transform: translateX(100%);
		transition: transform 0.32s var(--mcp-ease), opacity 0.32s var(--mcp-ease);
	}
	.mcp-page.active { transform: none; }
	.mcp-page.under { transform: translateX(-28%); opacity: 0.4; }
	.mcp-page:not(.active):not(.under) { visibility: hidden; transition: transform 0.32s var(--mcp-ease), opacity 0.32s var(--mcp-ease), visibility 0s linear 0.32s; }
	.mcp-scroll {
		flex: 1;
		min-height: 0;
		padding: 0 16px 16px;
		overflow-x: hidden;
		overflow-y: auto;
		overscroll-behavior: contain;
		scrollbar-width: none;
		-webkit-overflow-scrolling: touch;
	}
	.mcp-scroll::-webkit-scrollbar { display: none; }

	/* The Auto pill in Reasoning effort's row head. The negative block margin
	   keeps it out of the head's height, so late effort metadata adding or
	   removing it never moves the rows. */
	.mcp-chip {
		display: inline-flex;
		align-items: center;
		flex: none;
		min-height: 28px;
		padding: 4px 12px;
		margin-block: -4px;
		border: 0;
		border-radius: 999px;
		background: var(--muted);
		color: var(--muted-foreground);
		font: inherit;
		font-size: 12.5px;
		font-weight: 500;
		line-height: 1.2;
		white-space: nowrap;
		cursor: pointer;
	}
	/* 44px of touch height around a 28px pill. */
	.mcp-chip::after { content: ''; position: absolute; inset: -8px -4px; }
	.mcp-chip { position: relative; }
	.mcp-chip.mcp-auto[aria-pressed='true'] { color: var(--primary); background: color-mix(in oklab, var(--primary) 14%, transparent); font-weight: 600; }

	/* Grouped list */
	.mcp-glabel { margin: 0; padding: 4px 8px 7px; font-size: 13px; font-weight: 500; color: var(--muted-foreground); }
	.mcp-group { margin-bottom: 20px; overflow: hidden; border: 1px solid var(--border); border-radius: var(--mcp-row-radius); background: var(--card); }
	.mcp-group + .mcp-note { margin-top: -10px; }
	.mcp-row {
		display: flex;
		align-items: center;
		gap: 12px;
		width: 100%;
		min-height: 48px;
		padding: 8px 14px;
		border: 0;
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 15px;
		text-align: left;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: background-color 0.15s;
	}
	@media (hover: hover) {
		.mcp-row:hover:not(:disabled):not([aria-disabled='true']) { background: var(--hover-overlay); }
	}
	.mcp-row:active:not(:disabled):not([aria-disabled='true']) { background: var(--muted); }
	.mcp-row:disabled { cursor: default; }
	.mcp-group > * + * { border-top: 1px solid var(--border); }
	/* One phone row: a card row with a bare 18px glyph. */
	.mcp-ic {
		display: grid;
		place-items: center;
		width: 18px;
		height: 18px;
		flex: none;
		color: var(--muted-foreground);
	}
	.mcp-lbl { flex: 1; min-width: 0; }
	/* 22 + 1 + 16: the two lines of a row sit 20px apart, centre to centre. */
	.mcp-lbl > span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; line-height: 22px; }
	.mcp-lbl small { display: block; margin-top: 1px; font-size: 12.5px; color: var(--muted-foreground); line-height: 16px; }
	.mcp-scroll :global(.mcp-chev) { flex: none; color: var(--muted-foreground); opacity: 0.75; }

	/* Switch rows */
	/* The shared Switch's phone measure (36x22, 18px thumb); the whole row is its tap area. */
	.mcp-sw { position: relative; width: 36px; height: 22px; flex: none; border-radius: 999px; background: var(--switch-off); box-shadow: inset 0 0 0 1px var(--switch-off-edge); transition: background-color 0.2s; }
	.mcp-sw::after {
		content: '';
		position: absolute;
		top: 2px;
		left: 2px;
		width: 18px;
		height: 18px;
		border-radius: 50%;
		background: var(--switch-thumb);
		box-shadow: 0 0 0 0.5px var(--switch-thumb-edge), 0 1px 2px var(--switch-thumb-edge);
		transition: transform 0.22s var(--mcp-ease);
	}
	.mcp-row[aria-checked='true'] .mcp-sw { background: var(--switch-on); box-shadow: none; }
	.mcp-row[aria-checked='true'] .mcp-sw::after { transform: translateX(14px); }
	.mcp-row[aria-disabled='true'] { cursor: default; }
	.mcp-row[aria-disabled='true'] .mcp-lbl > span, .mcp-row[aria-disabled='true'] .mcp-ic { opacity: 0.5; }
	.mcp-row[aria-disabled='true'] .mcp-sw { opacity: 0.4; }

	/* Stacked rows: label over a segmented control */
	.mcp-stack { padding: 12px 14px 14px; }
	.mcp-rowhead { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; font-size: 15px; }
	.mcp-val { flex: none; font-size: 14px; color: var(--muted-foreground); }
	/* Reserve the intrinsic height of both the choices and their full explanations.
	   visibility (not display:none) keeps the slot stable at narrow widths/text zoom. */
	.mcp-effort-body { display: grid; min-height: 46px; }
	.mcp-effort-body > * { grid-area: 1 / 1; }
	.mcp-effort-note { align-self: center; margin: 0; font-size: 12.5px; line-height: 16px; color: var(--muted-foreground); visibility: hidden; }
	.mcp-effort-note.current { visibility: visible; }
	.mcp-seg {
		display: grid;
		grid-template-columns: repeat(var(--n, 4), minmax(0, 1fr));
		gap: 3px;
		padding: 3px;
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) * 0.9);
		background: var(--muted);
	}
	.mcp-seg button {
		min-width: 0;
		min-height: 38px;
		padding: 4px 2px;
		overflow: hidden;
		border: 0;
		border-radius: calc(var(--radius) * 0.65);
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 13.5px;
		font-weight: 500;
		line-height: 1.15;
		text-overflow: ellipsis;
		white-space: nowrap;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: background-color 0.15s, color 0.15s, box-shadow 0.15s;
	}
	.mcp-seg button:hover:not(:disabled) { color: var(--foreground); }
	/* Settings' Segmented, thumb-sized: a grey tray and a card-coloured selected
	   segment with a hairline. */
	.mcp-seg button[aria-checked='true'] {
		background: var(--segment-selected);
		color: var(--foreground);
		font-weight: 600;
		box-shadow: 0 0 0 1px color-mix(in oklch, var(--foreground) 16%, transparent);
	}
	.mcp-seg.accent button[aria-checked='true'] {
		background: color-mix(in oklab, var(--primary) 20%, var(--card));
		box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--primary) 55%, transparent);
	}
	/* No pinned level: the model's default is the level that runs (checked), drawn
	   outlined rather than filled so it reads as Auto, not pinned. */
	.mcp-seg button.auto, .mcp-seg.accent button.auto[aria-checked='true'] {
		background: transparent;
		box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--primary) 40%, transparent);
		color: var(--foreground);
	}
	.mcp-seg[aria-busy='true'] button { cursor: wait; opacity: 0.6; }
	.mcp-help { display: flex; align-items: center; gap: 6px; margin: 9px 2px 0; font-size: 12.5px; color: var(--muted-foreground); }
	.mcp-note { margin: -8px 8px 18px; font-size: 12.5px; color: var(--muted-foreground); }

	/* Focus */
	.mcp-row:focus-visible, .mcp-seg button:focus-visible, .mcp-chip:focus-visible, .mcp-back:focus-visible {
		outline: 1px solid var(--ring);
		outline-offset: -1px;
	}
	.mcp-back:focus-visible, .mcp-chip:focus-visible { outline-offset: 2px; }

	/* Setup rows: the shared ContextPillBar selectors (sheet mode), drawn as
	   list rows. The labels are generated so the selectors stay the shared
	   components; their own aria-labels already name each one. Agent and
	   "Runs on" open their menus on their own pages (menuHost). */
	.mcp-setup { padding: 0; }
	.mcp-setup :global(.context-pill-bar.sheet-mode) { display: flex; flex-direction: column; gap: 0; margin: -1px 0 0; }
	.mcp-setup :global(.sheet-mode :is(.selector-wrapper, .runner-badge-wrap, .execution-mode-bar, .mode-bar-row, .branch-wt-row, .mode-selector, .branch-selector, .workspace-selector)) {
		display: flex;
		flex-direction: column;
		align-items: stretch;
		width: 100%;
		gap: 0;
		margin: 0;
		padding: 0;
	}
	.mcp-setup :global(.sheet-mode .runner-badge-wrap) { flex-direction: row; flex-wrap: wrap; align-items: center; }
	.mcp-setup :global(.sheet-mode .ctx-chip) {
		position: relative;
		display: flex;
		align-items: center;
		gap: 12px;
		width: 100%;
		height: auto;
		min-height: 48px;
		margin: 0;
		padding: 8px 14px;
		border: 0;
		border-top: 1px solid var(--border);
		border-radius: 0;
		background: transparent;
		color: var(--foreground);
		font-size: 15px;
		font-weight: 400;
		text-align: left;
		box-shadow: none;
	}
	/* A row with no glyph keeps the value column: 14px edge + 18px chevron slot + 12px gap. */
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:not(:has(> svg.lucide-lock))) { padding-right: 44px; }
	.mcp-setup :global(.sheet-mode button.ctx-chip:not(:disabled)) { cursor: pointer; }
	@media (hover: hover) {
		.mcp-setup :global(.sheet-mode button.ctx-chip:hover:not(:disabled)) { background: var(--hover-overlay); }
	}
	.mcp-setup :global(.sheet-mode button.ctx-chip:active:not(:disabled)) { background: var(--muted); }
	.mcp-setup :global(.sheet-mode .ctx-chip:focus-visible) { outline: 1px solid var(--ring); outline-offset: -1px; }
	/* A fixed row is focused from code only (a name under the composer was tapped): always ringed. */
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:focus) { outline: 1px solid var(--ring); outline-offset: -1px; }
	/* Icon tile · name · value · chevron */
	.mcp-setup :global(.sheet-mode .ctx-chip > svg:first-of-type) {
		order: 0;
		width: 18px;
		height: 18px;
		flex: none;
		color: var(--muted-foreground);
	}
	.mcp-setup :global(.sheet-mode .ctx-chip::before) {
		order: 1;
		flex: 1;
		min-width: 0;
		position: static;
		font-size: 15px;
		font-weight: 400;
		color: var(--foreground);
	}
	.mcp-setup :global(.sheet-mode .ctx-chip > :not(svg:first-of-type)) { order: 2; }
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-label) {
		flex: 0 1 auto;
		max-width: 52%;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 14.5px;
		font-weight: 400;
		color: var(--muted-foreground);
		text-align: right;
	}
	/* The one trailing slot, 18px wide: a chevron can change, a lock cannot. */
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-chev),
	.mcp-setup :global(.sheet-mode .ctx-chip > svg.lucide-chevron-down) {
		order: 3;
		flex: none;
		width: 18px;
		height: 18px;
		margin: 0;
		stroke-width: 2;
		color: var(--muted-foreground);
		opacity: 0.75;
	}
	.mcp-setup :global(.sheet-mode .ctx-chip > svg.lucide-lock) {
		order: 3;
		flex: none;
		width: 14px;
		height: 14px;
		margin: 0 2px;
		stroke-width: 2;
		color: var(--muted-foreground);
		opacity: 0.75;
	}
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-chev),
	.mcp-setup :global(.sheet-mode .ctx-chip > svg.lucide-chevron-down) { transform: rotate(-90deg); }
	/* A menu that opens in place under its row (workspace folders, branch) keeps the down chevron. */
	.mcp-setup :global(.sheet-mode :is(.workspace-selector .repo-chip, .branch-btn, .branch-trigger) :is(.ctx-chip-chev, svg.lucide-chevron-down)) { transform: none; }
	.mcp-setup :global(.sheet-mode .context-selector-btn::before) { content: 'Agent'; }
	.mcp-setup :global(.sheet-mode .ctx-chip.runner::before),
	.mcp-setup :global(.sheet-mode .mode-trigger::before),
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:not(.wt-indicator):has(.lucide-monitor)::before),
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:not(.wt-indicator):has(.lucide-monitor-off)::before) { content: 'Runs on'; }
	.mcp-setup :global(.sheet-mode .repo-chip::before) { content: 'Project'; }
	.mcp-setup :global(.sheet-mode .branch-btn::before),
	.mcp-setup :global(.sheet-mode .branch-trigger::before),
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:has(.branch-name)::before) { content: 'Branch'; }
	/* Worktree: the same icon column and label as its neighbours. On the right, a
	   new chat has the switch the other on/off rows use; an existing chat has a
	   static value and a lock. The label is real text: the checkbox takes its name
	   from it. */
	.mcp-setup :global(.sheet-mode :is(.wt-indicator, .wt-chip)::before) { content: none; }
	.mcp-setup :global(.sheet-mode :is(.wt-indicator, .wt-chip) .ctx-chip-label) {
		order: 1;
		flex: 1;
		max-width: none;
		font-size: 15px;
		color: var(--foreground);
		text-align: left;
	}
	.mcp-setup :global(.sheet-mode .wt-indicator .wt-value) {
		flex: none;
		font-size: 14.5px;
		color: var(--muted-foreground);
	}
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-cb) {
		order: 2;
		position: relative;
		width: 36px;
		height: 22px;
		border-radius: 999px;
		background: var(--switch-off); box-shadow: inset 0 0 0 1px var(--switch-off-edge);
		transition: background-color 0.2s;
	}
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-cb::after) {
		content: '';
		position: absolute;
		top: 2px;
		left: 2px;
		width: 18px;
		height: 18px;
		box-shadow: 0 0 0 0.5px var(--switch-thumb-edge), 0 1px 2px var(--switch-thumb-edge);
		border-radius: 50%;
		background: var(--switch-thumb);
		transition: transform 0.2s;
	}
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-cb.checked) { background: var(--switch-on); box-shadow: none; }
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-cb.checked::after) { transform: translateX(14px); }
	.mcp-setup :global(.sheet-mode .degraded::before) { content: 'Runs on'; }
	/* The Project row names the project; the Branch row shows the branch alone. */
	.mcp-setup :global(.sheet-mode .branch-btn .project-name),
	.mcp-setup :global(.sheet-mode .branch-btn .separator) { display: none; }
	.mcp-setup :global(.sheet-mode .ctx-chip.runner) { color: var(--foreground); }
	.mcp-setup :global(.sheet-mode .ctx-chip.runner.busy) { background: color-mix(in oklab, var(--warning) 12%, transparent); }
	.mcp-setup :global(.sheet-mode .ctx-chip.runner.busy .ctx-chip-label) { color: var(--warning); white-space: normal; text-align: right; }
	.mcp-setup :global(.sheet-mode .ctx-chip.degraded) { color: var(--warning); }
	.mcp-setup :global(.sheet-mode .ctx-chip.degraded .ctx-chip-label) { color: var(--warning); }
	.mcp-setup :global(.sheet-mode .runner-badge-wrap > .ctx-chip.runner) { flex: 1 1 0; width: auto; }
	/* A row with a line under its name ("Move to another worker" on Runs on,
	   "Fixed for this chat" on a fixed Branch or Worktree): the name and its
	   value on the first line, the line under both, so it is whole at any
	   width. The icon and the trailing chevron or lock span the two lines. */
	.mcp-setup :global(.sheet-mode .ctx-chip:has(> .ctx-chip-sub)) {
		display: grid;
		grid-template-columns: 18px minmax(0, 1fr) minmax(0, auto) 18px;
		grid-template-rows: auto auto;
		column-gap: 12px;
		row-gap: 1px;
		align-items: center;
	}
	.mcp-setup :global(.sheet-mode .ctx-chip:has(> .ctx-chip-sub) > svg:first-of-type) { grid-area: 1 / 1 / 3 / 2; }
	.mcp-setup :global(.sheet-mode .ctx-chip:has(> .ctx-chip-sub)::before),
	.mcp-setup :global(.sheet-mode .wt-indicator:has(> .ctx-chip-sub) > .ctx-chip-label) { grid-area: 1 / 2; align-self: end; line-height: 22px; }
	/* The rows stack here: a fixed Branch row is as tall as its two lines (the
	   shared rule sizes it for the desktop's side-by-side pair). */
	.mcp-setup :global(.sheet-mode .branch-wt-row > .ctx-chip.readonly) { flex: none; }
	.mcp-setup :global(.sheet-mode .ctx-chip > .ctx-chip-sub) {
		grid-area: 2 / 2 / 3 / 4;
		align-self: start;
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 12.5px;
		line-height: 16px;
		color: var(--muted-foreground);
		text-align: left;
	}
	.mcp-setup :global(.sheet-mode .ctx-chip:has(> .ctx-chip-sub):not(.wt-indicator) > .ctx-chip-label),
	.mcp-setup :global(.sheet-mode .wt-indicator:has(> .ctx-chip-sub) > .wt-value) { grid-area: 1 / 3; align-self: end; max-width: 40vw; line-height: 22px; }
	.mcp-setup :global(.sheet-mode .ctx-chip:has(> .ctx-chip-sub) > :is(svg.lucide-chevron-down, svg.lucide-lock)) { grid-area: 1 / 4 / 3 / 5; justify-self: center; }
	.mcp-setup :global(.sheet-mode .queued-cancel) { width: 44px; height: 44px; margin: 0 8px 0 0; border-radius: 50%; }
	/* A selector that still opens in place (project, branch) drops below its row. */
	.mcp-setup :global(.sheet-mode :is(.branch-dropdown, .selector-dropdown, .wf-menu)) { margin: 0 10px 10px; }

	/* Pages hosting a selector's own menu (Agent, "Runs on") as a full list. */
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
		overflow: hidden;
		border: 1px solid var(--border);
		border-radius: var(--mcp-row-radius);
		background: var(--card);
		box-shadow: none;
		animation: none;
		--selector-scroll-height: none;
	}
	.mcp-page .mcp-host :global(:is(.menu-item, .runner-item)) {
		display: flex;
		align-items: center;
		gap: 12px;
		width: 100%;
		min-height: 52px;
		margin: 0;
		padding: 10px 14px;
		border-radius: 0;
		font-size: 15px;
	}
	.mcp-page .mcp-host :global(:is(.menu-item, .runner-item) + :is(.menu-item, .runner-item, span[hidden] + .runner-item)),
	.mcp-page .mcp-host :global(span[hidden] + .runner-item) { border-top: 1px solid var(--border); }
	.mcp-page .mcp-host :global(.menu-item.selected), .mcp-page .mcp-host :global(.runner-item.checked) { background: transparent; color: var(--foreground); font-weight: 600; }
	.mcp-page .mcp-host :global(.menu-item .check-icon), .mcp-page .mcp-host :global(.worker-row-check) { width: 20px; height: 20px; color: var(--primary); }
	.mcp-page .mcp-host :global(.menu-divider) { height: 0; margin: 0; border-top: 1px solid var(--border); }
	.mcp-page .mcp-host :global(.menu-item .item-desc) { font-size: 12.5px; font-weight: 400; margin-top: 1px; }
	.mcp-page .mcp-host :global(.panel-label) { padding: 10px 14px 4px; }
	/* A worker that cannot take the chat keeps its greyed name and says why in its tag. */
	.mcp-page .mcp-host :global(.worker-row-note) { font-size: 11.5px; padding: 3px 8px; border-radius: 999px; }
	.mcp-page .mcp-host :global(:is(.runner-busy, .runner-error, .runner-loading)) { padding: 12px 14px; font-size: 13.5px; }
	.mcp-page .mcp-host :global(.runner-item.primary) { color: var(--primary); }
	.mcp-page .mcp-host :global(.runner-item.danger) { color: var(--destructive); }

	/* ── Sheet heights ───────────────────────────────────────────────────
	   Each sheet is as tall as its content, up to 85% of the screen (`fit`):
	   the page in view gives the sheet its height. The Model sheet is the
	   exception: full height, so it does not change height during a search. */
	.mcp.fit { top: auto; max-height: min(85dvh, calc(var(--app-viewport-height, 100dvh) - env(safe-area-inset-top, 0px) - 56px)); }
	.mcp.fit .mcp-pages { display: flex; flex: 0 1 auto; }
	.mcp.fit .mcp-page.active { position: relative; inset: auto; flex: 1 1 auto; min-width: 0; min-height: 0; }
	.mcp-page > .mcp-scroll { padding-bottom: calc(16px + env(safe-area-inset-bottom, 0px)); }

	/* ── Model ───────────────────────────────────────────────────────────
	   Everything under the title scrolls as one: how the model in use runs,
	   then the shared picker at its full height. Only the search row holds. */
	.mcp-model-name { display: flex; align-items: center; gap: 6px; padding-top: 2px; }
	.mcp-model-name .glyph { display: grid; place-items: center; flex: none; }
	.mcp-group[data-model-settings] { margin-bottom: 12px; }
	/* Never shorter than the sheet's body: a tap on the search box can always
	   bring it to the top, with one result as with thirty. */
	.mcp-model { display: flex; align-items: flex-start; min-height: 100%; --mpp-width: 100%; --mpp-height: none; }
	.mcp-model :global(.mpp) { flex: 1; min-width: 0; }
	.mcp-ic.glyph { color: var(--foreground); }
	/* A stacked row whose only content is a full-width switch row. */
	.mcp-stack.flush { padding: 0; }
	.mcp-help.in-row { margin: -2px 14px 12px 44px; }
	.mcp-row.static { cursor: default; }

	/* ── Permissions ─────────────────────────────────────────────────────
	   A list of modes, each with its one line; the check marks the mode in
	   use. Away mode stands apart: the one control here that stays. */
	.mcp-lbl.wrap > span, .mcp-lbl.wrap small { white-space: normal; overflow: visible; }
	.mcp-access .mcp-row { min-height: 60px; }
	.mcp-access .mcp-row.danger .mcp-lbl > span, .mcp-access .mcp-row.danger .mcp-ic { color: var(--destructive); }
	.mcp-access .mcp-row[aria-checked='true'] .mcp-lbl > span { font-weight: 600; }
	.mcp-scroll :global(.mcp-check) { color: var(--primary); opacity: 1; }
	.mcp-access[aria-busy='true'] .mcp-row { cursor: wait; opacity: 0.6; }
	.mcp-note.access-help { display: flex; align-items: center; gap: 6px; }
	.mcp-apart { margin-top: 4px; }

	/* ── Context and usage: the shared details on a card ─────────────────── */
	.mcp-usage { padding: 14px; border: 1px solid var(--border); border-radius: var(--mcp-row-radius); background: var(--card); }

	:global(.mcc-spin) { animation: mcc-spin 0.9s linear infinite; }
	@keyframes mcc-spin { to { transform: rotate(360deg); } }

	@media (prefers-reduced-motion: reduce) {
		.mcp, .mcp.shown, .mcp-scrim, .qcell,
		.mcp-grab, .mcp-back, .mcp-page, .mcp-page:not(.active):not(.under),
		.mcp-row, .mcp-sw, .mcp-sw::after, .mcp-seg button { transition: none; }
		:global(.mcc-spin) { animation-duration: 2.4s; }
	}
</style>
