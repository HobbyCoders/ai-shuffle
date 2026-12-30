/**
 * Running tasks as list rows: what RunningTasksList renders (#1816).
 *
 * Built from what the open chat already holds: its running background tasks
 * (the session store's `activeTasks`), its swarm workflows (the swarms store)
 * and its subagent cards (for each agent's transcript). A swarm is ONE row in
 * the Agents group: its own registry task (id = swarm id) and its members'
 * tasks fold into it instead of showing as separate rows. Chats it started
 * with StartSession that still work are rows in the Agents group too.
 */
import type { ChatMessage, Task } from '$lib/stores/types';
import { isSwarmActive, type SwarmSnapshot, type SwarmTask } from '$lib/utils/swarm';
import { linkedTranscripts, transcriptForTask, type StartedChat } from '$lib/utils/background-work';
import { taskModel, type TaskModel } from '$lib/utils/task-model';
import { isQueuedSummary } from '$lib/utils/subagent-status';
import { transferTarget } from './watch-placement';

export type RunFilter = 'all' | 'agents' | 'shell' | 'watches';
export type RowState = 'running' | 'stopping' | 'stopped';

export interface SwarmMemberRow {
	key: string;
	id: string;
	title: string;
	agent: string;
	/** The model the member runs on, once its task reports one (#1827). */
	model: TaskModel | null;
	status: SwarmTask['status'];
	/** Registry task id, which the stop endpoint takes. */
	taskId: string | null;
	transcriptSessionId: string | null;
	startedAt: number | null;
	endedAt: number | null;
}

interface RowBase {
	key: string;
	id: string;
	kind: 'agent' | 'shell';
	name: string;
	worker: string;
	startedAt: number | null;
	/** When the row stopped; freezes its elapsed time. */
	endedAt: number | null;
	state: RowState;
}

export interface TaskRow extends RowBase {
	type: 'task';
	agent: string | null;
	/** The model the subagent runs on, as the model pickers name it (#1827). */
	model: TaskModel | null;
	transcriptSessionId: string | null;
	/** Its start still waits for database pressure to clear (#583). */
	queued?: boolean;
}

export interface SwarmRow extends RowBase {
	type: 'swarm';
	kind: 'agent';
	members: SwarmMemberRow[];
	runningMembers: number;
}

/** A full chat this one started (StartSession); Stop interrupts it. */
export interface ChatRow extends RowBase {
	type: 'chat';
	kind: 'agent';
	/** The chat itself (same as `id`). */
	transcriptSessionId: string;
}

export type RunRow = TaskRow | SwarmRow | ChatRow;

/** A row the user stopped from the list, kept so it can read "Stopped". */
export interface StoppedRecord {
	row: RunRow;
	at: number;
}

export interface BuildRowsInput {
	/** Running background tasks (activeTasks). */
	tasks: readonly Task[];
	swarms: readonly SwarmSnapshot[];
	messages: readonly ChatMessage[];
	/** Chats this one started that are still working. */
	chats?: readonly StartedChat[];
	/** Row keys whose stop is in flight or confirmed but not yet off the list. */
	stopping?: ReadonlySet<string>;
	/** Rows the user stopped, by key. */
	stopped?: Readonly<Record<string, StoppedRecord>>;
	/** The chat's worker, for tasks that run where the chat runs. */
	defaultWorker: string;
}

function time(value: string | null | undefined): number | null {
	if (!value) return null;
	const ms = Date.parse(value);
	return Number.isNaN(ms) ? null : ms;
}

function plain(text: string | null | undefined): string {
	return (text ?? '').replace(/\s+/g, ' ').trim();
}

const RAN_ON = /Ran on ([^.]+)\./;

/** The worker a task runs on: its own label, a stop note's, or the chat's. */
export function taskWorker(task: Pick<Task, 'worker' | 'summary'>, defaultWorker: string): string {
	const named = plain(task.worker?.name);
	if (named) return named;
	const fromNote = task.summary ? RAN_ON.exec(task.summary)?.[1] : undefined;
	return plain(fromNote) || defaultWorker;
}

