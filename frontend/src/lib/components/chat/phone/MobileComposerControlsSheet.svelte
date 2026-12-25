<script lang="ts">
	/**
	 * The phone's chat controls (docs/specs/phone-chat-controls.md): one sheet,
	 * Setup, in the shape of every phone submenu (ui/PhoneMenu.svelte).
	 *
	 * On opening it shows the model's name, large (a tap opens the picker), its
	 * effort bar and one row of permission words. More has the rest: agent,
	 * worker, project, branch, context window, speed, Away and usage. Usage
	 * comes out of More once the context is 80% full.
	 *
	 * Model, Usage, Agent, "Runs on" and Project are pages of the sheet; the last
	 * three host the shared selector's own menu (menuHost). Asked for by name
	 * (`sheet`, `setupRow`), a page opens on its own and closes to the composer.
	 * Tasks (RunningTasksList) is such a page only. A pick on a page goes back one
	 * step; one on the first page stays. Bypass asks once more before it is on.
	 * Prompts never render here: they dock above the composer (MobilePromptDock).
	 *
	 * ControlsDock (shared $lib) computes every value and owns the open state;
	 * this component only renders and reports intent.
	 */
	import { tick, untrack } from 'svelte';
	import { obscuresTranscript } from '$lib/components/chat/transcript-reading-area';
	import { appHistory, holdEntry, registerOverlayKeys } from '$lib/navigation/app-history.svelte';
	import { page } from '$app/state';
	import {
		ChevronDown, ChevronLeft, FilePen, Hand, LoaderCircle, Lock,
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
	import PhoneMenu from '$lib/components/ui/PhoneMenu.svelte';
	import { growsWithContent, provideSheetLayers } from '$lib/components/ui/sheet-layers';
	import '$lib/components/ui/phone-sheet.css';
	import { formatContextTokens, getModelContextControl } from '$lib/constants/model-context';
	import type { PickerGroup } from '$lib/constants/model-picker';
	import type { ComposerSetupRow, ComposerSheetProps as Props } from '$lib/components/chat/composer-shell';
	import { fastAppliesNotice, speedAppliesNotice } from '$lib/utils/fast-outcome';
	import SpeedLabel from '$lib/components/chat/SpeedLabel.svelte';
	import { SPEED_NAMES, SPEED_OPTIONS, pickedSpeed, shownSpeed, ultrafastCost } from '$lib/components/chat/speed-tier';
	import EffortBar from '../EffortBar.svelte';
	import { segmentThumb } from '$lib/components/ui/segment-thumb';
	import { UNKNOWN_EFFORT, effortLevelLabel } from '$lib/constants/model-effort';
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

	type Page = 'main' | 'model' | 'usage' | 'agent' | 'runner' | 'project' | 'tasks';
	/** What the sheet was asked for: a page of its own, or Setup. */
	let kind = $state<ComposerSheetKind>('setup');
	/** The context-line name that opened the sheet, so closing returns focus to it. */
	let openedFromRow: ComposerSetupRow | null = null;
	const KIND_PAGE: Partial<Record<ComposerSheetKind, Page>> = { model: 'model', usage: 'usage', tasks: 'tasks' };
	/** The control on the composer that opens each sheet: focus returns there. */
	const KIND_OPENER: Record<ComposerSheetKind, string> = {
		model: '.mobile-composer-controls [data-cell="model"]',
		permissions: '.mobile-composer-controls [data-cell="access"]',
		usage: '.mobile-composer-controls [data-cell="usage"] .usage-indicator',
		setup: '[data-controls-trigger]',
		tasks: '[data-tasks-trigger]'
	};
	/**
	 * A saved chat's "Runs on" row opens the shared Move menu (#645): its page
	 * says so. A new chat's row picks where the chat will run.
	 */
	const PAGE_TITLE = $derived<Record<Exclude<Page, 'tasks'>, string>>({
		main: 'Setup',
		model: 'Model',
		usage: 'Usage',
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
	const effortLocked = $derived(modelLocked || !effortKnown || effortOptions.length === 0);
	/** The level the model chip reads out; only said while there is a level to choose. */
	const effortLabel = $derived(effortLevelLabel(effortOptions, effortValue, effortDefaultValue));
	/** The model chip's effort word: the level that runs. */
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
	/** The chosen model's own name: Setup's large line. */
	const chosenModelLabel = $derived(modelOptions.find((o) => o.value === modelValue)?.label ?? modelLabel);
	/** Rerouted, with effort levels from the model that answered: the row names it. */
	const effortFor = $derived(modelNotice && modelLabel !== chosenModelLabel ? modelLabel : null);
	/** The model's adjustable context window, as its row reads it out. */
	const contextControl = $derived(!modelLocked && contextChoice ? getModelContextControl(modelValue) : null);
	const contextValue = $derived(
		!contextControl ? '' : contextChoice === '1m' ? contextControl.extendedLabel : formatContextTokens(contextStandardTokens ?? contextControl.standardTokens)
	);
	/** Measured by the sheet's own copy of the usage bar, whatever the composer shows. */
	let contextFull = $state(0);
	let contextOver = $state(false);
	let contextUsed = $state<string | null>(null);
	const usageValue = $derived(contextUsed ?? (contextOver ? 'Over the limit' : `${contextFull}% full`));
	/** Nearly full is worth a line of its own before More. */
	const usageUrgent = $derived(contextUsed === null && (contextOver || contextFull >= 80));
	/** Away can be changed here, or is on for every chat. A new chat has nothing to set yet. */
	const awayListed = $derived(awayShown && (awayGlobal || awayAvailable));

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
		void [modelLabel, effortChip, shownAccess, labelSpeed, awayOn, usagePercent, usageOverLimit, usageUnknownUsed, permissionUpdating, permissionPending, modelLocked, accessShown];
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
	let modelBody = $state<HTMLElement | null>(null);
	/** "More" is open on the first page. */
	let moreOpen = $state(false);
	const layers = provideSheetLayers();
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
	const pageTitle = $derived(pageName === 'tasks' ? tasksTitle : PAGE_TITLE[pageName]);
	/** The model list is full height so it does not resize while searching; the others fit their content. */
	const tall = $derived(pageName === 'model');
	/** Opened with no list behind it. The agent, worker and project pages show menus Setup's own rows own, so those rows stay. */
	const standsAlone = $derived(direct && (pageName === 'model' || pageName === 'usage' || pageName === 'tasks'));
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
		moreOpen = false;
		bypassAsked = false;
		accessPicked = false;
	}

	/** Start on what was asked for: a page on its own, with no list behind it, or Setup. */
	function startOn(next: ComposerSheetKind) {
		kind = next;
		const own = next === 'model' && modelLocked ? undefined : KIND_PAGE[next];
		setPage(own ?? 'main');
		direct = !!own;
		opener = null;
	}

	/** Open one sheet from the quick bar. */
	function openSheet(next: ComposerSheetKind) {
		// The bar picks its own sheet: a pending reset must not undo it.
		resetPending = false;
		startOn(next);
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
		const next = open && pageName === 'usage';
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

	/** What is open in place on the first page (More, the Bypass question) closes before the sheet. */
	const closesInPlace = () => pageName === 'main' && layers.closeTop();

	/** Escape: a page opened on its own closes the sheet. */
	function back() {
		if (closesInPlace()) return;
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
		moreOpen = true;
		await tick();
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

	function pushPanelEntry() {
		historyEntry = true;
		void appHistory.push((current) => ({ ...current, mobileControls: true }), undefined, { cover: true }).then((ok) => {
			// Router not ready (tests): Back just won't close the panel.
			if (!ok) historyEntry = false;
		});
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
				if (setupRow) startOn('setup');
				else if (sheet) startOn(sheet);
				openedFromRow = setupRow;
				clearGhosts();
				rendered = true;
				void focusPanel();
				if (!historyEntry) {
					releaseHold?.();
					releaseHold = holdEntry(leaveForNavigation);
					pushPanelEntry();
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
				// Back closed something inside: the sheet stands on a new entry.
				if (closesInPlace()) pushPanelEntry();
				else closePanel();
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

	/** An effort pick stays on the sheet: the bar itself shows the level. */
	function pickEffort(value: string) {
		if (value !== (effortOptions.find((o) => o.value === effortValue)?.value ?? effortDefaultValue)) onEffortSelect(value);
	}

	/** Bypass runs everything unasked, so its word only asks: the button under it turns it on. A double tap on the word must not. */
	let bypassAsked = $state(false);
	/** A mode was picked while the sheet is open: its one line says what it does. */
	let accessPicked = $state(false);
	$effect(() => {
		if (!bypassAsked) return;
		return untrack(() => layers.add(() => (bypassAsked = false)));
	});
	const accessLine = $derived(
		bypassAsked || accessValue === BYPASS || accessPicked ? (ACCESS_LINE[bypassAsked ? BYPASS : accessValue] ?? '') : ''
	);

	function pickAccess(value: string, confirmed = false) {
		if (permissionUpdating) return;
		if (value === BYPASS && accessValue !== BYPASS && !confirmed) {
			bypassAsked = true;
			// The button grows in under the finger: a double tap must not press it.
			shieldTaps();
			return;
		}
		bypassAsked = false;
		accessPicked = true;
		if (value !== accessValue) onPermissionSelect(value);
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

	/** A picked model is one step done: back to Setup, or out when the list was all there was. */
	function pickModel(value: string) {
		onModelSelect(value);
		if (direct) closePanel();
		else backToMain();
	}

	/** The context window is set at the end of the model list. */
	async function openContextWindow(from: HTMLElement) {
		goTo('model', from);
		await tick();
		const control = modelBody?.querySelector<HTMLElement>('[data-model-context-control]');
		if (modelBody && control) modelBody.scrollTop += control.getBoundingClientRect().top - modelBody.getBoundingClientRect().top - 16;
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
			{#if effortChip}<span class="qeffort" data-effort-level aria-hidden="true"><span class="qdot">·</span>{effortChip}</span>{/if}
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

{#snippet switchRow(name: string, label: string, on: boolean, busy: boolean, toggle: () => void)}
	<button type="button" class="phone-sheet-row" role="switch" aria-label={label} aria-checked={on} aria-busy={busy || undefined} disabled={busy} onclick={toggle}>
		<span class="grow">{name}</span><span class="ctl-switch" aria-hidden="true"></span>
	</button>
{/snippet}
{#snippet usageRow()}
	<button type="button" class="phone-sheet-row" class:mcp-urgent={usageUrgent} data-row="usage" onclick={(e) => goTo('usage', e.currentTarget)}>Usage<span class="value">{usageValue}</span></button>
{/snippet}

<!-- The sheet, portaled to <body>. -->
<div class="mcp-portal" use:portal data-composer-owned-overlay="true" data-no-drawer-swipe>
	<!-- Measures this chat's context in every chat, sheet open or not. -->
	<div hidden><ContextUsageBar bind:percent={contextFull} bind:overLimit={contextOver} bind:unknownWindowUsed={contextUsed} /></div>
	{#if panelVisible || rendered}
		<!-- svelte-ignore a11y_click_events_have_key_events -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<div class="mcp-scrim" class:live={panelVisible} class:dragging={dragOffset !== null} style:opacity={scrimOpacity} onclick={closePanel}></div>
	{/if}
	<div
		id={panelId}
		bind:this={panelRef}
		use:obscuresTranscript={panelVisible || rendered}
		use:growsWithContent
		class="mcp"
		class:dragging={dragOffset !== null}
		class:shown={panelVisible}
		class:tall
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
		<header class="phone-sheet-head mcp-head" onpointerdown={startHeadDrag}>
			<span class="phone-sheet-grab" aria-hidden="true"></span>
			<div class="phone-sheet-bar">
				{#if onSubPage && !direct}
					<button bind:this={backRef} type="button" class="phone-sheet-btn back" aria-label="Back to Setup" onclick={() => backToMain()}><ChevronLeft size={20} strokeWidth={1.8} aria-hidden="true" /></button>
				{/if}
				<div class="phone-sheet-titles"><h2 class="phone-sheet-title" aria-live="polite">{pageTitle}</h2></div>
				<button bind:this={closeRef} type="button" class="phone-sheet-btn close" aria-label="Close" onclick={closePanel}><X size={20} strokeWidth={1.8} aria-hidden="true" /></button>
			</div>
		</header>

		<div class="mcp-pages">
			<!-- ═══ Setup ═══ -->
			<section class="mcp-page" data-page="main" class:active={!onSubPage} class:under={onSubPage} inert={onSubPage} aria-label={PAGE_TITLE.main}>
				<div class="mcp-scroll phone-sheet-body" bind:this={bodyRef}>
					{#if (rendered || panelVisible) && !standsAlone}
						<PhoneMenu label="Setup" bind:moreOpen>
							{#snippet lead()}
								{#if modelLocked}
									<p class="phone-menu-lead" data-row="model-locked">{modelLabel}</p>
									<p class="phone-menu-note" data-testid="model-locked-note">The model is locked for this chat.</p>
								{:else}
									<button type="button" class="phone-menu-lead" data-model-in-use aria-label={`Model: ${chosenModelLabel}`} onclick={(e) => goTo('model', e.currentTarget)}>{chosenModelLabel}</button>
								{/if}
							{/snippet}
							{#if !effortLocked}
								<div class="mcp-effort" data-row="effort">
									{#if effortFor}<p class="phone-menu-note">Effort for {effortFor}</p>{/if}
									<!-- Moving only shows a level: letting go picks it. -->
									<EffortBar options={effortOptions} value={effortValue} defaultValue={effortDefaultValue} deferred onSelect={pickEffort} />
								</div>
							{:else if !effortKnown && !modelLocked && effortValue}
								<!-- A level pinned before the model's levels are known still runs: say it. -->
								<p class="phone-menu-note" data-row="effort" data-effort-pinned={effortValue}>Effort: {effortValue}</p>
							{/if}
							{#if accessShown}
								<div class="mcp-access">
									<!-- svelte-ignore a11y_no_static_element_interactions, a11y_interactive_supports_focus -->
									<div class="mcp-seg" class:danger={accessValue === BYPASS} role="radiogroup" aria-label="Permission" aria-busy={permissionUpdating || permissionPending || undefined}
										style:--n={permissionOptions.length} onkeydown={roveFocus} use:segmentThumb>
										{#each permissionOptions as option (option.value)}
											<button type="button" role="radio" class:asked={bypassAsked && option.value === BYPASS}
												aria-checked={option.value === accessValue} aria-label={ACCESS_LABEL[option.value] ?? option.label}
												title={ACCESS_LINE[option.value] ?? option.description} aria-describedby={`${uid}-access-${option.value}`}
												disabled={permissionUpdating || permissionPending} onclick={() => pickAccess(option.value)}>{ACCESS_SHORT[option.value] ?? option.label}</button>
										{/each}
									</div>
									{#each permissionOptions as option (option.value)}<span id={`${uid}-access-${option.value}`} hidden>{ACCESS_LINE[option.value] ?? option.description ?? ''}</span>{/each}
									{#if accessLine}<p class="mcp-access-line" class:danger={bypassAsked || accessValue === BYPASS} role="status">{accessLine}</p>{/if}
									{#if bypassAsked}<button type="button" class="phone-sheet-action danger" onclick={(e) => { if (e.detail < 2) pickAccess(BYPASS, true); }}>Turn on Bypass</button>{/if}
								</div>
							{/if}
							{#if usageUrgent}{@render usageRow()}{/if}
							{#snippet more()}
								{#if showSetup && rendered}
									<section class="mcp-setup" aria-label={newChat ? 'New chat' : 'Where it runs'}><ContextPillBar sheetMode {menuHosts} /></section>
								{/if}
								{#if contextControl}
									<button type="button" class="phone-sheet-row" data-row="context-window" onclick={(e) => void openContextWindow(e.currentTarget)}>Context window<span class="value">{contextValue}</span></button>
								{/if}
								{#if speedPickerShown}
									<div class="mcp-speed" data-row="speed">
										<!-- While the chat's own value loads, no tier is checked. -->
										<!-- svelte-ignore a11y_no_static_element_interactions, a11y_interactive_supports_focus -->
										<div class="mcp-seg" role="radiogroup" aria-label="Speed" aria-busy={fastPending || undefined} style:--n={SPEED_OPTIONS.length} onkeydown={roveFocus} use:segmentThumb>
											{#each SPEED_OPTIONS as option (option.value)}
												<button type="button" role="radio" aria-checked={!fastPending && sheetSpeed === option.value}
													disabled={fastPending} title={option.title} data-speed={option.value}
													onclick={() => { if (!fastPending && option.value !== sheetSpeed) onSelectSpeed?.(option.value); }}>{option.label}</button>
											{/each}
										</div>
										<p class="mcp-access-line" data-testid="ultrafast-cost">{ultrafastCost(ultrafastBilling, true)}</p>
										{#if fastWaitsForNextMessage}<p class="mcp-access-line" data-testid="fast-applies-notice" role="status">{speedAppliesNotice(sheetSpeed)}</p>{/if}
									</div>
								{:else if fastShown}
									{@render switchRow('Fast, costs more', fastPending ? 'Fast mode: loading' : 'Fast mode', !fastPending && fastEnabled, fastPending, () => onToggleFast?.())}
									{#if fastWaitsForNextMessage}<p class="phone-menu-note" data-testid="fast-applies-notice" role="status">{fastAppliesNotice(fastEnabled)}</p>{/if}
								{/if}
								{#if awayListed}
									{#if awayGlobal}
										<button type="button" class="phone-sheet-row" role="switch" aria-label="Away mode, on for all chats" aria-checked="true" aria-disabled="true">Away<span class="value">On for all chats</span></button>
									{:else}
										{@render switchRow('Away', 'Away mode', awayChecked, awayBusy, toggleAway)}
										{#if awayChecked}<p class="phone-menu-note">Answers questions for you. Approval requests are declined.</p>{/if}
									{/if}
								{/if}
								{#if !usageUrgent}{@render usageRow()}{/if}
								{#if effortLocked && !effortKnown && !modelLocked && !effortValue}<p class="phone-menu-note" data-row="effort">{UNKNOWN_EFFORT}</p>{/if}
							{/snippet}
						</PhoneMenu>
					{/if}
				</div>
			</section>

			<!-- ═══ Pages: slide in from the right ═══ -->
			<section class="mcp-page" data-page="model" class:active={pageName === 'model'} inert={pageName !== 'model'} aria-label="Model">
				<div class="mcp-scroll phone-sheet-body" bind:this={modelBody}>
					{#if mounted('model') && !modelLocked}
						<div class="mcp-model">
							<ModelPickerPanel
								sheet
								scrollRoot={modelBody}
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

			<section class="mcp-page" data-page="usage" class:active={pageName === 'usage'} inert={pageName !== 'usage'} aria-label="Usage">
				<div class="mcp-scroll phone-sheet-body">
					{#if mounted('usage')}<ContextUsageBar inline />{/if}
				</div>
			</section>

			<section class="mcp-page" data-page="agent" class:active={pageName === 'agent'} inert={pageName !== 'agent'} aria-label="Agent">
				<div class="mcp-scroll phone-sheet-body">
					<div class="mcp-host agent-host" bind:this={agentHost}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="runner" class:active={pageName === 'runner'} inert={pageName !== 'runner'} aria-label={PAGE_TITLE.runner}>
				<div class="mcp-scroll phone-sheet-body">
					<div class="mcp-host runner-host" bind:this={runnerHost}></div>
				</div>
			</section>

			<section class="mcp-page" data-page="project" class:active={pageName === 'project'} inert={pageName !== 'project'} aria-label="Project">
				<div class="mcp-scroll phone-sheet-body">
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

	/* The page in view gives the sheet its height; the others wait to the right,
	   and Setup shifts left under a page. `clip`, not only `hidden`: a hidden box
	   can still be scrolled by script, and focusing a control on a page that is
	   still sliding in would push every page sideways. */
	.mcp-pages { position: relative; display: flex; flex: 1 1 auto; min-height: 0; overflow: hidden; overflow: clip; }
	.mcp-page {
		position: absolute;
		inset: 0;
		display: flex;
		flex-direction: column;
		background: var(--popover);
		transform: translateX(100%);
		transition: transform var(--dur-move) var(--spring-move), opacity var(--dur-move) ease;
	}
	.mcp-page.active { position: relative; inset: auto; flex: 1 1 auto; min-width: 0; min-height: 0; transform: none; }
	.mcp-page.under { transform: translateX(-24%); opacity: 0; }
	.mcp-page:not(.active):not(.under) { visibility: hidden; transition: transform var(--dur-move) var(--spring-move), visibility 0s linear 0.32s; }

	/* ── Setup ─────────────────────────────────────────────────────────── */
	.mcp-effort { --slider-height: 32px; padding: 2px 0 22px; }
	.mcp-access { padding-bottom: 12px; }
	.mcp-speed { padding: 8px 0 12px; }
	.mcp-seg {
		display: grid;
		grid-template-columns: repeat(var(--n, 4), minmax(0, 1fr));
		padding: 2px;
		border-radius: 8px;
		background: var(--ctl-track);
		box-shadow: inset 0 0 0 1px var(--ctl-edge-soft);
	}
	.mcp-seg button {
		position: relative;
		min-width: 0;
		min-height: 44px;
		padding: 4px 2px;
		overflow: hidden;
		border: 0;
		border-radius: 6px;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 15px;
		text-overflow: ellipsis;
		white-space: nowrap;
		cursor: pointer;
		-webkit-tap-highlight-color: transparent;
		transition: color 0.15s;
	}
	.mcp-seg button[aria-checked='true'] { background: var(--segment-selected); color: var(--foreground); font-weight: 600; }
	.mcp-seg button.asked, .mcp-seg.danger button[aria-checked='true'] { color: var(--destructive); }
	.mcp-seg[aria-busy='true'] button { cursor: wait; opacity: 0.6; }
	.mcp-seg button:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.mcp-access-line { margin: 0; padding: 12px 0 4px; font-size: 15px; line-height: 21px; color: var(--muted-foreground); }
	.mcp-access-line.danger { color: var(--destructive); }
	.mcp-access .phone-sheet-action { margin-top: 10px; }
	.mcp-urgent .value { color: var(--warning); }

	/* The shared ContextPillBar selectors (sheet mode), drawn as plain rows: a
	   name and its value. The names are generated so the selectors stay the
	   shared components; their own aria-labels already name each one. */
	.mcp-setup :global(.context-pill-bar.sheet-mode) { display: flex; flex-direction: column; gap: 0; margin: 0; }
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
		gap: 16px;
		width: 100%;
		height: auto;
		min-height: 52px;
		margin: 0;
		padding: 8px 0;
		border: 0;
		border-radius: 0;
		background: transparent;
		color: var(--foreground);
		font-size: 17px;
		font-weight: 400;
		text-align: left;
		box-shadow: none;
	}
	.mcp-setup :global(.sheet-mode button.ctx-chip:not(:disabled)) { cursor: pointer; }
	.mcp-setup :global(.sheet-mode button.ctx-chip:active:not(:disabled)) { opacity: 0.45; }
	.mcp-setup :global(.sheet-mode .ctx-chip:focus-visible) { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 10px; }
	/* A fixed row is focused from code only (a name under the composer was tapped): always ringed. */
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:focus) { outline: 2px solid var(--ring); outline-offset: 2px; border-radius: 10px; }
	/* No icon, chevron or lock: the words say it. */
	.mcp-setup :global(.sheet-mode .ctx-chip > svg),
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-chev) { display: none; }
	.mcp-setup :global(.sheet-mode .ctx-chip::before) { flex: 1; min-width: 0; position: static; font-size: 17px; font-weight: 400; color: var(--foreground); }
	.mcp-setup :global(.sheet-mode .ctx-chip .ctx-chip-label),
	.mcp-setup :global(.sheet-mode .wt-indicator .wt-value) {
		flex: 0 1 auto;
		max-width: 62%;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 15px;
		font-weight: 400;
		color: var(--muted-foreground);
		text-align: right;
	}
	.mcp-setup :global(.sheet-mode .context-selector-btn::before) { content: 'Agent'; }
	.mcp-setup :global(.sheet-mode .ctx-chip.runner::before),
	.mcp-setup :global(.sheet-mode .mode-trigger::before),
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:not(.wt-indicator):has(.lucide-monitor)::before),
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:not(.wt-indicator):has(.lucide-monitor-off)::before),
	.mcp-setup :global(.sheet-mode .degraded::before) { content: 'Runs on'; }
	.mcp-setup :global(.sheet-mode .repo-chip::before) { content: 'Project'; }
	.mcp-setup :global(.sheet-mode .branch-btn::before),
	.mcp-setup :global(.sheet-mode .branch-trigger::before),
	.mcp-setup :global(.sheet-mode .ctx-chip.readonly:has(.branch-name)::before) { content: 'Branch'; }
	/* Worktree's label is real text: the checkbox takes its name from it. */
	.mcp-setup :global(.sheet-mode :is(.wt-indicator, .wt-chip)::before) { content: none; }
	.mcp-setup :global(.sheet-mode :is(.wt-indicator, .wt-chip) .ctx-chip-label) { flex: 1; max-width: none; font-size: 17px; color: var(--foreground); text-align: left; }
	/* The Project row names the project; the Branch row shows the branch alone. */
	.mcp-setup :global(.sheet-mode .branch-btn .project-name),
	.mcp-setup :global(.sheet-mode .branch-btn .separator) { display: none; }
	.mcp-setup :global(.sheet-mode .ctx-chip:is(.runner.busy, .degraded) .ctx-chip-label) { color: var(--warning); }
	.mcp-setup :global(.sheet-mode .runner-badge-wrap > .ctx-chip.runner) { flex: 1 1 0; width: auto; }
	.mcp-setup :global(.sheet-mode .branch-wt-row > .ctx-chip.readonly) { flex: none; }
	/* "Fixed for this chat", "Move to another worker": heard, not shown. */
	.mcp-setup :global(.sheet-mode .ctx-chip > .ctx-chip-sub) { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
	.mcp-setup :global(.sheet-mode .queued-cancel) { width: 44px; height: 44px; margin: 0 -12px 0 0; border-radius: 50%; }
	/* A selector that still opens in place (project, branch) drops below its row. */
	.mcp-setup :global(.sheet-mode :is(.branch-dropdown, .selector-dropdown, .wf-menu)) { margin: 0 0 10px; }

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
	.mcp-page .mcp-host :global(.worker-row-note) { padding: 0; background: transparent; font-size: 15px; }
	.mcp-page .mcp-host :global(:is(.runner-busy, .runner-error, .runner-loading)) { padding: 12px 0; font-size: 15px; }
	.mcp-page .mcp-host :global(.runner-item.primary) { color: var(--primary); }
	.mcp-page .mcp-host :global(.runner-item.danger) { color: var(--destructive); }

	/* ── Model ─────────────────────────────────────────────────────────── */
	/* Never shorter than the sheet's body: a tap on the search box can always
	   bring it to the top, with one result as with thirty. */
	.mcp-model { display: flex; align-items: flex-start; min-height: 100%; --mpp-width: 100%; --mpp-height: none; }
	.mcp-model :global(.mpp) { flex: 1; min-width: 0; }

	:global(.mcc-spin) { animation: mcc-spin 0.9s linear infinite; }
	@keyframes mcc-spin { to { transform: rotate(360deg); } }

	@media (prefers-reduced-motion: reduce) {
		.mcp, .mcp.shown, .mcp-scrim, .qcell, .mcp-page, .mcp-page:not(.active):not(.under), .mcp-seg button { transition: none; }
		:global(.mcc-spin) { animation-duration: 2.4s; }
	}
</style>
