<script lang="ts">
	/**
	 * RunningTasksList — the chat's running background work in one list (#1816).
	 *
	 * Agents (subagents, swarms and chats this one started), Shell tasks and
	 * Watches, grouped. A swarm is ONE row that expands to its member tasks, each
	 * with its own state, transcript and stop, plus a stop for the whole swarm.
	 * Agent rows open the subagent's chat; a started chat's row opens that chat
	 * and its Stop interrupts it.
	 *
	 * variant="inline" sits under the last reply: a collapsible grouped list
	 * (capped height past a handful of rows, with "Show all" for search and
	 * filters) under one plain rule, so it never reads as a row of the live work
	 * above it. With no turn on screen to carry it, the turn's status line
	 * (`lead`) sits above the rule, in room the list keeps for it.
	 * The phone shows the same row, with larger tap targets; its full list is
	 * also behind the Tasks button under the composer.
	 *
	 * variant="sheet" is the full list as a modal: a full-height page on a phone
	 * (swipe a row left to stop it), a centred panel on desktop. A sticky head
	 * carries search, All / Agents / Shell chips and Stop all with a confirm
	 * that names how many it stops. `onClose` is called by Back, Escape and the
	 * scrim; the caller unmounts it.
	 *
	 * variant="page" is the sheet's content alone (search, filters, Stop all
	 * and the list) for a host that draws its own page chrome: the phone's
	 * composer sheet shows it as its "Running tasks" page. The host owns
	 * the title, Back and Escape.
	 *
	 * Watches (#371 step 3): a chat lists the watches it created, so the
	 * agent's duties show only in the agent's conversation. A watch whose
	 * creating chat was deleted (or cannot be confirmed, or is not named) is
	 * listed in every chat instead, with "Open the chat it reports to", so it
	 * can always be paused or stopped (running-tasks.ts `listedInChat`,
	 * stores/watch-chats.ts). Each row: what it watches, when it last fired and
	 * its cost, with Pause / Resume and Stop (terminal, so it confirms). Stop
	 * all never stops a watch. Each names the worker it runs on (#565) and can
	 * Move to another; the Watches head says where new watches run and changes
	 * it, so a chat without watches of its own has no such head. A
	 * move shows pending, unconfirmed, refused and fenced states as they are:
	 * only the server's answer makes it "Moved". A row whose worker is offline
	 * is the synced copy, not the watch itself, so its controls wait.
	 *
	 * Reads the session store's activeTasks, the swarms store and the watches
	 * store; it keeps no
	 * copy of either. Whether the inline list is collapsed is an account
	 * preference (runningTasksOpen), the same in every chat. The only local
	 * state is UI: filter, search, which swarms are open, stops in flight, and
	 * rows the user stopped here (so they read "Stopped" and name the worker
	 * until the list closes).
	 */
	import StateIcon from '$lib/components/ui/StateIcon.svelte';
	import { workState } from '$lib/utils/work-state';
	import { getContext, onDestroy, tick, untrack, type Snippet } from 'svelte';
	import { readable } from 'svelte/store';
	import { TRANSCRIPT_ACTIONS, type TranscriptActions } from './TranscriptHydrationBoundary.svelte';
	import {
		ChevronLeft,
		ArrowRightLeft,
		AlarmClock,
		Bot,
		ChevronDown,
		CircleCheck,
		CircleX,
		CloudOff,
		Eye,
		LoaderCircle,
		MessageSquareText,
		MessagesSquare,
		PanelRight,
		Pause,
		Play,
		Search,
		Terminal,
		TriangleAlert,
		Workflow,
		X
	} from 'lucide-svelte';
	import { activeSession, streamingSessions, type ActiveSessionState } from '$lib/stores/active-session';
	import { apiUserSessions, appData, sessions } from '$lib/stores/app-data.svelte';
	import { launchRows, startedChats } from '$lib/utils/background-work';
	import { runningTasksOpen } from '$lib/stores/expansion-preferences';
	import { swarms } from '$lib/stores/swarms';
	import { watches } from '$lib/stores/watches';
	import { sidePanel, sessionPanelKey } from '$lib/stores/side-panel.svelte';
	import { chatAnswer, watchChats } from '$lib/stores/watch-chats';
	import { refreshWorkerPresence, watchWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
	import { usageTargetDeviceName } from '$lib/stores/usage-target';
	import { cancelSessionWakeup, stopSession, stopSessionTask } from '$lib/api/sessions';
	import { backgroundActivity } from '$lib/api/background-activity';
	import { cancelLimitResume } from '$lib/api/limit-resume';
	import { pausedLabel, pausedWorkers } from './limit-resume';
	import { openChatRow, scheduledWake } from './stoppable-work';
	import { wakeWord } from '$lib/components/layout/session-card-data';
	import { notify } from '$lib/stores/notifications';
	import { visitSession } from '$lib/services/session-navigation';
	import { buildShell } from '$lib/utils/platform';
	import { isSwarmActive } from '$lib/utils/swarm';
	import { swipeArmDistance } from '$lib/utils/swipe-arm';
	import { phoneLayout } from './phone/phone-layout.svelte';
	import SwarmHistory from './SwarmHistory.svelte';
	import WatchWorkerPicker from './WatchWorkerPicker.svelte';
	import {
		automaticWorker,
		findWorker,
		moveOptions,
		placementOf,
		preferenceSummary,
		tierLabel,
		workerChoices,
		type PickerOption,
		type WatchPlacement
	} from './watch-placement';
	import { portal } from '$lib/components/ui/portal';
	import {
		activityNote,
		buildRows,
		buildWatchRows,
		chatExistsFrom,
		chatsToConfirm,
		countRows,
		countSummary,
		endedMembers,
		formatAgo,
		formatElapsed,
		formatFired,
		formatWatchCost,
		groupRows,
		memberStateLabel,
		plural,
		stopAllQuestion,
		stoppableRows,
		visibleRows,
		visibleWatches,
		watchCostTitle,
		watchCount,
		watchSummary,
		watchesForChat,
		type RunFilter,
		type RunRow,
		type StoppedRecord,
		type SwarmMemberRow,
		type SwarmRow,
		type WatchListRow,
		type ActivityReading
	} from './running-tasks';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';

	interface Props {
		sessionId: string | null | undefined;
		variant?: 'sheet' | 'inline' | 'page';
		/** Frozen transcript render data; mutation endpoints never read this. */
		presentation?: Pick<ActiveSessionState, 'sessionId' | 'activeTasks' | 'messages' | 'earlierLaunches'>;
		/**
		 * Close the sheet (Back, Escape, scrim). The caller unmounts it. A page
		 * host also hears it when a row opens a transcript.
		 */
		onClose?: () => void;
		/** This is the list beside the chat already, so it does not offer to open there. */
		beside?: boolean;
		/**
		 * Inline only: the turn's status line ("Working for 12s"), drawn above
		 * the rule so it closes the live work instead of trailing the tasks.
		 * Its slot keeps its height while passed, whether or not the line shows,
		 * so the line coming and going never moves the list.
		 */
		lead?: Snippet;
		/** Inline only: whether the list draws anything (the host's Working line goes here then). */
		listed?: boolean;
	}

	let { sessionId, variant = 'inline', presentation, onClose, beside = false, lead, listed = $bindable(false) }: Props = $props();
	const interaction = getContext<TranscriptActions>(TRANSCRIPT_ACTIONS);
	const actionsAllowed = interaction ?? readable(true);
	const canAct = () => !interaction || interaction.isCurrent(sessionId);

	const mobileShell = buildShell() === 'mobile';
	/** Beside the chat is a place only where the chat leaves room for one. */
	const canOpenBeside = $derived(!beside && !!sessionId && !mobileShell && !phoneLayout.active);
	function openBeside() {
		sidePanel.open(sessionPanelKey(sessionId!), 'tasks');
		closeSheet();
	}
	/** Inline rows shown before the list caps its height and offers Show all. */
	const INLINE_CAP = 6;
	const WAKE_NAME = 'Scheduled wake-up';
	const titleId = $props.id();

	// ── Data (store-backed, no copies) ────────────────────────────────────────
	const renderSession = $derived(presentation ?? $activeSession);
	const bound = $derived(!!sessionId && renderSession.sessionId === sessionId);
	const tasks = $derived(bound ? (renderSession.activeTasks ?? []) : []);
	const messages = $derived(bound ? launchRows(renderSession) : []);
	const sessionSwarms = $derived(Object.values($swarms.bySession[sessionId ?? ''] ?? {}));
	const swarmError = $derived($swarms.errors[sessionId ?? ''] || '');
	const defaultWorker = $derived($usageTargetDeviceName || 'This worker');

	const hydrationId = $derived(sessionId ?? null);
	$effect(() => {
		if (hydrationId) void swarms.hydrate(hydrationId);
	});
	// Keep the owner's watches fresh while this list is mounted.
	$effect(() => watches.track());

	/** The live clock (ticked below), for elapsed times and the wake-up's label. */
	let now = $state(Date.now());

	// ── UI state ──────────────────────────────────────────────────────────────
	let filter = $state<RunFilter>('all');
	let query = $state('');
	let confirmingAll = $state(false);
	let confirmingSwarm = $state<string | null>(null);
	let expanded = $state<Record<string, boolean>>({});
	let stopping = $state<Set<string>>(new Set());
	let stopped = $state<Record<string, StoppedRecord>>({});
	let confirmingWatch = $state<string | null>(null);
	/** Watches stopped from this list: they read "Stopped" until it closes. */
	let stoppedWatches = $state<Set<string>>(new Set());
	/** Watch rows whose Pause or Resume is in flight. */
	let watchBusy = $state<Set<string>>(new Set());
	/** The watch row whose Move picker is open. */
	let movingWatch = $state<string | null>(null);
	/** Which list's "where new watches run" picker is open. */
	let prefOpen = $state<'compact' | 'roomy' | null>(null);
	/** The preference being saved (`undefined` = none), and why the last save failed. */
	let prefBusy = $state<string | null | undefined>(undefined);
	let prefError = $state<string | null>(null);
	// Collapsed or open is the owner's choice for every chat, kept with the
	// account (ui:running_tasks_open): a session switch, a remount or a task
	// starting or ending never reopens a list they collapsed.
	const inlineOpen = $derived($runningTasksOpen);
	const toggleInline = () => runningTasksOpen.set(!runningTasksOpen.current);
	/** The wake-up being cancelled (its time), until the chat's row drops it. */
	let cancellingWake = $state<string | null>(null);
	let ownSheetOpen = $state(false);
	/** The last stop failure, shown inside the open sheet, which covers the banner. */
	let sheetStopError = $state<string | null>(null);
	let sheetOpener: HTMLElement | null = null;

	// A different chat starts clean.
	let lastSession: string | null | undefined = untrack(() => sessionId);
	$effect(() => {
		const id = sessionId;
		untrack(() => {
			if (id === lastSession) return;
			lastSession = id;
			resetState();
		});
	});

	function resetState() {
		filter = 'all';
		filterTouched = false;
		query = '';
		confirmingAll = false;
		confirmingSwarm = null;
		expanded = {};
		stopping = new Set();
		confirmedStops.clear();
		stopped = {};
		confirmingWatch = null;
		stoppedWatches = new Set();
		watchBusy = new Set();
		movingWatch = null;
		prefOpen = null;
		prefError = null;
		cancellingWake = null;
		ownSheetOpen = false;
		sheetStopError = null;
	}

	// Chats this one started (StartSession) that still work, beside its agents.
	const chats = $derived(startedChats({ messages, sessions: $sessions ?? [], streaming: $streamingSessions ?? new Set<string>() }));
	const rows = $derived(buildRows({ tasks, swarms: sessionSwarms, messages, chats, stopping, stopped, defaultWorker }));
	// Workers a usage limit paused, by task id: their resume time (#1831).
	const paused = $derived(pausedWorkers(messages));
	const counts = $derived(countRows(rows));
	const hasRunning = $derived(counts.running > 0);
	// A wake-up is not running work: it has a row, never a place in the counts.
	const chatRow = $derived(openChatRow(sessionId, $sessions, $apiUserSessions));
	const wakeAt = $derived(bound && !$streamingSessions?.has(sessionId!)
		? scheduledWake({ sessionId: sessionId!, isStreaming: $activeSession.sessionId === sessionId && $activeSession.isStreaming, activeTasks: tasks }, chatRow)
		: null);
	const wakeCount = $derived(wakeAt ? 1 : 0);
	const wakeShown = $derived(!!wakeAt && filter === 'all' && WAKE_NAME.toLowerCase().includes(query.trim().toLowerCase()));
	$effect(() => {
		if (cancellingWake && cancellingWake !== wakeAt) untrack(() => (cancellingWake = null));
	});
	const shown = $derived(visibleRows(rows, filter, query));
	const groups = $derived(groupRows(shown));
	const stopScope = $derived(stoppableRows(shown));
	const inlineGroups = $derived(groupRows(rows));
	// Finished workflows stay reviewable here once they leave the running list.
	const finishedSwarms = $derived(
		sessionSwarms.filter((w) => !isSwarmActive(w) && !rows.some((r) => r.type === 'swarm' && r.id === w.id)).length
	);
	const showFinished = $derived(finishedSwarms > 0 && filter !== 'shell' && !query.trim());
	/** Every watch on the account; moves started here are reconciled across all of them. */
	const allWatchRows = $derived(buildWatchRows($watches.list, { stopping, stoppedHere: stoppedWatches }));
	// This chat lists the watches it created, and any whose creating chat is
	// gone or unknown (listedInChat), so no watch is ever out of reach.
	const listedChats = $derived(new Set(($sessions ?? []).map((s) => s.id)));
	const chatExists = $derived(chatExistsFrom(listedChats, (id) => chatAnswer($watchChats, id)));
	const watchRows = $derived(watchesForChat(allWatchRows, sessionId, chatExists));
	$effect(() => watchChats.confirm(chatsToConfirm(allWatchRows, sessionId, listedChats)));
	const liveWatches = $derived(watchRows.filter((w) => w.state !== 'stopped').length);
	/** Live watches anywhere on the account, for the preference-only state. */
	const accountLiveWatches = $derived(allWatchRows.filter((w) => w.state !== 'stopped').length);
	const pausedWatches = $derived(watchRows.filter((w) => w.state === 'paused').length);
	const shownWatches = $derived(visibleWatches(watchRows, filter, query));
	/**
	 * Nothing runs and no watch is live on the account, but a worker is chosen
	 * for new watches. The list stays reachable so a chosen worker that went
	 * offline or left the network can still be changed or cleared (#565). With
	 * a watch live in another chat, this chat shows no Watches group at all.
	 */
	const prefOnly = $derived(!hasRunning && accountLiveWatches === 0 && !!$watches.preferredWorkerId);
	/** Something to show: running work, a wake-up, a watch that is not stopped, or the preference. */
	const hasContent = $derived(hasRunning || !!wakeAt || liveWatches > 0 || prefOnly);
	$effect(() => { listed = variant === 'inline' && hasContent; });
	const allRowCount = $derived(rows.length + wakeCount + watchRows.length);
	/** The watch list has never loaded: an empty list here is unknown, not "none". */
	const watchesUnknown = $derived($watches.error && !$watches.fetched);
	// ── Placement (#565): the worker directory, shared with the runner pickers.
	const installs = $derived($workerInstalls);
	const workers = $derived(workerChoices(installs));
	/** Moving and choosing only mean something with a second worker. */
	const multiWorker = $derived(workers.length > 1);
	const preference = $derived(preferenceSummary($watches.preferredWorkerId, workers, installs));
	const showPreference = $derived(multiWorker || !!$watches.preferredWorkerId);
	const inlineLineCount = $derived(
		rows.reduce((n, r) => n + 1 + (r.type === 'swarm' && expanded[r.key] ? r.members.length : 0), 0) +
			wakeCount + watchRows.length
	);
	/** "2 agents · 1 shell task · Wakes 3:00 PM · 1 watch", or just what there is. */
	const fullSummary = $derived(
		[counts.running ? countSummary(counts) : '', wakeAt ? wakeWord(wakeAt, now) : '', watchSummary(watchRows)].filter(Boolean).join(' · ') ||
			(watchesUnknown ? 'No tasks running · watches unavailable' : 'Nothing running')
	);
	const headLabel = $derived(
		counts.running ? plural(counts.running, 'running task') : wakeAt ? WAKE_NAME : prefOnly ? 'Watches' : watchCount(liveWatches)
	);
	const headSub = $derived(
		counts.running || wakeAt
			? fullSummary
			: prefOnly
				? `New watches: ${preference.label}`
				: pausedWatches
				? pausedWatches === liveWatches
					? 'All paused'
					: `${pausedWatches} paused`
				: 'Watching for changes'
	);

	// Rows that stopped and left the running list are remembered; once nothing
	// runs, the inline list goes away and forgets them.
	$effect(() => {
		if (variant === 'inline' && !hasContent && !ownSheetOpen) {
			untrack(() => {
				if (Object.keys(stopped).length) stopped = {};
				if (stoppedWatches.size) stoppedWatches = new Set();
			});
		}
	});

	// A confirmed stop whose row has left the running list is settled. Kept
	// apart from `stopped` (which the empty list forgets) so a started chat that
	// runs again under the same id offers Stop, not a stale spinner.
	const confirmedStops = new Set<string>();
	$effect(() => {
		const runningKeys = new Set(rows.filter((r) => r.state !== 'stopped').map((r) => r.key));
		untrack(() => {
			let changed = false;
			const next = new Set(stopping);
			for (const key of stopping) {
				if (!runningKeys.has(key) && (stopped[key] || confirmedStops.has(key))) {
					next.delete(key);
					confirmedStops.delete(key);
					changed = true;
				}
			}
			if (changed) stopping = next;
		});
	});

	// Confirm only while it still has something to stop.
	$effect(() => {
		if (confirmingAll && stopScope.length === 0) untrack(() => (confirmingAll = false));
	});

	// ── Live clock ────────────────────────────────────────────────────────────
	let timer: ReturnType<typeof setInterval> | null = null;
	const sheetVisible = $derived(variant === 'sheet' || variant === 'page' || ownSheetOpen);
	const onScreen = $derived(sheetVisible || (variant === 'inline' && inlineOpen));
	// Elapsed times tick each second; a watch's "Fired 5m ago" needs far less.
	const tickMs = $derived(!onScreen ? 0 : hasRunning ? 1000 : wakeAt || watchRows.length ? 30_000 : 0);
	let timerMs = 0;
	$effect(() => {
		const ms = tickMs;
		untrack(() => {
			if (ms === timerMs) return;
			if (timer !== null) clearInterval(timer);
			timer = null;
			timerMs = ms;
			if (ms) {
				now = Date.now();
				timer = setInterval(() => (now = Date.now()), ms);
			}
		});
	});
	onDestroy(() => {
		if (timer !== null) clearInterval(timer);
	});
	// Worker presence (online, always on) while a watch row or the sheet is on
	// screen; the sheet needs it to offer the preference with no watches yet.
	$effect(() => {
		if (sheetVisible || (onScreen && (watchRows.length > 0 || prefOnly))) return watchWorkerPresence();
	});
	// A collapsed head still names the chosen worker: one read is enough.
	$effect(() => {
		if (prefOnly && installs === null) untrack(() => void refreshWorkerPresence().catch(() => {}));
	});

	// When each running agent last did something, read once a minute while the
	// list is on screen, so a long wait never looks like a lost one.
	let activity = $state.raw<ActivityReading>({ times: {}, waiting: new Set(), readAt: 0 });
	const readActivity = $derived(
		onScreen && rows.some((r) => r.kind === 'agent' && r.type !== 'chat' && r.state === 'running')
	);
	$effect(() => {
		const id = sessionId;
		if (!id || !readActivity) return;
		let current = true;
		const read = () => backgroundActivity(id).then(
			(reading) => { if (current) activity = { ...reading, readAt: Date.now() }; },
			() => { /* keep the last reading; it never turns into a warning */ }
		);
		void read();
		const poll = setInterval(read, 60_000);
		return () => {
			current = false;
			clearInterval(poll);
		};
	});

	function elapsedOf(row: { startedAt: number | null; endedAt: number | null }): string {
		return formatElapsed(row.startedAt, row.endedAt ?? now);
	}

	// ── Actions ───────────────────────────────────────────────────────────────
	function markStopping(key: string, on: boolean) {
		const next = new Set(stopping);
		if (on) next.add(key);
		else next.delete(key);
		stopping = next;
	}

	function remember(row: RunRow) {
		stopped = { ...stopped, [row.key]: { row: { ...row, endedAt: Date.now() }, at: Date.now() } };
	}

	const STOP_FAILED = "Couldn't stop the task. It may have already finished.";

	/** Stop one task: whether it stopped, and the server's words when it says why not. */
	async function stopTask(id: string): Promise<{ ok: boolean; message?: string }> {
		if (!sessionId || !canAct()) return { ok: false };
		try {
			// A paused worker is stopped by cancelling its scheduled resume.
			if (paused.has(id)) return { ok: (await cancelLimitResume(sessionId, id)).cancelled };
			const result = await stopSessionTask(sessionId, id);
			return { ok: result.ok, message: result.message };
		} catch (error) {
			// A 409 says why the chat's worker could not cancel a paused task.
			const { status, detail } = (error ?? {}) as { status?: unknown; detail?: unknown };
			const why = status === 409 && typeof detail === 'string' && detail ? detail : '';
			return { ok: false, message: why ? `Couldn't stop the task. ${why}` : undefined };
		}
	}

	/**
	 * A stop failure shows on the page (a phone has no bell on screen) and stays in
	 * the bell. The full-screen sheet sits above the banner, so it also shows the
	 * failure itself, unless the user has since moved to another chat. The phone's
	 * controls page sits below the banner and does not.
	 */
	function stopFailed(message: string, requestedSessionId: string | null | undefined) {
		notify.banner(message, { severity: 'error', persist: true, duration_ms: 8000 });
		if ((variant === 'sheet' || ownSheetOpen) && sessionId === requestedSessionId) sheetStopError = message;
	}

	/** Dismiss removes the focused button, so keep focus inside the open dialog. */
	function dismissSheetError() {
		sheetStopError = null;
		(closeRef ?? sheetRef)?.focus();
	}

	/** Stop one chat on whichever worker runs it, as its own Stop button does. */
	async function stopChat(id: string): Promise<{ ok: boolean; message?: string }> {
		try {
			const result = await stopSession(id);
			// Background work it could not confirm stopped: keep the × to try again.
			return result.incomplete ? { ok: false, message: result.message } : { ok: true };
		} catch (error) {
			const detail = (error as { detail?: unknown } | null)?.detail;
			return { ok: false, message: typeof detail === 'string' && detail ? `Couldn't stop the chat. ${detail}` : undefined };
		}
	}

	/** Cancel the wake-up shown, and only that: the chat's Stop would also drop
	 *  its other wake-ups and the notes held for its next turn. */
	async function cancelWake() {
		const chat = sessionId;
		if (!chat || !wakeAt || cancellingWake || !canAct()) return;
		cancellingWake = wakeAt;
		const parkedElsewhere = chatRow?.remote_runtime_state === 'parked';
		try {
			// The answer says what the chat waits for now. The push may not reach
			// us: a key's chat reports to its own user.
			const { has_running_tasks, next_wake_at } = await cancelSessionWakeup(chat, wakeAt);
			// A paired worker's chat that waits for nothing any more is not parked:
			// left so, it would offer Stop.
			const rests = parkedElsewhere && !has_running_tasks && !next_wake_at;
			appData.mergeSessionPatch(chat, { has_running_tasks, next_wake_at, ...(rests && { remote_runtime_state: 'idle' as const }) });
		} catch (error) {
			const detail = (error as { detail?: unknown } | null)?.detail;
			stopFailed(`Couldn't cancel the wake-up. ${typeof detail === 'string' && detail ? detail : 'Try again.'}`, chat);
		}
		if (sessionId === chat) cancellingWake = null;
	}

	/**
	 * Stop one row: whether it stopped, and the server's words when it says why
	 * not. `quiet` leaves the error toast to the caller (Stop all).
	 */
	async function stopRow(row: RunRow, quiet = false): Promise<{ ok: boolean; message?: string }> {
		if (!sessionId || row.state !== 'running' || !canAct()) return { ok: false };
		if (!quiet) sheetStopError = null;
		const requestedSessionId = sessionId;
		markStopping(row.key, true);
		let result: { ok: boolean; message?: string };
		let fallback = STOP_FAILED;
		if (row.type === 'swarm') {
			fallback = "Couldn't stop the swarm. Try again.";
			try {
				await swarms.cancel(sessionId, row.id);
				result = { ok: true };
			} catch (error) {
				result = { ok: false, message: error instanceof Error ? error.message : undefined };
			}
		} else if (row.type === 'chat') {
			fallback = "Couldn't stop the chat. It may have already finished.";
			result = await stopChat(row.id);
		} else {
			result = await stopTask(row.id);
		}
		if (!result.ok && !quiet) stopFailed(result.message || fallback, requestedSessionId);
		if (sessionId !== requestedSessionId || !canAct()) return result;
		if (result.ok) {
			confirmedStops.add(row.key);
			remember(row);
		} else markStopping(row.key, false);
		return result;
	}

	async function stopMember(swarm: SwarmRow, member: SwarmMemberRow) {
		if (!member.taskId || member.status !== 'running' || stopping.has(member.key)) return;
		markStopping(member.key, true);
		sheetStopError = null;
		const requestedSessionId = sessionId;
		const result = await stopTask(member.taskId);
		if (!result.ok) {
			markStopping(member.key, false);
			stopFailed(result.message || STOP_FAILED, requestedSessionId);
		}
		// On success the swarm's next snapshot marks it cancelled; the spinner
		// stays until then.
	}

	async function stopAll() {
		const scope = stopScope;
		confirmingAll = false;
		if (!scope.length) return;
		sheetStopError = null;
		const requestedSessionId = sessionId;
		const results = await Promise.all(scope.map((row) => stopRow(row, true)));
		const failures = results.filter((result) => !result.ok);
		if (!failures.length) return;
		// The server's own reasons for tasks and chats when it gave them (an offline
		// worker, cleanup it could not confirm), else the usual guess.
		const reasons = [...new Set(results.flatMap((result, i) =>
			!result.ok && result.message && scope[i].type !== 'swarm' ? [result.message] : []))];
		const failed = failures.length;
		if (failed === 1 && reasons.length === 1) stopFailed(reasons[0], requestedSessionId);
		else if (reasons.length) stopFailed(`Couldn't stop ${plural(failed, 'task')}. ${reasons.join(' ')}`, requestedSessionId);
		else stopFailed(`Couldn't stop ${plural(failed, 'task')}. ${failed === 1 ? 'It' : 'They'} may have already finished.`, requestedSessionId);
	}

	async function confirmSwarmStop(row: SwarmRow) {
		confirmingSwarm = null;
		await stopRow(row);
	}

	function requestStop(row: RunRow) {
		if (row.state !== 'running') return;
		if (row.type === 'swarm') confirmingSwarm = row.key;
		else void stopRow(row);
	}

	// ── Watches ───────────────────────────────────────────────────────────────
	function markWatchBusy(key: string, on: boolean) {
		const next = new Set(watchBusy);
		if (on) next.add(key);
		else next.delete(key);
		watchBusy = next;
	}

	async function toggleWatch(row: WatchListRow) {
		if (watchBusy.has(row.key) || !(row.canPause || row.canResume)) return;
		if (watchLock(row, placementOf(row, installs))) return;
		const pausing = row.state === 'active';
		markWatchBusy(row.key, true);
		try {
			await watches.setStatus(row.id, pausing ? 'paused' : 'active');
		} catch {
			notify.error(pausing ? "Couldn't pause the watch. Try again." : "Couldn't resume the watch. Try again.");
		} finally {
			markWatchBusy(row.key, false);
		}
	}

	async function stopWatch(row: WatchListRow) {
		confirmingWatch = null;
		if (!row.canStop || stopping.has(row.key) || watchLock(row, placementOf(row, installs))) return;
		markStopping(row.key, true);
		// Kept before the stop lands, so the row reads "Stopped" instead of vanishing.
		stoppedWatches = new Set([...stoppedWatches, row.id]);
		try {
			await watches.setStatus(row.id, 'stopped');
		} catch {
			const next = new Set(stoppedWatches);
			next.delete(row.id);
			stoppedWatches = next;
			notify.error("Couldn't stop the watch. Try again.");
		} finally {
			markStopping(row.key, false);
		}
	}

	/**
	 * Why this row's Pause, Stop and Move wait, or null when they do not. A row
	 * whose worker is offline is the synced copy: only that worker can act.
	 */
	function watchLock(row: WatchListRow, place: WatchPlacement): string | null {
		if ($watches.moves[row.id]?.phase === 'pending') return 'Moving: wait for the move to finish';
		if (row.transferTo !== null) return 'Finish the move first';
		if (place.worker && !place.worker.online) return `${place.worker.name} is offline`;
		return null;
	}

	function workerName(id: string | null | undefined): string {
		return findWorker(installs, id)?.name ?? 'another worker';
	}

	function moveChoices(place: WatchPlacement): PickerOption[] {
		return moveOptions(workers, place.worker?.id ?? null).map((w) => ({
			id: w.id,
			name: w.name,
			tier: w.tier,
			online: w.online,
			unavailable: w.unavailable,
			detail: w.isSelf ? 'This worker' : null
		}));
	}

	function moveWatchTo(row: WatchListRow, target: string | null) {
		movingWatch = null;
		if (!target) return;
		void watches.move(row.id, target);
	}

	// A move whose answer was lost, now listed on its target: re-send the same
	// move so the server closes the old worker's transfer receipt; only its
	// answer reads "Moved" (watches.reconcileMove).
	$effect(() => {
		for (const row of allWatchRows) {
			const move = $watches.moves[row.id];
			if (!move || move.confirming || (move.phase !== 'uncertain' && move.phase !== 'failed') || row.transferTo !== null) continue;
			const at = placementOf(row, installs).worker;
			if (at && at.id === move.target) untrack(() => void watches.reconcileMove(row.id));
		}
	});

	/** Where new watches can go, as picker rows; offline ones say why. */
	const automatic = $derived(automaticWorker(workers));
	const preferenceChoices = $derived<PickerOption[]>([
		{
			id: null,
			name: 'Automatic',
			detail: automatic
				? `An always-on worker or server · now ${automatic.name}`
				: 'No always-on worker or server is online now'
		},
		...workers.map((w) => ({
			id: w.id,
			name: w.name,
			tier: w.tier,
			online: w.online,
			unavailable: w.online ? null : 'Offline: cannot be chosen until it is back',
			detail: w.isSelf ? 'This worker' : null
		}))
	]);
	/** The stored preference as a picker id (it may be an install id). */
	const preferenceCurrent = $derived(
		$watches.preferredWorkerId ? (findWorker(installs, $watches.preferredWorkerId)?.id ?? $watches.preferredWorkerId) : null
	);

	function togglePreference(size: 'compact' | 'roomy') {
		prefError = null;
		prefOpen = prefOpen === size ? null : size;
	}

	async function choosePreference(id: string | null) {
		if (prefBusy !== undefined) return;
		prefBusy = id;
		prefError = null;
		try {
			await watches.setPreference(id);
			prefOpen = null;
		} catch (error) {
			const detail = (error as { detail?: unknown } | null)?.detail;
			prefError = typeof detail === 'string' && detail ? detail : "Couldn't save where new watches run. Try again.";
		} finally {
			prefBusy = undefined;
		}
	}

	function openTranscript(id: string | null) {
		if (!id) return;
		closeSheet();
		visitSession(id);
	}

	function toggleSwarm(key: string) {
		expanded = { ...expanded, [key]: !expanded[key] };
	}

	// ── Sheet open / close / focus ────────────────────────────────────────────
	let sheetRef = $state<HTMLElement | null>(null);
	let closeRef = $state<HTMLButtonElement | null>(null);

	function openOwnSheet(event: MouseEvent) {
		if (!canAct()) return;
		sheetOpener = event.currentTarget as HTMLElement;
		ownSheetOpen = true;
	}

	// Opened with only the preference to show: start on Watches, where it is.
	let filterTouched = false;
	$effect(() => {
		if (sheetVisible && prefOnly && !wakeAt && filter === 'all' && !query) untrack(() => {
			if (!filterTouched) filter = 'watches';
		});
	});
	function pickFilter(id: RunFilter) {
		filterTouched = true;
		filter = id;
	}

	function closeSheet() {
		confirmingAll = false;
		confirmingSwarm = null;
		confirmingWatch = null;
		movingWatch = null;
		prefOpen = null;
		sheetStopError = null;
		if (variant === 'sheet' || variant === 'page') {
			onClose?.();
			return;
		}
		if (!ownSheetOpen) return;
		ownSheetOpen = false;
		query = '';
		filter = 'all';
		filterTouched = false;
		const opener = sheetOpener;
		sheetOpener = null;
		if ($actionsAllowed) void tick().then(() => { if (canAct()) opener?.focus({ preventScroll: true }); });
	}

	$effect(() => {
		if (!$actionsAllowed) untrack(closeSheet);
	});

	$effect(() => {
		if (sheetVisible && closeRef) {
			const el = closeRef;
			void tick().then(() => el.focus({ preventScroll: true }));
		}
	});

	/** In a host page, Escape first backs out of an open confirm; otherwise the host's Back. */
	function onPageKeydown(event: KeyboardEvent) {
		if (event.key !== 'Escape' || !(confirmingAll || confirmingSwarm || confirmingWatch || movingWatch || prefOpen)) return;
		event.preventDefault();
		event.stopPropagation();
		if (confirmingAll) confirmingAll = false;
		else if (confirmingSwarm) confirmingSwarm = null;
		else if (confirmingWatch) confirmingWatch = null;
		else if (movingWatch) movingWatch = null;
		else prefOpen = null;
	}

	/** Escape and Android Back: out of an open confirm first, then the sheet. */
	function stepOutOfSheet() {
		if (confirmingAll) confirmingAll = false;
		else if (confirmingSwarm) confirmingSwarm = null;
		else if (confirmingWatch) confirmingWatch = null;
		else if (movingWatch) movingWatch = null;
		else if (prefOpen) prefOpen = null;
		else closeSheet();
	}
	closeOnPhoneBack('runningTasks', () => ownSheetOpen, stepOutOfSheet);

	function onSheetKeydown(event: KeyboardEvent) {
		if (event.key === 'Escape') {
			event.preventDefault();
			event.stopPropagation();
			stepOutOfSheet();
			return;
		}
		if (event.key !== 'Tab' || !sheetRef) return;
		// Keep focus inside the modal.
		const focusable = Array.from(
			sheetRef.querySelectorAll<HTMLElement>('button:not(:disabled), input, [tabindex]:not([tabindex="-1"])')
		).filter((el) => el.offsetParent !== null || el === document.activeElement);
		if (!focusable.length) return;
		const first = focusable[0];
		const last = focusable[focusable.length - 1];
		if (event.shiftKey && document.activeElement === first) {
			event.preventDefault();
			last.focus();
		} else if (!event.shiftKey && document.activeElement === last) {
			event.preventDefault();
			first.focus();
		}
	}

	// ── Swipe left to stop (touch and pen only) ───────────────────────────────
	/** Past this share of the row, capped at SWIPE_ARM_MAX_PX, release stops it. */
	const SWIPE_ARM = 0.35;
	let swipe = $state<{ key: string; dx: number; armed: boolean } | null>(null);
	let swipeStart: { key: string; x: number; y: number; id: number; arm: number; locked: boolean | null } | null = null;
	let suppressClickUntil = 0;

	function swipeDown(event: PointerEvent, row: RunRow) {
		if (event.pointerType === 'mouse' || row.state !== 'running' || !event.isPrimary) return;
		const target = event.currentTarget as HTMLElement;
		swipeStart = { key: row.key, x: event.clientX, y: event.clientY, id: event.pointerId, arm: swipeArmDistance(target.offsetWidth || 360, SWIPE_ARM), locked: null };
	}

	function swipeMove(event: PointerEvent) {
		const s = swipeStart;
		if (!s || event.pointerId !== s.id) return;
		const dx = event.clientX - s.x;
		const dy = event.clientY - s.y;
		if (s.locked === null) {
			if (Math.abs(dx) < 8 && Math.abs(dy) < 8) return;
			// Vertical intent scrolls the list; only a sideways drag swipes.
			s.locked = Math.abs(dx) > Math.abs(dy) && dx < 0;
			if (!s.locked) {
				swipeStart = null;
				return;
			}
			(event.currentTarget as HTMLElement).setPointerCapture?.(event.pointerId);
		}
		const clamped = Math.min(0, dx);
		swipe = { key: s.key, dx: clamped, armed: -clamped >= s.arm };
	}

	function swipeEnd(event: PointerEvent, row: RunRow) {
		const s = swipeStart;
		if (!s || event.pointerId !== s.id) return;
		swipeStart = null;
		const armed = swipe?.key === row.key && swipe.armed;
		const moved = swipe?.key === row.key && swipe.dx < -8;
		swipe = null;
		if (moved) suppressClickUntil = Date.now() + 350;
		if (armed) requestStop(row);
	}

	function swipeCancel() {
		swipeStart = null;
		swipe = null;
	}

	function guardClick(event: MouseEvent, run: () => void) {
		if (Date.now() < suppressClickUntil) {
			event.preventDefault();
			return;
		}
		run();
	}

	// The Watches chip shows once there is a watch, while it is chosen, or
	// when where new watches run can be set (a second worker, or a choice made).
	const filters = $derived<{ id: RunFilter; label: string }[]>([
		{ id: 'all', label: 'All' },
		{ id: 'agents', label: 'Agents' },
		{ id: 'shell', label: 'Shell' },
		...(watchRows.length || filter === 'watches' || showPreference ? [{ id: 'watches' as const, label: 'Watches' }] : [])
	]);
	const filterCount = (id: RunFilter) =>
		id === 'all' ? counts.running + wakeCount + liveWatches : id === 'agents' ? counts.agents : id === 'shell' ? counts.shell : liveWatches;
	const emptyMessage = $derived(
		query.trim()
			? `No task matches “${query.trim()}”`
			: filter === 'shell'
				? 'No shell tasks running'
				: filter === 'agents'
					? 'No agents running'
					: filter === 'watches'
						? watchesUnknown
							? 'Your watches could not be loaded.'
							: 'No watches in this chat. Ask it to watch something for you.'
						: watchesUnknown
							? 'No tasks running. Your watches could not be loaded.'
							: 'Nothing running'
	);
	/** The all-clear tick only for a list confirmed empty. */
	const confirmedEmpty = $derived(allRowCount === 0 && !watchesUnknown);
</script>

<!-- ── One row (task or swarm), shared by both variants ─────────────────── -->
{#snippet rowView(row: RunRow, size: 'compact' | 'roomy')}
	{@const swiping = swipe?.key === row.key ? swipe : null}
	{@const isSwarm = row.type === 'swarm'}
	{@const open = isSwarm && !!expanded[row.key]}
	{@const note = activityNote(row, activity, now)}
	<li
		class="row size-{size}"
		class:is-stopped={row.state === 'stopped'}
		class:is-stopping={row.state === 'stopping'}
		class:armed={swiping?.armed}
		data-row={row.key}
		data-state={row.state}
	>
		{#if size === 'roomy'}
			<div class="row-under" aria-hidden="true"><X size={16} strokeWidth={2.5} />Stop</div>
		{/if}
		<div
			class="row-inner"
			class:dragging={!!swiping}
			style:transform={swiping ? `translateX(${swiping.dx}px)` : undefined}
			onpointerdown={size === 'roomy' ? (e) => swipeDown(e, row) : undefined}
			onpointermove={size === 'roomy' ? swipeMove : undefined}
			onpointerup={size === 'roomy' ? (e) => swipeEnd(e, row) : undefined}
			onpointercancel={size === 'roomy' ? swipeCancel : undefined}
			role="presentation"
		>
			<span class="row-icon kind-{row.kind}" class:swarm={isSwarm} aria-hidden="true">
				{#if isSwarm}<Workflow size={size === 'roomy' ? 16 : 13} strokeWidth={1.8} />
				{:else if row.type === 'chat'}<MessagesSquare size={size === 'roomy' ? 16 : 13} strokeWidth={1.8} />
				{:else if row.kind === 'shell'}<Terminal size={size === 'roomy' ? 16 : 13} strokeWidth={1.8} />
				{:else}<Bot size={size === 'roomy' ? 16 : 13} strokeWidth={1.8} />{/if}
			</span>
			{#if isSwarm}
				<button
					type="button"
					class="row-name as-button"
					aria-expanded={open}
					aria-label="Swarm {row.name}, {plural(row.members.length, 'task')}. {open ? 'Hide' : 'Show'} its tasks"
					onclick={(e) => guardClick(e, () => toggleSwarm(row.key))}
				>
					<span class="name-text" title={row.name}>{row.name}</span>
					<span class="swarm-count">{row.runningMembers}/{row.members.length}</span>
					<ChevronDown size={14} class={open ? 'swarm-chev open' : 'swarm-chev'} aria-hidden="true" />
				</button>
			{:else}
				<span class="row-name" class:mono={row.kind === 'shell'} title={row.type === 'chat' ? `Chat: ${row.name}` : row.name}><span class="name-text">{row.name}</span>{#if row.type === 'task' && row.model}<span class="model-chip" title="Model: {row.model.raw}">{row.model.label}</span>{/if}</span>
			{/if}
			<span class="row-meta">
				<b class="meta-time">{row.state === 'stopped' ? 'Stopped' : row.type === 'task' && row.queued ? 'Queued' : elapsedOf(row)}</b>
				{#if row.worker}<span class="meta-worker" title="Runs on {row.worker}">{row.worker}</span>{/if}
			</span>
			<span class="row-actions">
				{#if row.type === 'chat'}
					<button
						type="button"
						class="icon-btn"
						title="Open chat"
						aria-label="Open chat: {row.name}"
						onclick={(e) => guardClick(e, () => openTranscript(row.transcriptSessionId))}
					><MessageSquareText size={size === 'roomy' ? 18 : 14} strokeWidth={1.7} /></button>
				{:else if row.type === 'task' && row.kind === 'agent' && row.transcriptSessionId}
					<button
						type="button"
						class="icon-btn"
						title="Open transcript"
						aria-label="Open transcript: {row.name}"
						onclick={(e) => guardClick(e, () => openTranscript(row.transcriptSessionId))}
					><MessageSquareText size={size === 'roomy' ? 18 : 14} strokeWidth={1.7} /></button>
				{:else}
					<span class="icon-slot" aria-hidden="true"></span>
				{/if}
				{#if row.state === 'running'}
					{@const stopLabel = isSwarm ? 'Stop swarm' : paused.has(row.id) ? 'Cancel' : 'Stop'}
					<button
						type="button"
						class="icon-btn stop"
						title={stopLabel}
						aria-label="{stopLabel}: {row.name}"
						onclick={(e) => guardClick(e, () => requestStop(row))}
					><X size={size === 'roomy' ? 18 : 13} strokeWidth={2.5} /></button>
				{:else if row.state === 'stopping'}
					<span class="icon-btn stop busy" role="status" aria-label="Stopping {row.name}"><LoaderCircle size={size === 'roomy' ? 17 : 13} class="spin" /></span>
				{:else}
					<span class="icon-slot" aria-hidden="true"></span>
				{/if}
			</span>
		</div>
		{#if !isSwarm && row.state === 'running' && paused.has(row.id)}
			<div class="paused-note in-row" role="status">{pausedLabel(paused.get(row.id) ?? 0)}</div>
		{/if}
		{#if note}
			<div class="activity-note in-row" class:quiet={note.quiet}>{note.text}</div>
		{/if}
		{#if row.type === 'swarm' && !open}
			{@const ended = endedMembers(row)}
			{@const latest = ended.shown[0]}
			<!-- Mounted before the first one ends, and without the age, which ticks. -->
			<span class="sr-only" role="status">{latest ? `${latest.title}: ${memberStateLabel(latest.status)}` : ''}</span>
			{#if ended.shown.length}
				<ul class="ended in-row" aria-label="Ended in {row.name}">
					{#each ended.shown as member (member.key)}
						<li>
							<StateIcon state={workState(member.status)} size={12} />
							<span class="name-text" title={member.title}>{member.title}</span>
							<span class="ended-when">{memberStateLabel(member.status)} {formatAgo(member.endedAt ?? now, now)}</span>
						</li>
					{/each}
					{#if ended.more}<li class="ended-more">and {ended.more} more</li>{/if}
				</ul>
			{/if}
		{/if}
		{#if isSwarm && confirmingSwarm === row.key && row.state === 'running'}
			<div class="confirm in-row" role="alertdialog" aria-label="Stop swarm {row.name}">
				<span>Stop this swarm and its {plural(row.members.filter((m) => m.status === 'running' || m.status === 'queued').length, 'unfinished task')}?</span>
				<button type="button" class="btn ghost" onclick={() => (confirmingSwarm = null)}>Keep</button>
				<button type="button" class="btn danger" onclick={() => confirmSwarmStop(row)}>Stop swarm</button>
			</div>
		{/if}
		{#if row.type === 'swarm' && open}
			<ul class="members" aria-label="Tasks in {row.name}">
				{#each row.members as member (member.key)}
					{@const memberStopping = stopping.has(member.key) && member.status === 'running'}
					<li class="member size-{size}" data-status={member.status}>
						<StateIcon state={workState(member.status)} size={14} />
						<span class="row-name" title={member.agent ? `${member.title} · ${member.agent}` : member.title}>
							<span class="name-text">{member.title}</span>
							{#if member.agent}<span class="member-agent">{member.agent}</span>{/if}
							{#if member.model}<span class="model-chip" title="Model: {member.model.raw}">{member.model.label}</span>{/if}
						</span>
						<span class="row-meta">
							<b class="meta-time">{member.status === 'running' ? formatElapsed(member.startedAt, member.endedAt ?? now) : memberStateLabel(member.status)}</b>
							<span class="meta-worker">{row.worker}</span>
						</span>
						<span class="row-actions">
							{#if member.transcriptSessionId}
								<button type="button" class="icon-btn" title="Open transcript" aria-label="Open transcript: {member.title}"
									onclick={() => openTranscript(member.transcriptSessionId)}>
									<MessageSquareText size={size === 'roomy' ? 18 : 14} strokeWidth={1.7} />
								</button>
							{:else}
								<span class="icon-slot" aria-hidden="true"></span>
							{/if}
							{#if memberStopping}
								<span class="icon-btn stop busy" role="status" aria-label="Stopping {member.title}"><LoaderCircle size={size === 'roomy' ? 17 : 13} class="spin" /></span>
							{:else if member.status === 'running' && member.taskId}
								<button type="button" class="icon-btn stop" title="Stop" aria-label="Stop: {member.title}"
									onclick={() => stopMember(row, member)}>
									<X size={size === 'roomy' ? 18 : 13} strokeWidth={2.5} />
								</button>
							{:else}
								<span class="icon-slot" aria-hidden="true"></span>
							{/if}
						</span>
					</li>
				{/each}
				{#if row.members.length === 0}
					<li class="member-empty">No tasks scheduled yet.</li>
				{/if}
			</ul>
		{/if}
	</li>
{/snippet}

<!-- ── One watch: what it watches, last fired, cost, where it runs; Pause / Resume, Move, Stop ── -->
{#snippet watchView(row: WatchListRow, size: 'compact' | 'roomy')}
	{@const iconSize = size === 'roomy' ? 18 : 13}
	{@const busy = watchBusy.has(row.key)}
	{@const fired = row.state === 'stopped' ? 'Stopped' : formatFired(row.lastFiredAt, now)}
	{@const place = placementOf(row, installs)}
	{@const move = $watches.moves[row.id]}
	{@const lock = watchLock(row, place)}
	{@const live = row.state === 'active' || row.state === 'paused'}
	{@const canMove = multiWorker && live && row.transferTo === null}
	<!-- A standalone worker has no directory rows: the watch is this worker's. -->
	{@const placeName = place.worker?.name ?? (installs ? (workers.length ? 'Unknown worker' : defaultWorker) : null)}
	{@const placeTitle = place.worker
		? `Runs on ${place.worker.name} · ${tierLabel(place.worker.tier)} · ${place.worker.online ? 'online' : 'offline'}`
		: `Runs on a worker this list does not know${place.reportedId ? ` (${place.reportedId})` : ''}`}
	{@const fencedTo = row.transferTo !== null ? workerName(row.transferTo) : null}
	{@const landed = move?.phase === 'moved'}
	<li
		class="row watch size-{size}"
		class:is-stopped={row.state === 'stopped'}
		class:is-stopping={row.state === 'stopping'}
		class:is-paused={row.state === 'paused'}
		class:is-moving={move?.phase === 'pending' || row.transferTo !== null}
		data-row={row.key}
		data-state={row.state}
	>
		<div class="row-inner">
			<span class="row-icon kind-watch" aria-hidden="true"><Eye size={size === 'roomy' ? 16 : 13} strokeWidth={1.8} /></span>
			<span class="watch-text">
				<span class="row-name" title={row.name}>
					<span class="name-text">{row.name}</span>
					{#if row.state === 'paused'}<span class="state-chip on-name" class:roomy={size === 'roomy'}>{row.transferTo !== null ? 'Moving' : 'Paused'}</span>{/if}
				</span>
				<span class="row-meta">
					<!-- One group on a phone-width compact row, so the cost wraps under
					     the time instead of being cut; no box of its own elsewhere. -->
					<span class="meta-when">
						<!-- In the one-line sheet row and the phone-width compact row the
						     chip leads the meta line instead, so the name keeps its room
						     (CSS picks one of the two). -->
						{#if row.state === 'paused'}<span class="state-chip on-meta">{row.transferTo !== null ? 'Moving' : 'Paused'}</span>{/if}
						<b
							class="meta-time"
							title={row.lastFiredAt ? `Last fired ${new Date(row.lastFiredAt).toLocaleString()}` : undefined}
						>{#if fired.startsWith('Fired ')}<span class="fired-word">{'Fired '}</span>{fired.slice(6)}{:else}{fired}{/if}</b>
						<span class="meta-worker meta-cost" title={watchCostTitle(row)}>{formatWatchCost(row.costUsd)}</span>
					</span>
					{#if size === 'compact' && placeName}
						<span class="meta-worker meta-place" title={placeTitle} data-testid="watch-worker">
							<span class="place-dot" class:online={place.worker?.online === true} class:offline={place.worker?.online === false} aria-hidden="true"></span>{placeName}
						</span>
					{/if}
				</span>
				{#if size === 'roomy' && placeName}
					<span class="watch-place" title={placeTitle} data-testid="watch-worker">
						<span class="place-dot" class:online={place.worker?.online === true} class:offline={place.worker?.online === false} aria-hidden="true"></span>
						<span class="place-name">{placeName}</span>
						{#if place.worker}
							<span class="place-tier tier-{place.worker.tier}">{place.worker.online ? tierLabel(place.worker.tier) : 'Offline'}</span>
						{/if}
						{#if canMove}
							<button
								type="button"
								class="place-move"
								disabled={!!lock}
								title={lock ?? 'Move to another worker'}
								aria-label="Move watch: {row.name}"
								aria-expanded={movingWatch === row.key}
								onclick={() => (movingWatch = movingWatch === row.key ? null : row.key)}
							><ArrowRightLeft size={13} strokeWidth={2} aria-hidden="true" />Move</button>
						{/if}
					</span>
				{/if}
			</span>
			<span class="row-actions">
				{#if row.sessionId && row.sessionId !== sessionId && row.state !== 'stopped'}
					<button
						type="button"
						class="icon-btn"
						title="Open the chat it reports to"
						aria-label="Open the chat for watch: {row.name}"
						onclick={() => openTranscript(row.sessionId)}
					><MessageSquareText size={size === 'roomy' ? 18 : 14} strokeWidth={1.7} /></button>
				{:else}
					<span class="icon-slot" aria-hidden="true"></span>
				{/if}
				{#if size === 'compact' && canMove}
					<button
						type="button"
						class="icon-btn"
						disabled={!!lock}
						title={lock ?? 'Move to another worker'}
						aria-label="Move watch: {row.name}"
						aria-expanded={movingWatch === row.key}
						onclick={() => (movingWatch = movingWatch === row.key ? null : row.key)}
					><ArrowRightLeft size={iconSize} strokeWidth={2} /></button>
				{:else if size === 'compact' && multiWorker}
					<span class="icon-slot" aria-hidden="true"></span>
				{/if}
				{#if busy}
					<span class="icon-btn busy" role="status" aria-label="Updating {row.name}"><LoaderCircle size={size === 'roomy' ? 17 : 13} class="spin" /></span>
				{:else if row.canPause}
					<button type="button" class="icon-btn" title={lock ?? 'Pause'} aria-label="Pause watch: {row.name}" disabled={!!lock} onclick={() => toggleWatch(row)}>
						<Pause size={iconSize} strokeWidth={2} />
					</button>
				{:else if row.canResume}
					<button type="button" class="icon-btn resume" title={lock ?? 'Resume'} aria-label="Resume watch: {row.name}" disabled={!!lock} onclick={() => toggleWatch(row)}>
						<Play size={iconSize} strokeWidth={2} />
					</button>
				{:else}
					<span class="icon-slot" aria-hidden="true"></span>
				{/if}
				{#if row.state === 'stopping'}
					<span class="icon-btn stop busy" role="status" aria-label="Stopping {row.name}"><LoaderCircle size={size === 'roomy' ? 17 : 13} class="spin" /></span>
				{:else if row.canStop}
					<button
						type="button"
						class="icon-btn stop"
						title={lock ?? 'Stop'}
						aria-label="Stop watch: {row.name}"
						aria-expanded={confirmingWatch === row.key}
						disabled={!!lock}
						onclick={() => (confirmingWatch = confirmingWatch === row.key ? null : row.key)}
					><X size={size === 'roomy' ? 18 : 13} strokeWidth={2.5} /></button>
				{:else}
					<span class="icon-slot" aria-hidden="true"></span>
				{/if}
			</span>
		</div>
		{#if row.reason}
			<div class="paused-note in-row" role="status">Paused: {row.reason}</div>
		{/if}
		{#if live || row.transferTo !== null}
			{#if move?.phase === 'pending'}
				<div class="move-note pending in-row" role="status" data-testid="watch-move">
					<!-- Confirming: the list already shows it on the target, so there is no "from" to draw. -->
					{#if !move.confirming}
						<span class="lane" aria-hidden="true"><span>{placeName ?? 'This worker'}</span><i></i><span>{workerName(move.target)}</span></span>
					{/if}
					{#if move.confirming}
						<span>Confirming the move to {workerName(move.target)}. It is listed there; its old worker is being told the move finished.</span>
					{:else}
						<span>Moving to {workerName(move.target)}. It pauses first and runs nowhere else until {workerName(move.target)} takes it over.</span>
					{/if}
				</div>
			{:else if row.transferTo !== null}
				<div class="move-note warn in-row" role="status" data-testid="watch-move">
					<TriangleAlert size={14} class="note-icon" aria-hidden="true" />
					<span>
						<b>Move to {fencedTo} unfinished.</b>
						It is paused on {placeName ?? 'its worker'} and runs nowhere until the move completes.
						{#if move?.phase === 'failed' && move.message}Last try: {move.message}{:else if move?.phase === 'uncertain'}{fencedTo} did not answer the last try.{/if}
					</span>
					{#if row.transferTo}
						<span class="note-actions">
							<button type="button" class="btn ghost" onclick={() => watches.move(row.id, row.transferTo!)}>Retry move</button>
						</span>
					{/if}
				</div>
			{:else if landed}
				<div class="move-note ok in-row" role="status" data-testid="watch-move"><CircleCheck size={14} class="note-icon" aria-hidden="true" />Moved to {workerName(move.target)}.</div>
			{:else if move?.phase === 'uncertain'}
				<div class="move-note warn in-row" role="status" data-testid="watch-move">
					<TriangleAlert size={14} class="note-icon" aria-hidden="true" />
					<span><b>Move to {workerName(move.target)} not confirmed.</b> No answer came back, so it may not have finished. Retry the same move; it never runs on two workers.</span>
					<span class="note-actions">
						<button type="button" class="btn ghost" onclick={() => watches.dismissMove(row.id)}>Dismiss</button>
						<button type="button" class="btn ghost strong" onclick={() => watches.move(row.id, move.target)}>Retry move</button>
					</span>
				</div>
			{:else if move?.phase === 'failed'}
				<div class="move-note error in-row" role="alert" data-testid="watch-move">
					<CircleX size={14} class="note-icon" aria-hidden="true" />
					<span><b>Couldn't move to {workerName(move.target)}.</b> {move.message}</span>
					<span class="note-actions">
						<button type="button" class="btn ghost" onclick={() => watches.dismissMove(row.id)}>Dismiss</button>
						<button type="button" class="btn ghost strong" onclick={() => watches.move(row.id, move.target)}>Try again</button>
					</span>
				</div>
			{:else if place.worker && !place.worker.online}
				<div class="move-note muted in-row" role="status"><CloudOff size={14} class="note-icon" aria-hidden="true" />{place.worker.name} is offline. This is its last synced state; Pause, Stop and Move come back when it does.</div>
			{/if}
		{/if}
		{#if movingWatch === row.key && canMove && !lock}
			<WatchWorkerPicker
				label="Move {row.name} to"
				title="Move to another worker"
				{size}
				options={moveChoices(place)}
				confirmLabel="Move"
				note="It pauses on {placeName ?? 'this worker'} first and runs nowhere else until the new worker takes it over. If the move can't be confirmed, it stays paused until you retry."
				onPick={(id) => moveWatchTo(row, id)}
				onCancel={() => (movingWatch = null)}
			/>
		{/if}
		{#if confirmingWatch === row.key && row.canStop}
			<div class="confirm in-row" role="alertdialog" aria-label="Stop watch {row.name}">
				<span>Stop this watch for good? To watch again, ask for a new one.</span>
				<button type="button" class="btn ghost" onclick={() => (confirmingWatch = null)}>Keep</button>
				<button type="button" class="btn danger" onclick={() => stopWatch(row)}>Stop watch</button>
			</div>
		{/if}
	</li>
{/snippet}

<!-- ── Where new watches run (the owner's preference, synced) ───────────── -->
{#snippet preferenceButton(size: 'compact' | 'roomy')}
	{#if showPreference}
		<button
			type="button"
			class="pref-btn"
			class:problem={!!preference.problem}
			aria-expanded={prefOpen === size}
			aria-label="New watches run on: {preference.label}. Change"
			title={preference.problem ?? 'Where new watches run'}
			onclick={() => togglePreference(size)}
		>
			<span class="pref-lead">{size === 'roomy' ? 'New watches:' : 'New:'}</span>
			<span class="pref-value">{preference.label}</span>
			<ChevronDown size={12} class={prefOpen === size ? 'pref-chev open' : 'pref-chev'} aria-hidden="true" />
		</button>
	{/if}
{/snippet}

{#snippet preferencePicker(size: 'compact' | 'roomy')}
	{#if showPreference && prefOpen === size}
		<WatchWorkerPicker
			label="Where new watches run"
			title="Where new watches run"
			{size}
			options={preferenceChoices}
			current={preferenceCurrent}
			problem={preference.problem}
			error={prefError}
			busyId={prefBusy}
			note="Applies to watches created from now on, on every device. Existing watches stay where they are; use Move for those."
			onPick={choosePreference}
			onCancel={() => (prefOpen = null)}
		/>
	{/if}
{/snippet}

{#snippet watchGroup(list: WatchListRow[], size: 'compact' | 'roomy')}
	{#if list.length}
		<section class="group" aria-labelledby="{titleId}-watches-{size}">
			<div class="group-head watch-head">
				<h3 class="group-title" id="{titleId}-watches-{size}">
					<span>Watches</span> <span class="group-count">{list.filter((r) => r.state !== 'stopped').length}</span>
				</h3>
				{@render preferenceButton(size)}
			</div>
			{@render preferencePicker(size)}
			<ul class="rows" role="list">
				{#each list as row (row.key)}
					{@render watchView(row, size)}
				{/each}
			</ul>
		</section>
	{/if}
{/snippet}

<!-- ── The wake-up a resting chat waits for ─────────────────────────────── -->
{#snippet wakeGroup(size: 'compact' | 'roomy')}
	{#if wakeAt}
		<section class="group" aria-labelledby="{titleId}-wake-{size}">
			<h3 class="group-head" id="{titleId}-wake-{size}"><span>Scheduled</span> <span class="group-count">1</span></h3>
			<ul class="rows" role="list">
				<li class="row size-{size}" data-row="wake">
					<div class="row-inner">
						<span class="row-icon" aria-hidden="true"><AlarmClock size={size === 'roomy' ? 16 : 13} strokeWidth={1.8} /></span>
						<span class="row-name"><span class="name-text">{WAKE_NAME}</span></span>
						<span class="row-meta"><b class="meta-time" title={new Date(wakeAt).toLocaleString()}>{wakeWord(wakeAt, now)}</b></span>
						<span class="row-actions">
							{#if cancellingWake}
								<span class="icon-btn stop busy" role="status" aria-label="Cancelling the wake-up"><LoaderCircle size={size === 'roomy' ? 17 : 13} class="spin" /></span>
							{:else if chatRow?.controllable !== false}
								<button type="button" class="icon-btn stop" title="Cancel wake-up" aria-label="Cancel wake-up" disabled={!$actionsAllowed} onclick={cancelWake}><X size={size === 'roomy' ? 18 : 13} strokeWidth={2.5} /></button>
							{/if}
						</span>
					</div>
				</li>
			</ul>
		</section>
	{/if}
{/snippet}

{#snippet groupView(label: string, list: RunRow[], size: 'compact' | 'roomy', groupId: string)}
	{#if list.length}
		<section class="group" aria-labelledby="{titleId}-{groupId}-{size}">
			<h3 class="group-head" id="{titleId}-{groupId}-{size}">
				<span>{label}</span> <span class="group-count">{list.filter((r) => r.state !== 'stopped').length}</span>
			</h3>
			<ul class="rows" role="list">
				{#each list as row (row.key)}
					{@render rowView(row, size)}
				{/each}
			</ul>
		</section>
	{/if}
{/snippet}

<!-- ── The full list as a modal ──────────────────────────────────────────── -->
{#snippet sheet()}
	<div class="rt-layer" class:mobile={mobileShell} use:portal>
		<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
		<div class="rt-scrim" aria-hidden="true" onclick={closeSheet}></div>
		<div
			bind:this={sheetRef}
			class="rt-sheet"
			role="dialog"
			aria-modal="true"
			aria-labelledby="{titleId}-title"
			tabindex="-1"
			onkeydown={onSheetKeydown}
		>
			{@render sheetContent(false)}
			{#if sheetStopError}
				<!-- Over the list's foot, so the rows under a finger do not move. -->
				<p class="rt-stop-error" role="alert" data-testid="sheet-stop-error">
					<span>{sheetStopError}</span>
					<button type="button" class="link" onclick={dismissSheetError}>Dismiss</button>
				</p>
			{/if}
		</div>
	</div>
{/snippet}

{#snippet besideButton()}
	{#if canOpenBeside}
		<button type="button" class="icon-btn" title="Open beside the chat" aria-label="Open running tasks beside the chat" onclick={openBeside}><PanelRight size={15} strokeWidth={1.8} aria-hidden="true" /></button>
	{/if}
{/snippet}

{#snippet sheetContent(embedded: boolean)}
	<header class="rt-head">
		<div class="rt-top">
			{#if !embedded}
				<button bind:this={closeRef} type="button" class="icon-btn back" aria-label="Close running tasks" onclick={closeSheet}>
					<ChevronLeft size={20} class="back-arrow" /><X size={18} class="back-x" />
				</button>
			{/if}
			<div class="rt-title">
				{#if !embedded}<h2 id="{titleId}-title">Running tasks</h2>{/if}
				<p aria-live="polite">{counts.running ? `${counts.running} running · ${fullSummary}` : fullSummary}</p>
			</div>
			{@render besideButton()}
			<button
				type="button"
				class="stop-all"
				disabled={stopScope.length === 0 || confirmingAll}
				aria-label="Stop all{stopScope.length ? `: ${plural(stopScope.length, 'task')}` : ''}"
				onclick={() => (confirmingAll = true)}
			>Stop all</button>
		</div>
		{#if confirmingAll}
			<div class="confirm" role="alertdialog" aria-labelledby="{titleId}-confirm">
				<span id="{titleId}-confirm">{stopAllQuestion(stopScope.length, filter, stopScope.filter((r) => r.type === 'chat').length)}</span>
				<button type="button" class="btn ghost" onclick={() => (confirmingAll = false)}>Cancel</button>
				<button type="button" class="btn danger" onclick={stopAll}>Stop {stopScope.length}</button>
			</div>
		{/if}
		<label class="rt-search">
			<Search size={16} aria-hidden="true" />
			<input type="search" placeholder="Search tasks" aria-label="Search tasks" bind:value={query} autocomplete="off" />
			{#if query}
				<button type="button" class="clear" aria-label="Clear search" onclick={() => (query = '')}><X size={14} /></button>
			{/if}
		</label>
		<div class="rt-chips" role="group" aria-label="Show" class:four={filters.length > 3}>
			{#each filters as f (f.id)}
				<button
					type="button"
					class="chip"
					aria-pressed={filter === f.id}
					aria-label="{f.label}, {filterCount(f.id)}"
					onclick={() => pickFilter(f.id)}
				><span class="chip-label">{f.label}</span><span class="chip-count">{filterCount(f.id)}</span></button>
			{/each}
		</div>
	</header>
	<div class="rt-list" class:has-error={!!sheetStopError}>
		{#if swarmError && sessionSwarms.length}
			<p class="rt-warn" role="status">Swarm status could not be refreshed. <button type="button" class="link" onclick={() => sessionId && swarms.hydrate(sessionId)}>Retry</button></p>
		{/if}
		{#if $watches.error}
			<!-- Shown even with no rows: a failed first load must not read as "no watches". -->
			<p class="rt-warn" role="status" data-testid="watches-error">
				{watchesUnknown ? 'Watches could not be loaded.' : 'Watches could not be refreshed.'}
				<button type="button" class="link" onclick={() => watches.refresh()}>Retry</button>
			</p>
		{/if}
		{#if shown.length === 0 && !wakeShown && shownWatches.length === 0}
			<div class="rt-empty">
				{#if confirmedEmpty}<CircleCheck size={28} aria-hidden="true" />{/if}
				<p>{emptyMessage}</p>
			</div>
			{#if filter === 'watches' && !watchesUnknown && showPreference}
				<div class="empty-pref">{@render preferenceButton('roomy')}</div>
				<div class="empty-pref-body">{@render preferencePicker('roomy')}</div>
			{/if}
		{:else}
			{@render groupView('Agents', groups.agents, 'roomy', 'agents')}
			{@render groupView('Shell', groups.shell, 'roomy', 'shell')}
			{#if wakeShown}{@render wakeGroup('roomy')}{/if}
			{@render watchGroup(shownWatches, 'roomy')}
		{/if}
		{#if showFinished && sessionId}
			<details class="finished">
				<summary>
					<ChevronDown size={14} class="finished-chev" aria-hidden="true" />
					<span>Finished swarms</span> <span class="group-count">{finishedSwarms}</span>
				</summary>
				<div class="finished-body"><SwarmHistory {sessionId} finishedOnly /></div>
			</details>
		{/if}
	</div>
{/snippet}

{#if variant === 'sheet'}
	{@render sheet()}
{:else if variant === 'page'}
	<!-- svelte-ignore a11y_no_static_element_interactions -->
	<div class="rt-page" class:mobile={mobileShell} onkeydown={onPageKeydown}>
		{@render sheetContent(true)}
	</div>
{:else if hasContent}
	<!-- One look on desktop and phone: a collapsible row under the last reply.
	     The full list (search, filters, swipe to stop) opens from "Show all"
	     here and, on a phone, from the Tasks button under the composer. -->
	<div class="inline" class:touch={mobileShell} data-open={inlineOpen} data-transcript-task-row>
		{#if lead}
			<div class="inline-lead" data-testid="tasks-lead">{@render lead()}</div>
		{/if}
		<div class="inline-divider" aria-hidden="true"></div>
		<div class="inline-head">
			<button type="button" class="inline-toggle" onclick={toggleInline} aria-expanded={inlineOpen}
				data-testid="tasks-toggle" title={inlineOpen ? 'Collapse task list' : 'Show running tasks'}>
				{#if hasRunning}
					<StateIcon state="active" size={14} />
				{:else}
					<span class="watch-mark" aria-hidden="true">{#if wakeAt}<AlarmClock size={12} strokeWidth={2} />{:else}<Eye size={12} strokeWidth={2} />{/if}</span>
				{/if}
				<span class="inline-label">{headLabel}</span>
				<span class="inline-sub">{headSub}</span>
				<ChevronDown size={12} class={inlineOpen ? 'inline-chev open' : 'inline-chev'} aria-hidden="true" />
			</button>
			{#if inlineOpen}
				<span class="inline-tools">
					{@render besideButton()}
					{#if allRowCount > INLINE_CAP}
						<button type="button" class="text-btn" onclick={openOwnSheet} aria-haspopup="dialog">Show all</button>
					{/if}
					{#if counts.running > 1}
						<button type="button" class="text-btn danger" onclick={() => (confirmingAll = true)} disabled={confirmingAll}>Stop all</button>
					{/if}
				</span>
			{/if}
		</div>
		{#if inlineOpen}
			{#if confirmingAll && !ownSheetOpen}
				<div class="confirm compact" role="alertdialog" aria-labelledby="{titleId}-inline-confirm">
					<span id="{titleId}-inline-confirm">{stopAllQuestion(stoppableRows(rows).length, 'all', stoppableRows(rows).filter((r) => r.type === 'chat').length)}</span>
					<button type="button" class="btn ghost" onclick={() => (confirmingAll = false)}>Cancel</button>
					<button type="button" class="btn danger" onclick={() => { filter = 'all'; query = ''; void stopAll(); }}>Stop {stoppableRows(rows).length}</button>
				</div>
			{/if}
			<div class="inline-body" class:capped={inlineLineCount > INLINE_CAP}>
				{@render groupView('Agents', inlineGroups.agents, 'compact', 'agents')}
				{@render groupView('Shell', inlineGroups.shell, 'compact', 'shell')}
				{@render wakeGroup('compact')}
				{@render watchGroup(watchRows, 'compact')}
				{#if prefOnly}
					<!-- No watch is live, but where new ones run is set: keep it changeable. -->
					<section class="group" aria-labelledby="{titleId}-watches-empty">
						<div class="group-head watch-head">
							<h3 class="group-title" id="{titleId}-watches-empty"><span>Watches</span> <span class="group-count">0</span></h3>
							{@render preferenceButton('compact')}
						</div>
						{@render preferencePicker('compact')}
						<p class="empty-watch-note">No watches. Ask any chat to watch something for you.</p>
					</section>
				{/if}
			</div>
		{/if}
	</div>
{/if}

{#if variant === 'inline' && ownSheetOpen}
	{@render sheet()}
{/if}

<style>
	/* ── Shared row ─────────────────────────────────────────────────────────── */
	.rows, .members { list-style: none; margin: 0; padding: 0; }
	.row { position: relative; min-width: 0; }
	.row-inner, .member {
		position: relative;
		display: grid;
		grid-template-columns: auto minmax(0, 1fr) auto auto;
		align-items: center;
		min-width: 0;
		background: var(--background);
	}
	.row-icon {
		display: grid;
		place-items: center;
		flex: none;
		border-radius: calc(var(--radius, 0.75rem) * 0.6);
		background: var(--muted);
		/* Every row type takes the theme's primary; the glyph (bot, terminal,
		   workflow) tells them apart, not a fixed tool colour. */
		color: var(--primary);
	}
	.row-name {
		display: flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
		color: var(--foreground);
		font-weight: 500;
	}
	.row-name.mono .name-text { font-family: var(--font-mono); }
	.name-text { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.as-button {
		border: 0;
		background: transparent;
		padding: 0;
		font: inherit;
		text-align: left;
		cursor: pointer;
		border-radius: 6px;
	}
	@media (hover: hover) {
		.as-button:hover .name-text { text-decoration: underline; text-underline-offset: 2px; }
	}
	.swarm-count {
		flex: none;
		font-size: 0.6875rem;
		font-weight: 600;
		font-variant-numeric: tabular-nums;
		color: var(--primary);
		background: color-mix(in oklch, var(--primary) 14%, transparent);
		padding: 0 6px;
		border-radius: 999px;
		line-height: 1.6;
	}
	.row :global(.swarm-chev) { flex: none; color: var(--muted-foreground); transition: transform 0.16s ease; }
	.row :global(.swarm-chev.open) { transform: rotate(180deg); }
	.row-meta {
		display: flex;
		flex-direction: column;
		align-items: flex-end;
		min-width: 0;
		max-width: 9rem;
		font-variant-numeric: tabular-nums;
		color: var(--muted-foreground);
		line-height: 1.25;
		text-align: right;
	}
	.meta-time { font-weight: 550; color: var(--foreground); white-space: nowrap; }
	.paused-note {
		margin: 0 0 4px 28px;
		font-size: 0.75rem;
		line-height: 1.3;
		color: var(--muted-foreground);
	}
	.size-roomy .paused-note { margin-left: 44px; font-size: 0.8125rem; }
	/* What a wait is doing: last activity, and a swarm's members as they end. */
	.activity-note, .ended { margin: 0 8px 4px 28px; font-size: 0.6875rem; color: var(--muted-foreground); font-variant-numeric: tabular-nums; }
	.activity-note.quiet { color: color-mix(in oklab, var(--warning) 72%, var(--foreground)); }
	.ended { list-style: none; padding: 0; }
	.ended li { display: flex; align-items: center; gap: 6px; min-width: 0; line-height: 1.6; }
	.ended-when { flex: none; }
	.size-roomy .activity-note, .size-roomy .ended { margin: 0 12px 8px 44px; font-size: 0.8125rem; }
	.meta-worker { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.is-stopped .meta-time { color: var(--muted-foreground); font-weight: 500; }
	.is-stopped .row-name, .is-stopped .row-icon { opacity: 0.6; }
	.is-stopping .row-name { opacity: 0.7; }
	.row-actions { display: flex; align-items: center; }
	.icon-btn {
		display: grid;
		place-items: center;
		border: 0;
		background: transparent;
		color: var(--muted-foreground);
		border-radius: calc(var(--radius, 0.75rem) * 0.6);
		cursor: pointer;
		padding: 0;
		transition: background-color 0.12s ease, color 0.12s ease;
	}
	.icon-btn:hover { background: var(--hover-overlay); color: var(--foreground); }
	/* Stop is a plain x: quiet at rest, destructive on hover (as before #1826). */
	.icon-btn.stop:hover { background: color-mix(in oklch, var(--destructive) 12%, transparent); color: var(--destructive); }
	.icon-btn.busy { cursor: default; color: var(--muted-foreground); }
	.icon-btn.busy:hover { background: transparent; }
	.icon-btn:focus-visible, .as-button:focus-visible, .chip:focus-visible, .stop-all:focus-visible,
	.btn:focus-visible, .text-btn:focus-visible, .inline-toggle:focus-visible,
	.clear:focus-visible, .link:focus-visible {
		outline: 2px solid var(--ring);
		outline-offset: -2px;
	}
	.icon-slot { display: block; }
	.icon-btn :global(.spin) { animation: rt-spin 0.9s linear infinite; }
	@keyframes rt-spin { to { transform: rotate(360deg); } }

	/* Members of a swarm */
	.members { border-left: 1px solid var(--border); }
	.member[data-status='failed'] .meta-time { color: var(--destructive); }
	.member:not([data-status='running']) .meta-time { font-weight: 500; color: var(--muted-foreground); }
	/* The model a subagent runs on (#1827). Inline on the name line, so the
	   row keeps its height when the label arrives; the name gives way. */
	.model-chip {
		flex: none;
		max-width: 45%;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		font-size: 0.6875rem;
		font-weight: 500;
		line-height: 1.5;
		padding: 0 6px;
		border: 1px solid var(--border);
		border-radius: 999px;
		color: var(--muted-foreground);
		font-variant-numeric: tabular-nums;
	}
	.size-compact .model-chip { font-size: 0.625rem; padding: 0 5px; }
	.member-agent { flex: none; max-width: 40%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 400; font-size: 0.92em; color: var(--muted-foreground); }
	.member-empty { color: var(--muted-foreground); }

	/* Confirms */
	.confirm {
		display: grid;
		grid-template-columns: minmax(0, 1fr) auto auto;
		align-items: center;
		gap: 8px;
		border-radius: var(--radius, 0.75rem);
		background: color-mix(in oklab, var(--destructive) 10%, var(--background));
		border: 1px solid color-mix(in oklab, var(--destructive) 40%, var(--border));
		font-weight: 600;
		color: var(--foreground);
	}
	.btn {
		border-radius: calc(var(--radius, 0.75rem) * 0.7);
		font: inherit;
		font-weight: 600;
		cursor: pointer;
		white-space: nowrap;
		border: 1px solid var(--border);
		background: transparent;
		color: var(--foreground);
	}
	.btn.ghost:hover { background: var(--hover-overlay); }
	.btn.danger { background: var(--destructive); border-color: var(--destructive); color: var(--destructive-foreground); }
	.btn.danger:hover { filter: brightness(1.08); }

	/* ── Compact (desktop inline) ───────────────────────────────────────────── */
	.inline { flex-shrink: 0; font-size: 0.75rem; color: var(--muted-foreground); }
	/* The status line's slot: TurnActivity's own row height, held whether or
	   not the line shows, so it coming and going moves nothing. */
	.inline-lead { min-height: 30px; margin-bottom: 6px; }
	/* One plain rule: the tasks are their own area, not the live work's last row. */
	.inline-divider {
		height: 1px;
		margin-bottom: 10px;
		background: color-mix(in oklch, var(--border) 85%, transparent);
	}
	.inline-head { display: flex; align-items: center; gap: 8px; min-width: 0; }
	.inline-toggle {
		display: inline-flex;
		align-items: center;
		gap: 8px;
		min-width: 0;
		padding: 2px 4px;
		margin-left: -4px;
		border: 0;
		background: transparent;
		font: inherit;
		color: inherit;
		cursor: pointer;
		border-radius: 6px;
		transition: color 0.12s ease, background 0.12s ease;
	}
	.inline-toggle:hover { color: var(--foreground); background: var(--hover-overlay); }
	.inline-label { font-weight: 500; white-space: nowrap; color: var(--foreground); }
	.inline-sub { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
	.inline :global(.inline-chev) { flex: none; opacity: 0.7; transform: rotate(-90deg); transition: transform 0.15s ease; }
	.inline :global(.inline-chev.open) { transform: none; }
	.inline-tools { display: flex; align-items: center; gap: 2px; margin-left: auto; flex: none; }
	.text-btn {
		border: 0;
		background: transparent;
		font: inherit;
		font-weight: 500;
		color: var(--muted-foreground);
		padding: 2px 6px;
		border-radius: 6px;
		cursor: pointer;
	}
	.text-btn:hover:not(:disabled) { color: var(--foreground); background: var(--hover-overlay); }
	.text-btn.danger:hover:not(:disabled) { color: var(--destructive); background: color-mix(in oklch, var(--destructive) 10%, transparent); }
	.text-btn:disabled { opacity: 0.5; cursor: default; }
	.confirm.compact { margin: 6px 0 2px; padding: 4px 4px 4px 10px; font-size: 0.75rem; }
	.confirm.compact .btn { padding: 3px 10px; }
	.inline-body { margin-top: 4px; padding-left: 4px; }
	.inline-body.capped {
		max-height: 15.5rem;
		overflow-y: auto;
		overscroll-behavior: contain;
		border: 1px solid var(--border-subtle, var(--border));
		border-radius: calc(var(--radius, 0.75rem) * 0.8);
		padding: 2px 6px 4px;
	}
	.inline .group-head {
		display: flex;
		gap: 6px;
		margin: 6px 0 2px;
		font-size: 0.65625rem;
		font-weight: 600;
		letter-spacing: 0.04em;
		text-transform: uppercase;
		color: var(--muted-foreground);
	}
	.inline .group-count { font-variant-numeric: tabular-nums; opacity: 0.8; }
	.inline .group:first-child .group-head { margin-top: 2px; }
	.inline-body.capped .group-head { position: sticky; top: 0; z-index: 1; background: var(--background); padding-top: 4px; margin-top: 0; }
	.size-compact.row .row-inner, .member.size-compact {
		grid-template-columns: 20px minmax(0, 1fr) auto auto;
		gap: 8px;
		min-height: 28px;
		background: transparent;
	}
	.size-compact .row-icon { width: 20px; height: 20px; }
	.size-compact .row-name { font-size: 0.75rem; }
	.size-compact .row-meta { flex-direction: row-reverse; gap: 6px; align-items: baseline; max-width: 14rem; font-size: 0.6875rem; }
	.size-compact .meta-worker::after { content: '·'; margin-left: 6px; opacity: 0.6; }
	.size-compact .meta-time { font-weight: 500; }
	.size-compact .icon-btn, .size-compact .icon-slot { width: 24px; height: 24px; }
	.size-compact .swarm-count { font-size: 0.625rem; }
	.size-compact .members { margin: 0 0 4px 10px; padding-left: 10px; }
	.size-compact .confirm.in-row { margin: 2px 0 4px 28px; padding: 4px 4px 4px 10px; font-size: 0.75rem; }
	.size-compact .confirm.in-row .btn { padding: 3px 10px; }

	/* ── Phone (mobile shell inline) ───────────────────────────────────────── */
	/* The same row as desktop; only the tap targets grow so a thumb can hit
	   the toggle, Stop all and each row's actions. */
	.inline.touch .inline-toggle { min-height: 36px; padding: 4px 6px; margin-left: -6px; }
	.inline.touch .text-btn { min-height: 36px; padding: 4px 10px; }
	.inline.touch .size-compact.row .row-inner, .inline.touch .member.size-compact { min-height: 36px; }
	.inline.touch .size-compact .icon-btn, .inline.touch .size-compact .icon-slot { width: 32px; height: 32px; }
	/* A phone-width row gives the task's name the room; the worker it runs on
	   is in the full list (the Tasks button under the composer). Watches keep theirs. */
	@media (max-width: 520px) {
		.inline.touch .row:not(.watch) .meta-worker { display: none; }
	}

	/* ── Sheet ─────────────────────────────────────────────────────────────── */
	.rt-layer { position: fixed; inset: 0; z-index: 170; display: flex; align-items: center; justify-content: center; }
	.rt-scrim { position: absolute; inset: 0; background: var(--modal-overlay, rgb(0 0 0 / 0.5)); animation: rt-fade 0.18s ease; }
	.rt-sheet {
		position: relative;
		display: flex;
		flex-direction: column;
		width: min(560px, calc(100vw - 32px));
		height: min(720px, calc(100dvh - 64px));
		background: var(--background);
		color: var(--foreground);
		border: 1px solid var(--border-strong, var(--border));
		border-radius: calc(var(--radius, 0.75rem) * 1.3);
		box-shadow: var(--shadow-l);
		overflow: hidden;
		outline: none;
		animation: rt-pop 0.2s cubic-bezier(0.2, 0.7, 0.2, 1);
	}
	.rt-head {
		flex: none;
		display: flex;
		flex-direction: column;
		gap: 8px;
		padding: 6px 12px 10px 6px;
		border-bottom: 1px solid var(--border-subtle, var(--border));
		background: var(--background);
	}
	.rt-top { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto; align-items: center; gap: 6px; }
	.back { width: 44px; height: 44px; color: var(--foreground); }
	.rt-sheet :global(.back-arrow) { display: none; }
	.rt-title { min-width: 0; }
	.rt-title h2 { margin: 0; font-size: 1rem; font-weight: 600; line-height: 1.3; }
	.rt-title p { margin: 0; font-size: 0.75rem; color: var(--muted-foreground); font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	/* Compact pill; the ::before extends the hit area to 44px. */
	.stop-all {
		position: relative;
		height: 32px;
		padding: 0 12px;
		border-radius: 999px;
		border: 1px solid color-mix(in oklch, var(--destructive) 45%, transparent);
		background: transparent;
		color: var(--destructive);
		font: inherit;
		font-size: 0.8125rem;
		font-weight: 600;
		white-space: nowrap;
		cursor: pointer;
	}
	.stop-all::before { content: ''; position: absolute; inset: -6px -2px; }
	.stop-all:hover:not(:disabled) { background: color-mix(in oklch, var(--destructive) 10%, transparent); }
	.stop-all:disabled { opacity: 0.45; cursor: not-allowed; }
	.rt-head .confirm { margin-left: 6px; padding: 6px 6px 6px 12px; font-size: 0.875rem; }
	.rt-head .confirm .btn { min-height: 40px; padding: 0 14px; font-size: 0.8125rem; }
	.rt-search {
		display: flex;
		align-items: center;
		gap: 8px;
		min-height: 44px;
		margin-left: 6px;
		padding: 0 6px 0 12px;
		border-radius: var(--radius, 0.75rem);
		border: 1px solid var(--border);
		background: var(--card);
		color: var(--muted-foreground);
	}
	.rt-search:focus-within { border-color: var(--ring); }
	.rt-search input { flex: 1; min-width: 0; border: 0; outline: 0; background: transparent; color: var(--foreground); font: inherit; font-size: 0.9375rem; }
	.rt-search input::-webkit-search-cancel-button { display: none; }
	.clear { display: grid; place-items: center; width: 32px; height: 32px; border: 0; border-radius: 50%; background: transparent; color: var(--muted-foreground); cursor: pointer; }
	.clear:hover { background: var(--hover-overlay); color: var(--foreground); }
	/* Three equal columns: never overflow, label and count never run together. */
	.rt-chips {
		display: grid;
		grid-template-columns: repeat(3, minmax(0, 1fr));
		gap: 4px;
		margin-left: 6px;
		padding: 3px;
		border-radius: var(--radius, 0.75rem);
		background: var(--card);
		border: 1px solid var(--border-subtle, var(--border));
	}
	/* With Watches, columns size to their labels first: at 320px "All" gives
	   "Watches" the room it needs instead of four equal, truncated cells. */
	.rt-chips.four { grid-template-columns: repeat(4, minmax(max-content, 1fr)); }
	.rt-chips.four .chip { padding: 0 4px; gap: 4px; }
	.chip {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 6px;
		min-width: 0;
		min-height: 38px;
		padding: 0 6px;
		border: 0;
		border-radius: calc(var(--radius, 0.75rem) * 0.7);
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 0.8125rem;
		cursor: pointer;
	}
	.chip:hover { color: var(--foreground); }
	.chip[aria-pressed='true'] { background: var(--accent); color: var(--foreground); font-weight: 600; box-shadow: inset 0 0 0 1px var(--border-strong, var(--border)); }
	.chip-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
	.chip-count { flex: none; min-width: 1.5em; padding: 0 5px; border-radius: 999px; background: var(--muted); font-size: 0.6875rem; font-weight: 600; font-variant-numeric: tabular-nums; line-height: 1.6; text-align: center; }
	.chip[aria-pressed='true'] .chip-count { background: color-mix(in oklch, var(--primary) 18%, transparent); color: var(--primary); }
	.rt-list { flex: 1; min-height: 0; overflow-y: auto; overscroll-behavior: contain; padding-bottom: calc(16px + env(safe-area-inset-bottom, 0px)); }
	.rt-warn { margin: 8px 16px 0; font-size: 0.75rem; color: var(--warning); }
	/* Room to scroll the last row out from under the error card. */
	.rt-list.has-error { padding-bottom: calc(112px + env(safe-area-inset-bottom, 0px)); }
	.rt-stop-error {
		position: absolute;
		left: 12px;
		right: 12px;
		bottom: calc(12px + env(safe-area-inset-bottom, 0px));
		display: flex;
		align-items: flex-start;
		gap: 12px;
		margin: 0;
		padding: 10px 12px;
		border-radius: var(--radius, 0.75rem);
		background: color-mix(in oklab, var(--destructive) 10%, var(--background));
		border: 1px solid color-mix(in oklab, var(--destructive) 40%, var(--border));
		box-shadow: var(--shadow-l);
		color: var(--destructive);
		font-size: 0.8125rem;
		line-height: 1.4;
	}
	.rt-stop-error span { flex: 1; min-width: 0; }
	.rt-stop-error .link { flex: none; color: var(--foreground); }
	.link { border: 0; background: transparent; color: var(--primary); font: inherit; font-weight: 600; cursor: pointer; padding: 0; text-decoration: underline; }
	.finished { border-top: 1px solid var(--border-subtle, var(--border)); }
	.finished summary {
		display: flex;
		align-items: center;
		gap: 8px;
		min-height: 44px;
		padding: 0 16px;
		list-style: none;
		cursor: pointer;
		font-size: 0.78125rem;
		font-weight: 600;
		color: var(--muted-foreground);
	}
	.finished summary::-webkit-details-marker { display: none; }
	.finished summary:hover { color: var(--foreground); }
	.finished summary:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
	.finished :global(.finished-chev) { transform: rotate(-90deg); transition: transform 0.15s ease; }
	.finished[open] :global(.finished-chev) { transform: none; }
	.finished-body { padding: 0 10px 12px; }
	.rt-empty { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 48px 24px; color: var(--muted-foreground); text-align: center; font-size: 0.875rem; }
	.rt-empty p { margin: 0; overflow-wrap: anywhere; }
	.rt-empty :global(svg) { color: var(--success); }
	.rt-list .group-head {
		position: sticky;
		top: 0;
		z-index: 2;
		display: flex;
		align-items: center;
		gap: 8px;
		margin: 0;
		padding: 10px 16px 6px;
		background: var(--background);
		border-bottom: 1px solid var(--border-subtle, var(--border));
		font-size: 0.78125rem;
		font-weight: 600;
		color: var(--foreground);
	}
	.rt-list .group-count { color: var(--muted-foreground); font-variant-numeric: tabular-nums; }
	.size-roomy.row { overflow: hidden; border-bottom: 1px solid var(--border-subtle, var(--border)); }
	/* One grid cell for the row and the Stop background it slides off, so that
	   background is exactly as tall; notes under the row have their own lines. */
	.size-roomy.row:not(.watch) { display: grid; grid-template-columns: minmax(0, 1fr); }
	.size-roomy.row:not(.watch) > .row-inner, .row-under { grid-area: 1 / 1; }
	.row-under {
		display: flex;
		align-items: center;
		justify-content: flex-end;
		gap: 8px;
		padding-right: 20px;
		background: color-mix(in oklab, var(--destructive) 14%, var(--background));
		color: var(--destructive);
		font-size: 0.8125rem;
		font-weight: 600;
	}
	.row.armed .row-under { background: var(--destructive); color: var(--destructive-foreground); }
	.size-roomy .row-inner, .member.size-roomy {
		grid-template-columns: 28px minmax(0, 1fr) auto auto;
		gap: 10px;
		min-height: 56px;
		padding: 0 6px 0 14px;
		touch-action: pan-y;
		transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1);
	}
	.size-roomy .row-inner.dragging { transition: none; }
	.size-roomy .row-icon { width: 28px; height: 28px; }
	.size-roomy .row-name { font-size: 0.875rem; min-height: 44px; }
	.size-roomy .row-name.mono .name-text { font-size: 0.8125rem; }
	.size-roomy .row-meta { font-size: 0.71875rem; max-width: 6.5rem; }
	.size-roomy .meta-time { font-size: 0.75rem; }
	.size-roomy .icon-btn, .size-roomy .icon-slot { width: 44px; height: 44px; }
	.size-roomy .members { margin: 0 0 6px 27px; }
	.member.size-roomy { min-height: 48px; padding-left: 12px; grid-template-columns: 16px minmax(0, 1fr) auto auto; }
	.member.size-roomy .row-name { font-size: 0.8125rem; font-weight: 500; }
	/* On a phone the member's title gets the row; its agent is in the tooltip. */
	@media (max-width: 520px) {
		.member.size-roomy .member-agent { display: none; }
	}
	.member-empty { padding: 10px 12px; font-size: 0.8125rem; }
	.size-roomy .confirm.in-row { margin: 0 12px 10px 52px; padding: 6px 6px 6px 12px; font-size: 0.8125rem; }
	.size-roomy .confirm.in-row .btn { min-height: 40px; padding: 0 12px; }

	/* ── Watches ───────────────────────────────────────────────────────────── */
	/* Compact rows keep the task grid: name and meta are its cells. */
	.watch-text { display: contents; }
	.state-chip {
		flex: none;
		font-size: 0.6875rem;
		font-weight: 600;
		line-height: 1.5;
		padding: 0 6px;
		border-radius: 999px;
		/* Mixed toward the text colour so small type passes AA on light themes. */
		color: color-mix(in oklab, var(--warning) 72%, var(--foreground));
		background: color-mix(in oklch, var(--warning) 14%, transparent);
	}
	.size-compact .state-chip { font-size: 0.625rem; padding: 0 5px; }
	.size-compact .state-chip.on-meta { display: none; }
	.watch.is-paused .row-icon { color: var(--muted-foreground); }
	.watch.is-paused .meta-time { color: var(--muted-foreground); font-weight: 500; }
	.meta-cost { font-variant-numeric: tabular-nums; }
	/* A long worker name gives way; the cost is never cut to "$1…". */
	.size-compact.watch .meta-cost { flex: none; max-width: none; overflow: visible; }
	.icon-btn.resume { color: var(--primary); }
	.watch-mark { display: grid; place-items: center; flex: none; width: 12px; height: 12px; color: var(--primary); }
	/* Roomy rows (the sheet, phones): name over "Fired 5m ago · $0.42", so
	   three 44px actions still leave the name room at 320px. */
	.size-roomy.watch .row-inner {
		grid-template-columns: 28px minmax(0, 1fr) auto;
		padding-top: 6px;
		padding-bottom: 6px;
	}
	.size-roomy .watch-text { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
	.size-roomy.watch .row-name { min-height: 0; }
	.size-roomy.watch .name-text {
		white-space: normal;
		display: -webkit-box;
		-webkit-line-clamp: 2;
		line-clamp: 2;
		-webkit-box-orient: vertical;
		line-height: 1.3;
		overflow-wrap: anywhere;
	}
	.size-roomy.watch .row-meta { flex-direction: row; align-items: baseline; gap: 6px; max-width: none; text-align: left; }
	.size-roomy.watch .meta-time { font-size: 0.75rem; font-weight: 500; color: var(--muted-foreground); }
	.size-roomy.watch .row-meta .state-chip { align-self: center; }
	.state-chip.on-name.roomy { display: none; }
	/* The cost never truncates; "Fired 2d ago" gives way first. */
	.size-roomy.watch .meta-cost { flex: none; max-width: none; overflow: visible; }
	.size-roomy.watch .meta-time { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	.size-roomy.watch .meta-cost::before { content: '·'; margin-right: 6px; opacity: 0.6; }
	.size-roomy.watch .paused-note { margin: -2px 12px 8px 52px; }
	/* Narrow phones: the name takes the full width (two lines); the meta line
	   and the three 44px actions share the line under it. */
	@media (max-width: 480px) {
		.size-roomy.watch .row-inner {
			grid-template-columns: 28px minmax(0, 1fr) auto;
			grid-template-areas: 'icon name name' 'icon meta actions' 'icon place place';
			row-gap: 0;
			padding-top: 8px;
			padding-bottom: 0;
		}
		.size-roomy .watch-text { display: contents; }
		.size-roomy.watch .row-icon { grid-area: icon; align-self: start; }
		.size-roomy.watch .row-name { grid-area: name; }
		/* With "Open the chat it reports to" beside Pause and Stop on a 320px
		   sheet, the cost wraps under the time rather than cutting it short. */
		.size-roomy.watch .row-meta { grid-area: meta; flex-wrap: wrap; row-gap: 0; }
		.size-roomy.watch .meta-time { flex: none; max-width: 100%; }
		.size-roomy.watch .row-actions { grid-area: actions; }
		.size-roomy.watch .watch-place { grid-area: place; padding-bottom: 8px; }
		.size-roomy.watch .paused-note { margin-top: 0; }
		.size-roomy .move-note { margin-left: 14px; }
		.state-chip.on-name.roomy { display: inline; }
		.size-roomy.watch .row-meta .state-chip.on-meta { display: none; }
		/* "3h ago · $1.87" fits beside three actions at 320px; screen readers
		   still hear "Fired". */
		.size-roomy.watch .fired-word {
			position: absolute;
			width: 1px;
			height: 1px;
			overflow: hidden;
			clip-path: inset(50%);
			white-space: nowrap;
		}
	}
	.meta-when { display: contents; }
	/* Phone widths (web and phone shells), compact rows: the name (up to two
	   lines) shares the first line with the actions (up to four), then
	   "Fired 36m ago · $0.42" gets the full width, wrapping the cost under the
	   time if it must, and the worker a line of its own. Beside four 32px
	   actions at 320px no meta text would fit, whatever it wrapped to. */
	@media (max-width: 520px) {
		.size-compact.watch .row-inner {
			grid-template-columns: 20px minmax(0, 1fr) auto;
			grid-template-areas: 'icon name actions' '. when when' '. place place';
			row-gap: 0;
			padding-top: 2px;
		}
		.size-compact.watch .row-icon { grid-area: icon; }
		.size-compact.watch .row-name { grid-area: name; }
		.size-compact.watch .name-text {
			white-space: normal;
			display: -webkit-box;
			-webkit-line-clamp: 2;
			line-clamp: 2;
			-webkit-box-orient: vertical;
			line-height: 1.3;
			overflow-wrap: anywhere;
		}
		.size-compact.watch .row-meta { display: contents; }
		.size-compact.watch .meta-when {
			grid-area: when;
			display: flex;
			flex-wrap: wrap;
			align-items: baseline;
			column-gap: 6px;
			min-width: 0;
		}
		/* Beside four actions the name needs the chip's room; the meta line has it. */
		.size-compact.watch .state-chip.on-name { display: none; }
		.size-compact.watch .state-chip.on-meta { display: inline; align-self: center; }
		.size-compact.watch .meta-cost::after { content: none; }
		.size-compact.watch .meta-cost::before { content: '·'; margin-right: 6px; opacity: 0.6; }
		.size-compact.watch .meta-place { grid-area: place; min-width: 0; padding-bottom: 4px; }
		.size-compact.watch .meta-place::after { content: none; }
		.size-compact.watch :is(.meta-time, .meta-cost, .meta-place) {
			font-size: 0.6875rem;
			line-height: 1.25;
			text-align: left;
			justify-self: start;
			max-width: 100%;
		}
		.size-compact.watch .row-actions { grid-area: actions; }
	}
	.watch .paused-note { color: color-mix(in oklab, var(--warning) 72%, var(--foreground)); }

	/* ── Watch placement (#565) ────────────────────────────────────────────── */
	/* Tints mix in oklab: oklch drifts the hue toward pink against a hue-0 background. */
	.icon-btn:disabled { opacity: 0.4; cursor: not-allowed; }
	.icon-btn:disabled:hover { background: transparent; color: var(--muted-foreground); }
	.place-dot {
		display: inline-block;
		flex: none;
		width: 6px;
		height: 6px;
		border-radius: 50%;
		border: 1.5px solid var(--muted-foreground);
		vertical-align: middle;
	}
	.place-dot.online { border-color: var(--success); background: var(--success); }
	.place-dot.offline { border-style: dashed; }
	.meta-place { display: inline-flex; align-items: center; gap: 4px; }
	/* Roomy rows: a line of its own under "Fired 3h ago · $1.87". */
	.watch-place {
		display: flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
		font-size: 0.71875rem;
		line-height: 1.4;
		color: var(--muted-foreground);
	}
	.place-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--foreground); font-weight: 500; }
	.place-tier {
		flex: none;
		font-size: 0.65625rem;
		font-weight: 600;
		line-height: 1.5;
		padding: 0 6px;
		border-radius: 999px;
		color: var(--muted-foreground);
		background: var(--muted);
		white-space: nowrap;
	}
	.place-tier.tier-always_on { color: color-mix(in oklab, var(--success) 70%, var(--foreground)); background: color-mix(in oklab, var(--success) 14%, transparent); }
	.place-tier.tier-server { color: var(--primary); background: color-mix(in oklab, var(--primary) 14%, transparent); }
	/* Compact pill; the ::before stretches the touch target to 44px tall. */
	.place-move {
		position: relative;
		display: inline-flex;
		align-items: center;
		gap: 4px;
		flex: none;
		margin-left: auto;
		height: 26px;
		padding: 0 10px;
		border-radius: 999px;
		border: 1px solid var(--border);
		background: transparent;
		color: var(--foreground);
		font: inherit;
		font-size: 0.75rem;
		font-weight: 600;
		cursor: pointer;
		transition: background-color 0.12s ease, border-color 0.12s ease;
	}
	.place-move::before { content: ''; position: absolute; inset: -9px -4px; }
	.place-move:hover:not(:disabled) { background: var(--hover-overlay); border-color: var(--border-strong, var(--border)); }
	.place-move[aria-expanded='true'] { border-color: var(--primary); color: var(--primary); }
	.place-move:disabled { opacity: 0.45; cursor: not-allowed; }
	.place-move:focus-visible, .pref-btn:focus-visible { outline: 2px solid var(--ring); outline-offset: 1px; }
	.watch.is-moving .row-icon { color: var(--warning); }

	/* What a move is doing. Pending carries a moving lane between the two
	   workers; unconfirmed and unfinished are warnings, never a success. */
	.move-note {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 6px 10px;
		line-height: 1.35;
		border-radius: calc(var(--radius, 0.75rem) * 0.7);
		border: 1px solid var(--border-subtle, var(--border));
		color: var(--foreground);
	}
	.move-note > span:not(.lane):not(.note-actions) { flex: 1 1 14rem; min-width: 0; }
	.move-note b { font-weight: 600; }
	.move-note :global(.note-icon) { flex: none; align-self: flex-start; margin-top: 2px; }
	.move-note.warn :global(.note-icon) { color: color-mix(in oklab, var(--warning) 72%, var(--foreground)); }
	.move-note.error :global(.note-icon) { color: var(--destructive); }
	/* Text beside the icon wraps instead of dropping under it. */
	.move-note { flex-wrap: nowrap; }
	.move-note:has(.note-actions), .move-note.pending { flex-wrap: wrap; }
	.move-note:has(.note-actions) > span:first-of-type { flex: 1 1 12rem; }
	.size-compact .move-note { margin: 2px 0 6px 28px; padding: 6px 8px; font-size: 0.75rem; }
	.size-roomy .move-note { margin: 0 12px 10px 52px; padding: 8px 10px; font-size: 0.8125rem; }
	.move-note.pending { background: color-mix(in oklab, var(--primary) 7%, var(--background)); border-color: color-mix(in oklab, var(--primary) 30%, var(--border)); }
	.move-note.warn { background: color-mix(in oklab, var(--warning) 10%, var(--background)); border-color: color-mix(in oklab, var(--warning) 40%, var(--border)); }
	.move-note.warn b { color: color-mix(in oklab, var(--warning) 72%, var(--foreground)); }
	.move-note.error { background: color-mix(in oklab, var(--destructive) 9%, var(--background)); border-color: color-mix(in oklab, var(--destructive) 40%, var(--border)); }
	.move-note.error b { color: var(--destructive); }
	.move-note.ok { color: color-mix(in oklab, var(--success) 70%, var(--foreground)); background: color-mix(in oklab, var(--success) 9%, var(--background)); border-color: color-mix(in oklab, var(--success) 35%, var(--border)); }
	.move-note.muted { color: var(--muted-foreground); border-style: dashed; }
	.note-actions { display: flex; gap: 6px; margin-left: auto; }
	.size-compact .move-note .btn { padding: 3px 10px; }
	.size-roomy .move-note .btn { min-height: 40px; padding: 0 12px; }
	.move-note .btn.strong { border-color: var(--border-strong, var(--border)); }
	.lane {
		display: inline-grid;
		grid-template-columns: auto minmax(28px, 64px) auto;
		align-items: center;
		gap: 6px;
		flex: none;
		max-width: 100%;
		font-weight: 600;
		font-size: 0.92em;
	}
	.lane > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 9rem; }
	.lane i {
		height: 2px;
		border-radius: 2px;
		background: repeating-linear-gradient(90deg, var(--primary) 0 6px, transparent 6px 11px);
		background-size: 11px 2px;
		animation: rt-lane 0.7s linear infinite;
	}
	@keyframes rt-lane { to { background-position: 11px 0; } }

	/* Watches head: the title, and where new watches run. */
	.watch-head { justify-content: space-between; align-items: center; }
	.group-title { display: flex; align-items: baseline; gap: inherit; margin: 0; font: inherit; letter-spacing: inherit; text-transform: inherit; color: inherit; }
	.pref-btn {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		min-width: 0;
		max-width: 65%;
		padding: 2px 6px;
		border: 0;
		border-radius: 6px;
		background: transparent;
		color: var(--muted-foreground);
		font: inherit;
		font-size: 0.6875rem;
		font-weight: 500;
		letter-spacing: normal;
		text-transform: none;
		cursor: pointer;
	}
	.pref-btn:hover { color: var(--foreground); background: var(--hover-overlay); }
	.pref-lead { flex: none; }
	.pref-value { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--foreground); }
	.pref-btn.problem .pref-value { color: color-mix(in oklab, var(--warning) 72%, var(--foreground)); }
	.pref-btn :global(.pref-chev) { flex: none; transition: transform 0.15s ease; }
	.pref-btn :global(.pref-chev.open) { transform: rotate(180deg); }
	.rt-list .pref-btn { min-height: 32px; font-size: 0.75rem; padding: 0 8px; }
	.empty-pref { display: flex; justify-content: center; margin: -32px 16px 8px; }
	.empty-pref-body :global(.picker) { margin: 0 16px 12px; }
	.empty-watch-note { margin: 2px 0 4px 4px; font-size: 0.6875rem; color: var(--muted-foreground); }

	/* Phone: the sheet is a full-height page. */
	.rt-layer.mobile { align-items: stretch; justify-content: stretch; }
	/* In a host page: the host draws the title and Back; the summary line,
	   Stop all, search and filters lead the page. */
	.rt-page { display: flex; flex-direction: column; flex: 1; min-height: 0; color: var(--foreground); }
	/* The host is the phone's sheet: its surface, its 16px inset, and each group
	   an inset card like the Setup and Permissions lists beside it.
	   Everything under .rt-page is :global(): the rows are snippets, and the
	   compiler spent 15s proving these rules can reach them (8s -> 23s for
	   this file). .rt-page itself stays scoped, so nothing leaks out of the
	   page, but a global rule does reach the components rendered inside it
	   (SwarmHistory's cards): name this file's own elements exactly. */
	.rt-page :global(.rt-head) { padding: 0 16px 12px; border-bottom: 0; background: transparent; }
	.rt-page :global(.rt-top) { grid-template-columns: minmax(0, 1fr) auto; }
	.rt-page :global(.rt-search) { margin-left: 0; }
	.rt-page :global(.rt-list) { padding: 0 16px calc(16px + env(safe-area-inset-bottom, 0px)); }
	.rt-page :global(.rt-warn) { margin: 0 0 10px; }
	.rt-page :global(.rt-list :is(.group, .finished)) {
		margin-bottom: 16px;
		overflow: hidden;
		border: 1px solid var(--border);
		border-radius: var(--mcp-row-radius, var(--radius));
		background: var(--card);
	}
	.rt-page :global(.rt-list .group-head) { position: static; padding: 10px 14px 8px; background: transparent; }
	.rt-page :global(.rt-list .group > :last-child) { border-bottom: 0; }
	.rt-page :global(.finished > summary) { padding: 0 14px; }
	/* The filter is the sheets' segmented control: a grey tray, a card-coloured
	   selected segment with a hairline, flush with the search field. */
	.rt-page :global(.rt-chips) {
		gap: 3px;
		margin-left: 0;
		border-color: var(--border);
		border-radius: calc(var(--radius, 0.75rem) * 0.9);
		background: var(--muted);
	}
	.rt-page :global(.chip) { border-radius: calc(var(--radius, 0.75rem) * 0.65); font-size: 13.5px; font-weight: 500; }
	.rt-page :global(.chip[aria-pressed='true']) {
		background: var(--segment-selected);
		font-weight: 600;
		box-shadow: 0 0 0 1px color-mix(in oklch, var(--foreground) 16%, transparent);
	}
	.rt-page :global(.chip-count) { background: color-mix(in oklch, var(--foreground) 8%, transparent); }
	/* A task's title takes the row, as a watch's does: the time and the worker
	   share the line under it instead of a column beside it. A swarm keeps its
	   one line: its name is the 44px button that opens its tasks. */
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button))) {
		grid-template-columns: 28px minmax(0, 1fr) auto;
		grid-template-areas: 'icon name actions' 'icon meta actions';
		row-gap: 1px;
		padding-top: 9px;
		padding-bottom: 9px;
	}
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) > .row-icon) { grid-area: icon; }
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) > .row-name) { grid-area: name; min-height: 0; }
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) > .row-actions) { grid-area: actions; }
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) > .row-meta) {
		grid-area: meta;
		flex-direction: row;
		align-items: baseline;
		justify-self: start;
		gap: 6px;
		max-width: 100%;
		text-align: left;
	}
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) .meta-time) { flex: none; font-weight: 500; color: var(--muted-foreground); }
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) .meta-worker) { min-width: 0; }
	.rt-page :global(.size-roomy:not(.watch) > .row-inner:not(:has(> .as-button)) .meta-worker::before) { content: '·'; margin-right: 6px; opacity: 0.6; }
	.rt-layer.mobile .rt-sheet {
		width: 100%;
		height: 100%;
		border: 0;
		border-radius: 0;
		padding-top: env(safe-area-inset-top, 0px);
		animation: rt-slide 0.28s cubic-bezier(0.22, 1, 0.36, 1);
	}
	.rt-layer.mobile .rt-sheet :global(.back-arrow) { display: block; }
	.rt-layer.mobile .rt-sheet :global(.back-x) { display: none; }
	@media (max-width: 700px) {
		.rt-layer { align-items: stretch; justify-content: stretch; }
		.rt-sheet { width: 100%; height: 100%; border: 0; border-radius: 0; padding-top: env(safe-area-inset-top, 0px); animation: rt-slide 0.28s cubic-bezier(0.22, 1, 0.36, 1); }
		.rt-sheet :global(.back-arrow) { display: block; }
		.rt-sheet :global(.back-x) { display: none; }
	}

	@keyframes rt-fade { from { opacity: 0; } to { opacity: 1; } }
	@keyframes rt-pop { from { opacity: 0; transform: translateY(8px) scale(0.985); } to { opacity: 1; transform: none; } }
	@keyframes rt-slide { from { transform: translateX(24px); opacity: 0; } to { transform: none; opacity: 1; } }

	@media (prefers-reduced-motion: reduce) {
		.rt-scrim, .rt-sheet, .rt-layer.mobile .rt-sheet { animation: none; }
		.size-roomy .row-inner, .inline-toggle, .icon-btn, .row :global(.swarm-chev), .inline :global(.inline-chev) { transition: none; }
		.icon-btn :global(.spin) { animation-duration: 2.4s; }
		.lane i { animation: none; }
		.place-move, .pref-btn :global(.pref-chev) { transition: none; }
	}
</style>