export const taskKey = (id: string) => `task:${id}`;
export const swarmKey = (id: string) => `swarm:${id}`;
export const chatKey = (id: string) => `chat:${id}`;

export function buildRows({ tasks, swarms, messages, chats, stopping, stopped, defaultWorker }: BuildRowsInput): RunRow[] {
	const linked = linkedTranscripts(messages);
	const running = tasks.filter((t) => t.status === 'running');
	const byId = new Map(running.map((t) => [t.id, t]));
	const consumed = new Set<string>();
	const rows: RunRow[] = [];
	const seen = new Set<string>();

	// A swarm is a row while it is active, or while its own task still runs.
	for (const swarm of swarms) {
		const own = byId.get(swarm.id);
		if (!isSwarmActive(swarm) && !own) continue;
		const key = swarmKey(swarm.id);
		seen.add(key);
		if (own) consumed.add(own.id);
		const members: SwarmMemberRow[] = swarm.tasks.map((member) => {
			const live = member.task_id ? byId.get(member.task_id) : undefined;
			if (member.task_id) consumed.add(member.task_id);
			return {
				key: `${key}:${member.id}`,
				id: member.id,
				title: plain(member.title) || member.id,
				agent: plain(member.agent),
				model: live ? taskModel(live.model) : null,
				status: member.status,
				taskId: member.task_id ?? null,
				transcriptSessionId: member.worker_session_id
					?? (live ? transcriptForTask(live, linked) : null),
				startedAt: time(member.started_at) ?? (live ? time(live.startedAt) : null),
				endedAt: time(member.finished_at)
			};
		});
		const state: RowState = stopping?.has(key) ? 'stopping' : 'running';
		rows.push({
			type: 'swarm',
			key,
			id: swarm.id,
			kind: 'agent',
			name: plain(swarm.title) || 'Swarm',
			worker: own ? taskWorker(own, defaultWorker) : defaultWorker,
			startedAt: time(own?.startedAt) ?? time(swarm.created_at),
			endedAt: null,
			state,
			members,
			runningMembers: members.filter((m) => m.status === 'running').length
		});
	}

	for (const task of running) {
		if (consumed.has(task.id)) continue;
		const key = taskKey(task.id);
		seen.add(key);
		rows.push({
			type: 'task',
			key,
			id: task.id,
			kind: task.kind === 'shell' ? 'shell' : 'agent',
			name: plain(task.subject) || plain(task.summary) || (task.kind === 'shell' ? 'Shell task' : 'Agent task'),
			agent: plain(task.agent) || null,
			model: task.kind === 'shell' ? null : taskModel(task.model),
			worker: taskWorker(task, defaultWorker),
			startedAt: time(task.startedAt),
			endedAt: null,
			state: stopping?.has(key) ? 'stopping' : 'running',
			transcriptSessionId: transcriptForTask(task, linked),
			queued: isQueuedSummary(task.summary)
		});
	}

	// A started chat a task row already opens is not listed twice.
	const covered = new Set<string>();
	for (const row of rows) {
		if (row.type === 'task' && row.transcriptSessionId) covered.add(row.transcriptSessionId);
		if (row.type === 'swarm') for (const m of row.members) if (m.transcriptSessionId) covered.add(m.transcriptSessionId);
	}
	for (const chat of chats ?? []) {
		if (covered.has(chat.id)) continue;
		const key = chatKey(chat.id);
		if (seen.has(key)) continue;
		seen.add(key);
		rows.push({
			type: 'chat',
			key,
			id: chat.id,
			kind: 'agent',
			name: chat.title,
			// A child chat may run elsewhere: name its worker only when known.
			worker: chat.worker ?? '',
			startedAt: chat.startedAt,
			endedAt: null,
			state: stopping?.has(key) ? 'stopping' : 'running',
			transcriptSessionId: chat.id
		});
	}

	// Stopped rows the user stopped here, once they left the running list.
	for (const [key, record] of Object.entries(stopped ?? {})) {
		if (seen.has(key)) continue;
		rows.push({ ...record.row, state: 'stopped', endedAt: record.row.endedAt ?? record.at } as RunRow);
	}

	return rows.sort(compareRows);
}

/** Running first, longest-running first (rows keep their place); stopped last. */
function compareRows(a: RunRow, b: RunRow): number {
	const sa = a.state === 'stopped' ? 1 : 0;
	const sb = b.state === 'stopped' ? 1 : 0;
	if (sa !== sb) return sa - sb;
	return (a.startedAt ?? Infinity) - (b.startedAt ?? Infinity);
}

export function matchesFilter(row: RunRow, filter: RunFilter): boolean {
	if (filter === 'all') return true;
	if (filter === 'watches') return false;
	return filter === 'agents' ? row.kind === 'agent' : row.kind === 'shell';
}

export function matchesQuery(row: RunRow, query: string): boolean {
	const q = query.trim().toLowerCase();
	if (!q) return true;
	const parts = [row.name, row.worker];
	if (row.type === 'task' && row.agent) parts.push(row.agent);
	if (row.type === 'task' && row.model) parts.push(row.model.label);
	if (row.type === 'swarm') for (const m of row.members) parts.push(m.title, m.agent);
	return parts.join(' ').toLowerCase().includes(q);
}

export function visibleRows(rows: readonly RunRow[], filter: RunFilter, query: string): RunRow[] {
	return rows.filter((row) => matchesFilter(row, filter) && matchesQuery(row, query));
}

export function groupRows(rows: readonly RunRow[]): { agents: RunRow[]; shell: RunRow[] } {
	return {
		agents: rows.filter((r) => r.kind === 'agent'),
		shell: rows.filter((r) => r.kind === 'shell')
	};
}

/**
 * Running counts (stopped rows excluded). A swarm counts once, as an agent.
 * `agents` includes started chats (the Agents filter shows them); `chats`
 * counts those alone so the summary can name them.
 */
export function countRows(rows: readonly RunRow[]): { running: number; agents: number; shell: number; chats: number } {
	const live = rows.filter((r) => r.state !== 'stopped');
	return {
		running: live.length,
		agents: live.filter((r) => r.kind === 'agent').length,
		shell: live.filter((r) => r.kind === 'shell').length,
		chats: live.filter((r) => r.type === 'chat').length
	};
}

/** "1 agent", "2 agents", "1 shell task". */
export function plural(n: number, noun: string): string {
	return `${n} ${noun}${n === 1 ? '' : 's'}`;
}

/** "2 agents · 1 chat · 1 shell task", omitting zero parts unless all are zero. */
export function countSummary(counts: { agents: number; shell: number; chats?: number }): string {
	const chats = counts.chats ?? 0;
	const agents = counts.agents - chats;
	const parts: string[] = [];
	if (agents > 0) parts.push(plural(agents, 'agent'));
	if (chats) parts.push(plural(chats, 'chat'));
	if (counts.shell) parts.push(plural(counts.shell, 'shell task'));
	return parts.join(' · ') || 'Nothing running';
}

/** Rows Stop all would stop: the visible ones still running. */
export function stoppableRows(rows: readonly RunRow[]): RunRow[] {
	return rows.filter((r) => r.state === 'running');
}

/**
 * The confirm question, naming how many it stops and what. `chats` of the `n`
 * are started chats, named apart: stopping one interrupts that whole chat.
 */
export function stopAllQuestion(n: number, filter: RunFilter, chats = 0): string {
	const rest = n - chats;
	const noun = filter === 'agents' ? 'agent' : filter === 'shell' ? 'shell task' : 'task';
	const parts = [rest > 0 ? plural(rest, noun) : '', chats > 0 ? plural(chats, 'chat') : ''].filter(Boolean);
	return `Stop ${parts.join(' and ') || plural(0, noun)}?`;
}

/** "45s", "1m 20s", "1h 5m". */
export function formatElapsed(startedAt: number | null, end: number): string {
	if (startedAt === null) return '';
	const secs = Math.max(0, Math.floor((end - startedAt) / 1000));
	if (secs < 60) return `${secs}s`;
	const mins = Math.floor(secs / 60);
	const rem = secs % 60;
	if (mins < 60) return rem ? `${mins}m ${rem}s` : `${mins}m`;
	const hours = Math.floor(mins / 60);
	const remMins = mins % 60;
	return remMins ? `${hours}h ${remMins}m` : `${hours}h`;
}

const MEMBER_STATE: Record<SwarmTask['status'], string> = {
	queued: 'Queued',
	blocked: 'Blocked',
	running: 'Running',
	completed: 'Done',
	failed: 'Failed',
	cancelled: 'Stopped',
	interrupted: 'Stopped'
};

export function memberStateLabel(status: SwarmTask['status']): string {
	return MEMBER_STATE[status] ?? status;
}

/** "just now", "5m ago", "1h ago". */
export function formatAgo(at: number, now: number): string {
	const mins = Math.floor(Math.max(0, now - at) / 60_000);
	if (mins < 1) return 'just now';
	return mins < 60 ? `${mins}m ago` : `${Math.floor(mins / 60)}h ago`;
}

/** How long a row runs before its last activity is worth a line. */
export const ACTIVITY_AFTER_MS = 10 * 60_000;
/** Silence this long reads as a warning (the app's own first check, too). */
export const QUIET_AFTER_MS = 30 * 60_000;

/** Each running agent's last activity, who only waits for background work of
 *  its own, and when that was read. */
export interface ActivityReading {
	times: Readonly<Record<string, number>>;
	waiting: ReadonlySet<string>;
	readAt: number;
}

/**
 * The line that tells a long wait from a lost one, or null while it says
 * nothing useful: a young row, a command, or no reading for it. Silence is
 * measured up to the reading: while reads fail, nobody knows if it goes on.
 * An agent that waits for its own background work is silent by design.
 */
export function activityNote(
	row: RunRow,
	{ times, waiting, readAt }: ActivityReading,
	now: number
): { text: string; quiet: boolean } | null {
	const at = times[row.id];
	if (row.state !== 'running' || row.type === 'chat' || at === undefined) return null;
	if (row.startedAt === null || now - row.startedAt < ACTIVITY_AFTER_MS) return null;
	if (waiting.has(row.id))
		return { text: `Waiting for background work, last activity ${formatAgo(at, now)}`, quiet: false };
	const quiet = readAt - at >= QUIET_AFTER_MS;
	return { text: quiet ? `No activity for ${formatElapsed(at, readAt)}` : `Last activity ${formatAgo(at, now)}`, quiet };
}

/** Members listed under a closed swarm row; the rest are counted. */
const ENDED_SHOWN = 3;

/** A swarm's ended members, newest first: what a closed row lists as they end. */
export function endedMembers(row: SwarmRow): { shown: SwarmMemberRow[]; more: number } {
	const ended = row.members
		.filter((m) => m.endedAt !== null && m.status !== 'running' && m.status !== 'queued')
		.sort((a, b) => (b.endedAt ?? 0) - (a.endedAt ?? 0));
	return { shown: ended.slice(0, ENDED_SHOWN), more: Math.max(0, ended.length - ENDED_SHOWN) };
}

// ── Watches (#371 step 3) ────────────────────────────────────────────────────
// A chat lists the watches it created (`watchesForChat`). A watch whose
// creating chat is gone, or not known, is listed in every chat instead, so it
// can always be paused or stopped. A row says what it watches, when it last
// fired and what it has cost, with Pause (or Resume) and Stop. Stop is
// terminal, so it confirms first.

export type WatchRowState = 'active' | 'paused' | 'stopping' | 'stopped';

export interface WatchListRow {
	type: 'watch';
	key: string;
	id: string;
	name: string;
	state: WatchRowState;
	/** Why it paused itself; only kept while paused. */
	reason: string | null;
	lastFiredAt: number | null;
	costUsd: number;
	/** The chat that made it, which it fires into. */
	sessionId: string | null;
	/** The device that reported it (where it executes) and its install id (#565). */
	placementDeviceId: string | null;
	workerId: string | null;
	/**
	 * Set while a move to that device is unfinished: the row is fenced on its
	 * old worker and does not run; only retrying the move finishes it.
	 */
	transferTo: string | null;
	canPause: boolean;
	canResume: boolean;
	canStop: boolean;
}

export interface WatchSource {
	id: string;
	what?: string | null;
	description?: string | null;
	status: string;
	reason?: string | null;
	last_fired_at?: string | null;
	cost_usd?: number | null;
	creating_session_id?: string | null;
	worker_id?: string | null;
	placement_device_id?: string | null;
	can_pause?: boolean;
	can_stop?: boolean;
}


export const watchKey = (id: string) => `watch:${id}`;

/**
 * Rows for the account's watches: every one not stopped, plus any the owner
 * stopped from this panel (they read "Stopped" until the list closes). Order
 * is the server's (oldest first), so rows keep their place. A chat shows the
 * subset `watchesForChat` picks.
 */
export function buildWatchRows(
	list: readonly WatchSource[],
	{ stopping, stoppedHere }: { stopping?: ReadonlySet<string>; stoppedHere?: ReadonlySet<string> } = {}
): WatchListRow[] {
	const rows: WatchListRow[] = [];
	for (const w of list) {
		const key = watchKey(w.id);
		const stopped = w.status === 'stopped';
		if (stopped && !stoppedHere?.has(w.id)) continue;
		const paused = w.status === 'paused';
		const state: WatchRowState = stopped ? 'stopped' : stopping?.has(key) ? 'stopping' : paused ? 'paused' : 'active';
		const cost = Number(w.cost_usd);
		const transferTo = stopped ? null : transferTarget(w.worker_id);
		const fenced = transferTo !== null;
		rows.push({
			type: 'watch',
			key,
			id: w.id,
			name: plain(w.what) || plain(w.description) || 'Watch',
			state,
			// A fenced row's "Transfer pending" is said by its move note instead.
			reason: paused && !fenced ? plain(w.reason) || null : null,
			lastFiredAt: time(w.last_fired_at),
			costUsd: Number.isFinite(cost) && cost > 0 ? cost : 0,
			sessionId: w.creating_session_id || null,
			placementDeviceId: w.placement_device_id || null,
			workerId: fenced ? null : w.worker_id || null,
			transferTo,
			// The server ignores Pause, Resume and Stop on a fenced row.
			canPause: !fenced && state === 'active' && w.can_pause !== false,
			canResume: !fenced && state === 'paused' && w.can_stop !== false,
			canStop: !fenced && (state === 'active' || state === 'paused') && w.can_stop !== false
		});
	}
	return rows;
}

/**
 * Whether a chat exists on this account: `true` when known to exist, `false`
 * when it is gone or could not be confirmed, `null` while that is still being
 * found out (stores/watch-chats.ts).
 */
export type ChatExists = (chatId: string) => boolean | null;

/**
 * Whether the chat `chatId` lists a watch made by `creatingSessionId`. Its own
 * chat always does. Every chat does when no creating chat is known (a row
 * synced from an offline worker carries none) or when that chat is gone or
 * cannot be confirmed: hiding a watch whose chat is gone would leave nowhere
 * to pause or stop it. Only while its chat's existence is still being looked
 * up is it held back, so a watch whose chat exists does not flash in every chat.
 */
export function listedInChat(
	creatingSessionId: string | null | undefined,
	chatId: string | null | undefined,
	exists: ChatExists
): boolean {
	if (!creatingSessionId) return true;
	if (creatingSessionId === chatId) return true;
	return exists(creatingSessionId) === false;
}

/** The rows the chat `chatId` lists (see `listedInChat`). */
export function watchesForChat<T extends Pick<WatchListRow, 'sessionId'>>(
	rows: readonly T[],
	chatId: string | null | undefined,
	exists: ChatExists
): T[] {
	return rows.filter((row) => listedInChat(row.sessionId, chatId, exists));
}

/**
 * Creating chats to look up: those of other chats' watches that the loaded
 * sessions list (`listed`) does not hold, so it cannot vouch for them.
 */
export function chatsToConfirm(
	rows: readonly Pick<WatchListRow, 'sessionId'>[],
	chatId: string | null | undefined,
	listed: ReadonlySet<string>
): string[] {
	const ids = new Set<string>();
	for (const { sessionId } of rows) {
		if (sessionId && sessionId !== chatId && !listed.has(sessionId)) ids.add(sessionId);
	}
	return [...ids];
}

/**
 * Whether a chat exists, from the loaded sessions list and the looked-up
 * answers: listed means it exists; otherwise the answer, or `null` before one.
 */
export function chatExistsFrom(listed: ReadonlySet<string>, answer: (chatId: string) => boolean | null): ChatExists {
	return (chatId) => (listed.has(chatId) ? true : answer(chatId));
}

export function matchesWatchQuery(row: WatchListRow, query: string): boolean {
	const q = query.trim().toLowerCase();
	if (!q) return true;
	return [row.name, row.reason ?? '', row.state].join(' ').toLowerCase().includes(q);
}

export function visibleWatches(rows: readonly WatchListRow[], filter: RunFilter, query: string): WatchListRow[] {
	if (filter !== 'all' && filter !== 'watches') return [];
	return rows.filter((row) => matchesWatchQuery(row, query));
}

/** "1 watch", "3 watches". */
export function watchCount(n: number): string {
	return `${n} ${n === 1 ? 'watch' : 'watches'}`;
}

/** "2 watches", "2 watches · 1 paused"; stopped rows are not counted. */
export function watchSummary(rows: readonly WatchListRow[]): string {
	const live = rows.filter((r) => r.state !== 'stopped');
	if (!live.length) return '';
	const paused = live.filter((r) => r.state === 'paused').length;
	return paused ? `${watchCount(live.length)} · ${paused} paused` : watchCount(live.length);
}

/** "Fired just now", "Fired 5m ago", "Fired 2h ago", "Fired 3d ago", "Not fired yet". */
export function formatFired(lastFiredAt: number | null, now: number): string {
	if (lastFiredAt === null) return 'Not fired yet';
	const secs = Math.max(0, Math.floor((now - lastFiredAt) / 1000));
	if (secs < 45) return 'Fired just now';
	const mins = Math.max(1, Math.round(secs / 60));
	if (mins < 60) return `Fired ${mins}m ago`;
	const hours = Math.floor(mins / 60);
	if (hours < 24) return `Fired ${hours}h ago`;
	return `Fired ${Math.floor(hours / 24)}d ago`;
}

/** "$0.00", "<$0.01", "$1.24", "$12.50". */
export function formatWatchCost(usd: number): string {
	if (!(usd > 0)) return '$0.00';
	if (usd < 0.01) return '<$0.01';
	return `$${usd.toFixed(2)}`;
}

/**
 * The cost line's tooltip: the total. A watch has no budget of its own; the
 * owner's spending limit in Settings > Usage covers all background work.
 */
export function watchCostTitle(row: Pick<WatchListRow, 'costUsd'>): string {
	return `${formatWatchCost(row.costUsd)} spent in total`;
}
