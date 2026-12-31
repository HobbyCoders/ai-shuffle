/**
 * Pure helpers for the sidebar session cards (Studio Noir shell).
 *
 * Every value here is derived from data the caller already holds: `$sessions`
 * rows plus the streaming / pending-permission maps, and — for the git stage —
 * a working-tree snapshot the card's own store fetched. Nothing in this module
 * fetches anything itself; it only shapes what it is handed.
 */
import type { Session } from '$lib/api/client';
import { normalizeSessionMode, type SessionMode } from '$lib/stores/sessionMode.svelte';
import { parseUTC } from '$lib/utils/dateFormatting';
import { lastProseAsksQuestion } from '$lib/utils/work-log';
import type { ChatMessage } from '$lib/stores/types';

/** Status shown on a card's first line. */
export type SessionCardStatus =
	| 'working'
	| 'queued'
	| 'parked'
	| 'scheduled'
	| 'needs_permission'
	| 'has_question'
	| 'await'
	| 'failed'
	| 'stopped'
	| 'pr'
	| 'pr_merged'
	| 'done'
	| 'idle'
	| 'offline'
	| 'unknown';

export const STATUS_LABELS: Record<SessionCardStatus, string> = {
	working: 'Working',
	queued: 'Queued (database busy)',
	parked: 'Parked',
	scheduled: 'Scheduled',
	needs_permission: 'Needs Permission',
	has_question: 'Has Question',
	await: 'Awaiting input',
	failed: 'Failed',
	stopped: 'Stopped',
	pr: 'PR Opened',
	pr_merged: 'PR Merged',
	done: 'Done',
	idle: 'Idle',
	offline: 'Offline',
	unknown: 'Status unavailable'
};

/**
 * The runtime word a card shows on its second line, and the tone that colors
 * it. This is the SESSION's state — what the agent is doing — kept separate
 * from the branch's git stage, which now owns the leading glyph and its own
 * segment. `pr` / `pr_merged` are PR facts rather than runtime facts, so they
 * read as plain "Done" here and let the PR segment say the rest.
 */

export const RUNTIME_STATUS_WORDS: Record<SessionCardStatus, string> = {
	working: 'Working',
	queued: 'Queued',
	parked: 'Parked',
	scheduled: 'Scheduled',
	needs_permission: 'Needs permission',
	has_question: 'Has question',
	await: 'Awaiting input',
	failed: 'Failed',
	stopped: 'Stopped',
	pr: 'Done',
	pr_merged: 'Done',
	done: 'Done',
	idle: 'Idle',
	offline: 'Offline',
	unknown: 'Status unavailable'
};

/** The row's status word: a working session whose conversation is being
 *  compacted says so (see `isCompacting` in Sidebar). */
export function runtimeStatusWord(status: SessionCardStatus, compacting = false): string {
	return compacting && status === 'working' ? 'Compacting' : RUNTIME_STATUS_WORDS[status];
}

/** What a parked chat's background work is, from the kind the server recorded
 *  when the turn parked ("agent" or "shell"). It names what is running and
 *  never claims the chat is blocked on it: a serving command parks a chat too.
 *  A row with no kind (an older worker, a mirror) says only that work runs. */
export function parkedWord(kind: string | null | undefined): string {
	if (kind === 'agent') return 'Agents running';
	if (kind === 'shell') return 'Command running';
	return 'Background work';
}

/** A chat that waits only on a wake-up it scheduled: nothing runs until then,
 *  so the row says when it wakes. */
export function wakeWord(nextWakeAt: string | null | undefined, now: number): string {
	const at = nextWakeAt ? Date.parse(nextWakeAt) : NaN;
	return Number.isFinite(at) ? `Wakes ${clockLabel(at, now)}` : 'Scheduled';
}

/** A chat whose last turn ended normally: `pr` and `pr_merged` are that too,
 *  with a pull request to show for it. */
export function isFinishedStatus(status: SessionCardStatus): boolean {
	return status === 'done' || status === 'pr' || status === 'pr_merged';
}

/** The tone of a row's state word, which the state mark shares. */
export type RowStateTone = 'live' | 'warn' | 'danger' | 'fresh' | 'muted';

export interface RowState {
	word: string;
	tone: RowStateTone;
}

/**
 * The state word a row prints at the start of line two, or null when the row
 * has nothing to say. It reads as what is happening, without a hover:
 * - running: Working, Compacting, Queued, or what a parked chat is running;
 * - at rest until a wake-up it scheduled: Wakes 3:00 PM;
 * - waiting on the user: Needs permission, Question, Awaiting reply;
 * - ended: Failed, Stopped, Done, and New reply for a result that arrived while
 *   the chat was not on screen (`unread`).
 *
 * A settled row is history, so it keeps quiet about how it ended and only
 * speaks for a state still in force. An active chat that never ran a turn
 * (`worked` false) is not "Done" with anything.
 */
export function rowState(
	status: SessionCardStatus,
	opts: { compacting?: boolean; parkedKind?: string | null; nextWakeAt?: string | null; now?: number; unread?: boolean; worked?: boolean; settled?: boolean } = {}
): RowState | null {
	switch (status) {
		case 'working': return { word: opts.compacting ? 'Compacting' : 'Working', tone: 'live' };
		case 'queued': return { word: 'Queued', tone: 'live' };
		case 'parked': return { word: parkedWord(opts.parkedKind), tone: 'live' };
		case 'scheduled': return { word: wakeWord(opts.nextWakeAt, opts.now ?? Date.now()), tone: 'muted' };
		case 'needs_permission': return { word: 'Needs permission', tone: 'warn' };
		case 'has_question': return { word: 'Question', tone: 'warn' };
		case 'await': return { word: 'Awaiting reply', tone: 'warn' };
		case 'failed': return { word: 'Failed', tone: 'danger' };
		case 'offline': return { word: 'Offline', tone: 'muted' };
		case 'stopped': return opts.settled ? null : { word: 'Stopped', tone: 'muted' };
		case 'unknown': return opts.settled ? null : { word: 'Status unknown', tone: 'muted' };
		case 'done':
		case 'pr':
		case 'pr_merged':
			if (opts.settled) return null;
			if (opts.unread) return { word: 'New reply', tone: 'fresh' };
			return opts.worked ? { word: 'Done', tone: 'muted' } : null;
		case 'idle': return null;
	}
}

/** What a chat is doing, as counted on a folded project and the Chats icon. */
type WorkloadKey = 'needs' | 'working' | 'background' | 'fresh';

export const WORKLOAD_KEYS: readonly WorkloadKey[] = ['needs', 'working', 'background', 'fresh'];

const WORKLOAD_LABELS: Record<WorkloadKey, { one: string; many: string }> = {
	needs: { one: 'needs you', many: 'need you' },
	working: { one: 'working', many: 'working' },
	// True of both: a parked chat waits on its background work, a queued one
	// on a free slot.
	background: { one: 'waiting', many: 'waiting' },
	fresh: { one: 'new', many: 'new' }
};

/** Which count a chat belongs to, or null for one at rest and already read.
 *  It follows the row's own status, so the summary and the rows cannot
 *  disagree. Failed chats need the user, as in the Needs you lane. */
export function workloadKey(status: SessionCardStatus, unread = false): WorkloadKey | null {
	if (isAttentionStatus(status) || status === 'failed') return 'needs';
	if (status === 'working') return 'working';
	if (status === 'parked' || status === 'queued') return 'background';
	if (unread && isFinishedStatus(status)) return 'fresh';
	return null;
}

type WorkloadCounts = Record<WorkloadKey, number>;

/** Count chats (not prompts) per workload key. */
export function workloadCounts(
	rows: Iterable<{ session: { id: string }; status: SessionCardStatus }>,
	unread: ReadonlySet<string> | ReadonlyMap<string, unknown>
): WorkloadCounts {
	const counts: WorkloadCounts = { needs: 0, working: 0, background: 0, fresh: 0 };
	for (const row of rows) {
		const key = workloadKey(row.status, unread.has(row.session.id));
		if (key) counts[key] += 1;
	}
	return counts;
}

/** "2 need you, 3 working, 1 new", or null when every count is zero. */
export function workloadSummary(counts: WorkloadCounts): string | null {
	const parts = WORKLOAD_KEYS.filter((key) => counts[key] > 0).map(
		(key) => `${counts[key]} ${counts[key] === 1 ? WORKLOAD_LABELS[key].one : WORKLOAD_LABELS[key].many}`
	);
	return parts.length ? parts.join(', ') : null;
}

/** Statuses that park the row on a prompt — they get the amber warning glyph
 *  ahead of the title, where `working` gets the pulsing live dot. */
export function isAttentionStatus(status: SessionCardStatus): boolean {
	return status === 'needs_permission' || status === 'has_question' || status === 'await';
}

/** The latest turn ended in a failure, or the chat could not start at all. The
 *  owner's turns are read for it on the server, and a mirror is told. */
export function lastWorkFailed(s: Pick<Session, 'status'> & Partial<Pick<Session, 'last_turn_failed'>>): boolean {
	return !!s.last_turn_failed || s.status === 'failed';
}

/** The latest turn was stopped, before any reply text or after it (#1340). */
export function lastWorkStopped(s: Partial<Pick<Session, 'last_turn_stopped'>>): boolean {
	return !!s.last_turn_stopped;
}

/** Which sidebar lane a row belongs to. An active row parked on a prompt, or
 *  whose work failed, goes to "Needs you": nothing more happens there without
 *  them. A settled row always goes to Settled, even if the server still reports
 *  a wait (#2324) — settling is the user saying "not now". */
export function sidebarGroup(
	status: SessionCardStatus,
	isActive: boolean,
	snoozed = false
): 'needs' | 'active' | 'snoozed' | 'settled' {
	if (!isActive) return snoozed ? 'snoozed' : 'settled';
	return isAttentionStatus(status) || status === 'failed' ? 'needs' : 'active';
}

// ── Snooze ───────────────────────────────────────────────────────────────
// A snoozed chat is settled with a wake time (`snoozed_until`, UTC). The
// server wakes it at that time; the sidebar regroups it locally the moment
// the time passes, so the row never waits for the push.

type SnoozeFields = Pick<Session, 'is_active'> & Partial<Pick<Session, 'snoozed_until' | 'status'>>;

/** The wake time in ms, or null when the row is not snoozed. */
export function snoozeUntilMs(s: SnoozeFields): number | null {
	if (s.is_active || !s.snoozed_until || s.status === 'archived') return null;
	const at = Date.parse(s.snoozed_until);
	return Number.isFinite(at) ? at : null;
}

/** Snoozed and still waiting: it belongs in the Snoozed group. */
export function isSnoozed(s: SnoozeFields, now: number): boolean {
	const at = snoozeUntilMs(s);
	return at !== null && at > now;
}

/** Its snooze has run out but the server's wake has not arrived yet: show it as Active. */
export function isSnoozeDue(s: SnoozeFields, now: number): boolean {
	const at = snoozeUntilMs(s);
	return at !== null && at <= now;
}

function sameDay(a: Date, b: Date): boolean {
	return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

/** A coming time in the viewer's timezone: "3:00 PM" today, "Fri 9:00 AM"
 *  within the week, "Nov 30, 9:00 AM" beyond it. */
function clockLabel(untilMs: number, now: number): string {
	const at = new Date(untilMs);
	const time = at.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
	if (sameDay(at, new Date(now))) return time;
	if (untilMs - now < 6 * 86_400_000) {
		return `${at.toLocaleDateString(undefined, { weekday: 'short' })} ${time}`;
	}
	const sameYear = at.getFullYear() === new Date(now).getFullYear();
	const date = at.toLocaleDateString(undefined, sameYear ? { month: 'short', day: 'numeric' } : { month: 'short', day: 'numeric', year: 'numeric' });
	return `${date}, ${time}`;
}

/** The snoozed row's wake label: "until 3:00 PM" (see `clockLabel`). */
export function snoozeLabel(untilMs: number, now: number): string {
	return `until ${clockLabel(untilMs, now)}`;
}

/** One quick choice in the snooze picker. */
export interface SnoozePreset {
	id: 'later' | 'evening' | 'tomorrow' | 'monday';
	label: string;
	at: Date;
}

/**
 * The picker's quick choices, in the viewer's local time and in time order:
 * Later today (+3h), This evening (6:00 PM), Tomorrow 9:00 AM and Next
 * Monday 9:00 AM. A choice that is not ahead of now, or that repeats
 * another's time, is left out. "Later today" only shows while it is still
 * before 6:00 PM: from then on it would be later than "This evening".
 */
export function snoozePresets(now: Date): SnoozePreset[] {
	const at = (days: number, hour: number) => {
		const d = new Date(now);
		d.setDate(d.getDate() + days);
		d.setHours(hour, 0, 0, 0);
		return d;
	};
	const later = new Date(now.getTime() + 3 * 3_600_000);
	later.setSeconds(0, 0);
	const toMonday = ((8 - now.getDay()) % 7) || 7;
	const out: SnoozePreset[] = [];
	const add = (p: SnoozePreset) => {
		if (p.at.getTime() > now.getTime() && !out.some((o) => o.at.getTime() === p.at.getTime())) out.push(p);
	};
	const evening = at(0, 18);
	if (later.getTime() < evening.getTime()) add({ id: 'later', label: 'Later today', at: later });
	add({ id: 'evening', label: 'This evening', at: evening });
	add({ id: 'tomorrow', label: 'Tomorrow', at: at(1, 9) });
	add({ id: 'monday', label: 'Next Monday', at: at(toMonday, 9) });
	return out.sort((a, b) => a.at.getTime() - b.at.getTime());
}

/** `<input type="datetime-local">` value (local time) for a date. */
export function toLocalInputValue(d: Date): string {
	const pad = (n: number) => String(n).padStart(2, '0');
	return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** Parse a custom wake time typed in local time: the time, or why it is refused. */
export function parseCustomSnooze(value: string, now: number): { at: Date } | { error: string } {
	const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(value.trim());
	if (!m) return { error: 'Pick a date and time.' };
	const [, y, mo, d, h, mi] = m.map(Number);
	const at = new Date(y, mo - 1, d, h, mi, 0, 0);
	if (Number.isNaN(at.getTime()) || at.getMonth() !== mo - 1 || at.getDate() !== d) {
		return { error: 'Pick a date and time.' };
	}
	if (at.getTime() <= now) return { error: 'Pick a time in the future.' };
	return { at };
}

/** The states that get a live-ticking timer — in-flight, including a session
 *  parked on a permission/question prompt (its turn hasn't finished). */
export function isLiveStatus(status: SessionCardStatus): boolean {
	return (
		status === 'working' ||
		status === 'parked' ||
		status === 'needs_permission' ||
		status === 'has_question' ||
		status === 'await'
	);
}

/**
 * What the OPEN session is waiting on, read from its own state rather than
 * the background attention map (which the open session clears: its prompts
 * live in its own queues). Counts are distinct items: each pending
 * permission (assistant confirms included) and question is one.
 */
export interface OpenSessionNeeds {
	permissions: number;
	questions: number;
	/** The newest prose since the last user message asks something (spec §5). */
	proseQuestion: boolean;
}

export const NO_OPEN_NEEDS: OpenSessionNeeds = Object.freeze({ permissions: 0, questions: 0, proseQuestion: false });

/** A session that is not open but whose remembered prose question waits (spec §5). */
export const REMEMBERED_PROSE_NEEDS: OpenSessionNeeds = Object.freeze({ permissions: 0, questions: 0, proseQuestion: true });

// Published transcripts are immutable (the reducer copies before it writes to
// an array it has handed out), so the backwards scan runs once per array: a
// draft, scroll or header update that replaces the session object but not its
// messages reuses the answer.
const proseScan = new WeakMap<readonly ChatMessage[], boolean>();

function scanProseQuestion(messages: readonly ChatMessage[]): boolean {
	let asks = proseScan.get(messages);
	if (asks === undefined) {
		asks = lastProseAsksQuestion(messages);
		proseScan.set(messages, asks);
	}
	return asks;
}

let lastNeeds: OpenSessionNeeds = NO_OPEN_NEEDS;

/**
 * Read the open session's needs. The prose-question part follows the
 * `groupToolCalls` preference (it is where folding protects questions); the
 * prompt queues count regardless. While the session's history is still
 * loading, `rememberedProse` (what the tab saw when it last left the
 * session) stands in for the transcript. Equal answers return the same
 * object, so consumers that compare by identity do no further work.
 */
export function openSessionNeeds(
	state: {
		pendingPermissions?: readonly unknown[] | null;
		pendingQuestions?: readonly unknown[] | null;
		messages?: readonly ChatMessage[] | null;
		isLoadingSession?: boolean;
		/** A load released without history (#913) is not an empty transcript. */
		historyStall?: 'timeout' | 'error' | null;
		isStreaming?: boolean;
		optimisticStreaming?: boolean;
		turnParked?: boolean;
		activeTasks?: readonly unknown[] | null;
	},
	groupToolCalls: boolean,
	rememberedProse = false,
	/** The transcript's trailing question was dismissed by a settle (#2324). */
	proseDismissed = false
): OpenSessionNeeds {
	const permissions = state.pendingPermissions?.length ?? 0;
	const questions = state.pendingQuestions?.length ?? 0;
	const liveWork = state.isStreaming || state.optimisticStreaming || state.turnParked || !!state.activeTasks?.length;
	const proseQuestion = groupToolCalls && !proseDismissed && !liveWork && (
		state.isLoadingSession || (!!state.historyStall && !state.messages?.length)
			? rememberedProse
			: !!state.messages && scanProseQuestion(state.messages)
	);
	if (permissions === lastNeeds.permissions && questions === lastNeeds.questions && proseQuestion === lastNeeds.proseQuestion) {
		return lastNeeds;
	}
	lastNeeds = Object.freeze({ permissions, questions, proseQuestion });
	return lastNeeds;
}

/**
 * The `open` input of `deriveStatus` / `needsYouCount` for one session: the
 * open session reads its own state, any other one only a remembered prose
 * question (its transcript is not loaded).
 */
export function sessionNeedsInput(
	isOpen: boolean,
	openNeeds: OpenSessionNeeds,
	rememberedProse: boolean
): OpenSessionNeeds | null {
	if (isOpen) return openNeeds;
	return rememberedProse ? REMEMBERED_PROSE_NEEDS : null;
}

/**
 * Resolve a card status from the signals the app already tracks:
 * - streaming (user-wide run map, or an optimistic local send)
 * - optimisticStreaming (this tab just sent to the session and the server has
 *   not confirmed the turn yet)
 * - parked (durable parked marker)
 * - backgroundWork (durable running-task summary)
 * - attention (backgroundPermissions map entry — the session is parked on one
 *   or more permission/question prompts; `kind` drives WHICH prompt label shows)
 * - prState   (persisted session PR lifecycle: open / merged / closed)
 * - openPr    (fallback: an open pull request exists with the session's branch as head)
 * - is_active (the session is in the working set but its last turn finished)
 * - open      (the open session's own prompt queues and prose question)
 *
 * Precedence follows what needs the user most: a parked prompt outranks an
 * in-flight turn (a blocked session can still hold an open stream), and PR
 * Opened / PR Merged outrank plain done so a merged PR stays visible while
 * the session is still Active.
 */
export function deriveStatus(input: {
	remoteRuntimeState?: Session['remote_runtime_state'];
	streaming: boolean;
	/** The new turn is waiting for start admission (the database is busy). */
	startQueued?: boolean;
	optimisticStreaming?: boolean;
	backgroundWork?: boolean;
	parked?: boolean;
	/** Its `next_wake_at`: a scheduled wake-up is all it waits on. */
	nextWakeAt?: string | null;
	attention: { count: number; kind: 'permission' | 'question' } | null;
	/** A Vault request or one-shot approval waits for the owner (#1807). */
	vault?: boolean;
	openPr?: boolean;
	prState?: 'open' | 'merged' | 'closed' | null;
	isActive: boolean;
	open?: OpenSessionNeeds | null;
	/** The latest turn ended in a failure (see `lastWorkFailed`). */
	failed?: boolean;
	/** The latest turn was stopped (see `lastWorkStopped`). */
	stopped?: boolean;
}): SessionCardStatus {
	// A Vault request blocks the agent on the owner like a permission
	// prompt. It is tracked apart from the run state, so it also outranks a
	// mirror's owner state (which reads `working` while the tool call waits).
	if (input.vault) return 'needs_permission';
	// Explicit prompt queues are authoritative and can block a running turn.
	// Prose alone is only attention-worthy after all work has ended.
	if (input.open) {
		if (input.open.permissions > 0) return 'needs_permission';
		if (input.open.questions > 0) return 'has_question';
	}
	const proseQuestion = !!input.open?.proseQuestion;
	// A mirror has no local leases/jobs. Owner state also clears stale local
	// streaming/attention maps when the remote turn settles.
	if (input.remoteRuntimeState) {
		switch (input.remoteRuntimeState) {
			case 'working': return 'working';
			case 'parked': return input.nextWakeAt ? 'scheduled' : 'parked';
			case 'permission': return 'needs_permission';
			case 'question': return 'has_question';
			case 'offline': return 'offline';
			case 'unknown': return 'unknown';
			case 'idle':
				// The owner's "idle" lags a send from here until it republishes,
				// so this tab's own send wins over it. Stale user-wide map
				// entries still do not.
				return deriveStatus({ ...input, remoteRuntimeState: null,
					streaming: !!input.optimisticStreaming, backgroundWork: false, parked: false, attention: null });
		}
	}
	if (input.attention && input.attention.count > 0) {
		return input.attention.kind === 'question' ? 'has_question' : 'needs_permission';
	}
	// Accepted but held for database room: no turn runs yet, so not Working.
	if (input.startQueued) return 'queued';
	// Working means a turn is actually running. A turn that ended with live
	// background work (a Monitor shell, a sub-agent) is parked even when the
	// durable marker is missing: some park paths never write it (durable agent
	// ids, unresolved launches), serving Monitors never set it, and the write
	// is best-effort.
	if (input.streaming) return 'working';
	// A wake-up it scheduled holds the chat too, but nothing runs until then:
	// counted as running, a finished chat would read as busy for hours.
	if (input.parked) return 'parked';
	if (input.backgroundWork) return input.nextWakeAt ? 'scheduled' : 'parked';
	// A failure is what happened last, so no earlier question or PR speaks over it.
	if (input.failed) return 'failed';
	// So is a Stop: the row must not read Done for a turn that never finished (#1340).
	if (input.stopped) return 'stopped';
	if (proseQuestion) return 'await';
	if (input.prState === 'open' || (!input.prState && input.openPr)) return 'pr';
	if (input.prState === 'merged') return 'pr_merged';
	if (input.isActive) return 'done';
	return 'idle';
}

/** What the app tracks about one listed chat beside its row. */
export interface RowSignals {
	/** A turn runs, or this tab just sent one. */
	streaming: boolean;
	/** This tab just sent to it and the server has not confirmed the turn. */
	optimisticStreaming: boolean;
	attention: { count: number; kind: 'permission' | 'question' } | null | undefined;
	vaultPending: number | undefined;
	open: OpenSessionNeeds | null;
	/** Active, or its snooze has run out. */
	isActive: boolean;
	/** An open pull request found on its branch. */
	openPr?: boolean;
}

/**
 * A listed chat's status from its row and the app's live signals: the sidebar's
 * rows and the phone's waiting count (AppPage) both read it here, so a chat is
 * never "Needs you" in one and not in the other.
 */
export function rowStatus(s: Session, signals: RowSignals): SessionCardStatus {
	return deriveStatus({
		remoteRuntimeState: s.is_remote ? s.remote_runtime_state ?? 'unknown' : null,
		streaming: signals.streaming,
		startQueued: !!s.start_queued,
		optimisticStreaming: signals.optimisticStreaming,
		backgroundWork: !!s.has_running_tasks,
		parked: !!s.parked_task_kind,
		nextWakeAt: s.next_wake_at,
		attention: signals.attention ?? null,
		vault: (signals.vaultPending ?? 0) > 0,
		prState: sessionPrState(s),
		openPr: !s.pr_state && !!signals.openPr,
		isActive: signals.isActive,
		failed: lastWorkFailed(s),
		stopped: lastWorkStopped(s),
		open: signals.open
	});
}

// ============================================================================
// Git stage — the leading glyph
// ============================================================================

/**
 * Where the session's branch sits on the road from edit to merge. One value
 * per row, drawn as the glyph in the card's left column.
 *
 * `clean` is the "repo, nothing to say" fallback (a bare dot) and `none` marks
 * a row with no repo at all — a chat or voice session, a session whose project
 * is gone, or a folder that turned out not to be a git checkout.
 */
export type GitStage =
	| 'pr'
	| 'merged'
	| 'closed'
	| 'dirty'
	| 'committed'
	| 'pushed'
	| 'clean'
	| 'none';

/** The line-two word for work that has no PR word to carry it. Uncommitted work
 *  speaks even on top of a PR: stray edits are still at risk. */
export function gitProgressWord(stage: GitStage, hasChanges = false): string | null {
	if (hasChanges || stage === 'dirty') return 'Uncommitted';
	if (stage === 'committed') return 'Committed';
	if (stage === 'pushed') return 'Pushed';
	return null;
}

export const GIT_STAGE_TONES: Record<GitStage, 'green' | 'purple' | 'amber' | 'muted'> = {
	pr: 'green',
	merged: 'purple',
	closed: 'muted',
	dirty: 'amber',
	committed: 'muted',
	pushed: 'muted',
	clean: 'muted',
	none: 'muted'
};

/** Tooltip on the glyph, so a colored icon is never the only explanation. */
export const GIT_STAGE_TIPS: Record<GitStage, string> = {
	pr: 'Pull request open',
	merged: 'Pull request merged',
	closed: 'Pull request closed without merge',
	dirty: 'Uncommitted changes',
	committed: 'Committed, not pushed',
	pushed: 'Pushed, no PR yet',
	clean: 'No changes',
	none: 'Chat session'
};

/**
 * The working-tree facts the stage needs, flattened out of `GitStatus` so this
 * module stays free of the git API's shape (and so tests can hand it a
 * literal). Absent entirely for rows we never fetch — settled ones.
 */
export interface SessionGitFacts {
	/** False once we positively know the folder is not a checkout. */
	isRepo: boolean;
	/** Any uncommitted work at all: staged, modified, untracked or conflicted. */
	hasChanges: boolean;
	/** Commits on the branch ahead of the default branch (base...HEAD count). */
	ahead: number;
	/**
	 * Commits on HEAD missing from origin/<branch>. `null` when the branch was
	 * never pushed; `0` when it is fully on the remote. This is what separates a
	 * brand-new worktree (ahead=0, unpushed=null → clean) from a feature branch
	 * that has been pushed and is waiting on a PR (ahead>0, unpushed=0 → pushed).
	 */
	unpushed?: number | null;
	/** Exact HEAD/default tree equality, independent of squash commit ancestry. */
	matchesBaseTree?: boolean | null;
	/** The repo's real default branch, for telling a session branch from trunk. */
	defaultBranch?: string | null;
}

export interface GitStageInput {
	/** Which lane the row is in — chat and voice sessions never own a branch. */
	mode?: SessionMode;
	/** Whether the session is attached to a project at all. */
	hasProject: boolean;
	/** Persisted PR lifecycle from the session row. */
	prState?: 'open' | 'merged' | 'closed' | null;
	/** Worktree branch, else the v2 branch field. */
	branch?: string | null;
	/** Live working tree, when the card fetched one. */
	git?: SessionGitFacts | null;
}

/**
 * Resolve one stage from the session row plus (optionally) its working tree.
 *
 * An open pull request owns the glyph: stray edits on top of it still show
 * up as the diff counts next to the PR segment. Merged and closed do not —
 * they describe the last PR, and new work on the same session restarts the
 * git lifecycle (dirty → committed → pushed → a new PR) so a session that
 * keeps going after merge is not frozen on "PR Merged".
 *
 * Below that the tree decides, newest work first — uncommitted, then
 * unpushed commits, then a pushed branch waiting on a PR. A fully-pushed
 * feature branch that was just merged still reports ahead>0 / unpushed=0
 * (those commits are the ones that landed); that stays `merged`, not
 * `pushed`.
 *
 * `ahead` counts commits vs the default branch; `unpushed` counts commits vs
 * origin/<branch> (null when that remote ref does not exist). A brand-new
 * worktree sits at ahead=0 with unpushed=null — that is clean, not pushed.
 * "Pushed, no PR yet" requires real commits on the branch (ahead>0) that the
 * remote already has (unpushed===0).
 *
 * Without `git` facts (every settled row — we don't spend a request on those)
 * the answer comes from `prState` alone and otherwise falls to the quiet dot,
 * because "no data" must never be drawn as "no changes to push".
 *
 * A row with no checkout to read (no project id, or a chat/voice row) has no
 * git lifecycle, but a PR it recorded is still a fact about the chat: the
 * stage then comes from `prState` alone, so the settled row keeps its chip.
 */
export function deriveGitStage(input: GitStageInput): GitStage {
	if (input.mode === 'chat' || input.mode === 'voice' || !input.hasProject) {
		if (input.prState === 'open') return 'pr';
		if (input.prState === 'merged') return 'merged';
		if (input.prState === 'closed') return 'closed';
		return 'none';
	}
	if (input.prState === 'open') return 'pr';
	if (input.git && !input.git.isRepo) {
		if (input.prState === 'merged') return 'merged';
		if (input.prState === 'closed') return 'closed';
		return 'none';
	}
	if (!input.git) {
		if (input.prState === 'merged') return 'merged';
		if (input.prState === 'closed') return 'closed';
		return 'clean';
	}
	if (input.git.hasChanges) return 'dirty';
	// A deleted remote ref has no push count. Squash ancestry alone does not
	// imply follow-up work when the committed tree is exactly what was merged.
	if (input.prState === 'merged' && input.git.unpushed == null && input.git.matchesBaseTree === true) return 'merged';
	// Unique commits vs default branch: fully on the remote → waiting on a PR;
	// otherwise still local (never pushed, or pushed-then-committed-more).
	// After merge those remote commits are the ones that landed, so unpushed===0
	// must not promote a merged row to "pushed". New local commits (unpushed
	// null or >0) do restart the lifecycle.
	if (input.git.ahead > 0 && input.git.unpushed !== 0) return 'committed';
	if (input.prState === 'merged') return 'merged';
	if (input.prState === 'closed') return 'closed';
	if (input.git.ahead > 0) return 'pushed';
	return 'clean';
}

/**
 * The PR segment's text: "PR #123 open" / "PR #123 merged" / "PR closed".
 * Null when the row has no pull request to talk about.
 */
export function prStateText(
	prState: 'open' | 'merged' | 'closed' | null | undefined,
	prNumber?: number | null
): string | null {
	if (!prState) return null;
	const ref = prNumber ? `PR #${prNumber}` : 'PR';
	if (prState === 'open') return `${ref} open`;
	if (prState === 'merged') return `${ref} merged`;
	return `${ref} closed`;
}

export type PullRequestState = 'open' | 'merged' | 'closed';

/** One pull request a chat opened, or that one of its sub-agents opened. */
export interface SessionPullRequest {
	number: number;
	url: string | null;
	state: PullRequestState;
	title: string | null;
	branch: string | null;
	source: 'session' | 'subagent';
}

const PR_STATES: readonly PullRequestState[] = ['open', 'merged', 'closed'];

/**
 * Every pull request the row knows about, oldest first. Rows written before
 * the list existed (or by an older worker) carry only the single `pr_*`
 * fields; those become a one-entry list. A primary PR missing from the list
 * is appended so the list never contradicts the row.
 */
export function sessionPullRequests(
	s: Pick<Session, 'pull_requests' | 'pr_number' | 'pr_url' | 'pr_state'>
): SessionPullRequest[] {
	const list: SessionPullRequest[] = [];
	for (const raw of Array.isArray(s.pull_requests) ? s.pull_requests : []) {
		const number = Number(raw?.number);
		const state = String(raw?.state ?? '').toLowerCase() as PullRequestState;
		if (!Number.isInteger(number) || number <= 0 || !PR_STATES.includes(state)) continue;
		list.push({
			number,
			url: raw.url || null,
			state,
			title: raw.title || null,
			branch: raw.branch || null,
			source: raw.source === 'subagent' ? 'subagent' : 'session'
		});
	}
	const primary = s.pr_number;
	if (primary && s.pr_state && !list.some((pr) => pr.number === primary && (!pr.url || !s.pr_url || pr.url === s.pr_url))) {
		list.push({
			number: primary,
			url: s.pr_url ?? null,
			state: s.pr_state,
			title: null,
			branch: null,
			source: 'session'
		});
	}
	return list;
}

export interface PullRequestSummary {
	total: number;
	open: number;
	merged: number;
	closed: number;
	/** The state the row reads as: any open PR wins, then merged, then closed. */
	state: PullRequestState;
	/** Short chip copy: "PR #12 open" for one, "2 PRs open · 1 merged" for many. */
	text: string;
	/** The chip copy split into toned parts, in display order. */
	parts: { state: PullRequestState; text: string }[];
}

/**
 * Collapse a chat's PRs into one chip. One PR reads exactly like the single
 * PR chip always has. Several read as counts by state (open, merged, closed,
 * zero counts left out) with the noun on the first part.
 */
export function summarizePullRequests(prs: readonly SessionPullRequest[]): PullRequestSummary | null {
	if (prs.length === 0) return null;
	const counts = { open: 0, merged: 0, closed: 0 };
	for (const pr of prs) counts[pr.state] += 1;
	const state: PullRequestState = counts.open ? 'open' : counts.merged ? 'merged' : 'closed';
	if (prs.length === 1) {
		const text = prStateText(prs[0].state, prs[0].number) ?? 'PR';
		return { total: 1, ...counts, state, text, parts: [{ state: prs[0].state, text }] };
	}
	const parts = PR_STATES.filter((k) => counts[k] > 0).map((k, i) => ({
		state: k,
		text: i === 0 ? `${counts[k]} ${counts[k] === 1 ? 'PR' : 'PRs'} ${k}` : `${counts[k]} ${k}`
	}));
	return {
		total: prs.length,
		...counts,
		state,
		text: parts.map((p) => p.text).join(' · '),
		parts
	};
}

/**
 * The PR state a row's status reads as across all its PRs: one still open
 * keeps the chat on "PR Opened" even after a later PR merged.
 */
export function sessionPrState(
	s: Pick<Session, 'pull_requests' | 'pr_number' | 'pr_url' | 'pr_state'>
): PullRequestState | null {
	return summarizePullRequests(sessionPullRequests(s))?.state ?? s.pr_state ?? null;
}

/** Diff counts for the second line, e.g. `{ plus: '+124', minus: '−38' }`.
 *  Null when there is nothing changed to count. Uses a real minus sign so the
 *  two columns line up in the mono face. */
export function diffCounts(
	stats: { additions: number; deletions: number } | null | undefined
): { plus: string; minus: string } | null {
	if (!stats) return null;
	const additions = Math.max(0, stats.additions || 0);
	const deletions = Math.max(0, stats.deletions || 0);
	if (additions === 0 && deletions === 0) return null;
	return { plus: `+${additions}`, minus: `−${deletions}` };
}

/**
 * Memo for `sessionTimestamp`. Keyed on the session OBJECT (weak, so rows
 * dropped from the list are collected with it) and validated against the raw
 * string, so a row mutated in place can never serve a stale timestamp.
 *
 * Why: the sidebar sorts every visible session on each recompute and each card
 * recomputes its elapsed time on every ticker frame. Parsing the date inside
 * those loops cost thousands of `Date` constructions per second on a large
 * list (PERFORMANCE_REVIEW_2026-08 R2/R15).
 */
const timestampMemo = new WeakMap<object, { raw: string; ms: number }>();

/** Last-activity timestamp (ms) for ordering and the card timer.
 *  Parsed once per (session object, raw string) pair. */
export function sessionTimestamp(s: Session): number {
	const raw = s.updated_at || s.created_at || '';
	const memo = timestampMemo.get(s);
	if (memo && memo.raw === raw) return memo.ms;
	let ms = 0;
	if (raw) {
		const t = parseUTC(raw).getTime();
		ms = Number.isNaN(t) ? 0 : t;
	}
	timestampMemo.set(s, { raw, ms });
	return ms;
}

/** Memo for `sessionStartedAt`, same contract as `timestampMemo`. */
const startedMemo = new WeakMap<object, { raw: string; ms: number }>();

/** When the chat was started (ms). This is the row's place in the Needs you
 *  and Active lanes: it never changes, so a reply cannot move a row. A row
 *  with no start time yet falls back to its last activity. */
export function sessionStartedAt(s: Session): number {
	const raw = s.created_at || s.updated_at || '';
	const memo = startedMemo.get(s);
	if (memo && memo.raw === raw) return memo.ms;
	let ms = 0;
	if (raw) {
		const t = parseUTC(raw).getTime();
		ms = Number.isNaN(t) ? 0 : t;
	}
	startedMemo.set(s, { raw, ms });
	return ms;
}

/** Memo for the live-turn start, same contract as `timestampMemo`. */
const workStartMemo = new WeakMap<object, { raw: string; ms: number }>();

function workStartedMs(s: Session): number | null {
	const raw = s.work_started_at || '';
	if (!raw) return null;
	const memo = workStartMemo.get(s);
	if (memo && memo.raw === raw) return Number.isNaN(memo.ms) ? null : memo.ms;
	const ms = parseUTC(raw).getTime();
	workStartMemo.set(s, { raw, ms });
	return Number.isNaN(ms) ? null : ms;
}

/**
 * Total time the session has spent working, in ms: the banked `work_ms`
 * (every finished turn and park) plus the segment open now — a running turn,
 * or a park waiting on its background work. Idle time between turns never
 * counts, so the total survives Done and keeps growing while the session is
 * parked or a later turn runs (#1619).
 *
 * `turnLive` says whether this device still sees the session working (a live
 * turn or a park). When it does not but the row still carries a start (the
 * row update that banks the finished segment has not arrived yet), the
 * interval is closed at the row's last activity instead of growing with the
 * clock.
 */
export function sessionWorkMs(
	s: Session,
	now: number,
	turnLive: boolean,
	lastActivity: number = sessionTimestamp(s)
): number {
	const banked = Math.max(0, Number(s.work_ms) || 0);
	const start = workStartedMs(s);
	if (start === null) return banked;
	const end = turnLive ? now : lastActivity;
	return banked + Math.max(0, end - start);
}

/** How long the segment open now has run, in ms: the running turn, or the park
 *  waiting on its background work. A turn blocked on a prompt has no open
 *  segment (the server banks it while the user decides), and neither has a
 *  row that carries no start: null, so the caller does not invent one. */
export function sessionSegmentMs(s: Session, now: number): number | null {
	const start = workStartedMs(s);
	return start === null ? null : Math.max(0, now - start);
}

/** Statuses during which a turn holds the live slot: a working session, or
 *  one blocked on a prompt mid-turn. A parked turn has ended its interval. */
export function isTurnLiveStatus(status: SessionCardStatus): boolean {
	return isLiveStatus(status) && status !== 'parked';
}

/** Statuses whose working-time total grows with the clock: a live turn, or a
 *  park — a session only parks while its own background work still runs, so
 *  the server keeps the park's segment open until the park ends. */
export function isWorkCountingStatus(status: SessionCardStatus): boolean {
	return isTurnLiveStatus(status) || status === 'parked';
}

/** Live elapsed time, e.g. "42s", "4m 12s", "1h 04m". */
export function formatElapsed(ms: number): string {
	const total = Math.max(0, Math.floor(ms / 1000));
	if (total < 60) return `${total}s`;
	const minutes = Math.floor(total / 60);
	if (minutes < 60) {
		const seconds = total % 60;
		return `${minutes}m ${String(seconds).padStart(2, '0')}s`;
	}
	const hours = Math.floor(minutes / 60);
	return `${hours}h ${String(minutes % 60).padStart(2, '0')}m`;
}

/** What a sidebar row shows for its total. Only a row working right now ticks
 *  seconds; any other row shows whole minutes, "<1m", "11m", "1h 06m", and keeps
 *  the exact value (`formatExactElapsed`) in its hover title. */
export function formatRowTime(ms: number, ticking: boolean): string {
	if (ticking) return formatElapsed(ms);
	const minutes = Math.floor(Math.max(0, ms) / 60_000);
	if (minutes < 1) return '<1m';
	if (minutes < 60) return `${minutes}m`;
	return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, '0')}m`;
}

/** The exact total, seconds and all: "42s", "11m 42s", "1h 06m 09s". */
export function formatExactElapsed(ms: number): string {
	const total = Math.max(0, Math.floor(ms / 1000));
	if (total < 3600) return formatElapsed(total * 1000);
	const pad = (n: number) => String(n).padStart(2, '0');
	return `${Math.floor(total / 3600)}h ${pad(Math.floor(total / 60) % 60)}m ${pad(total % 60)}s`;
}

/** Compact age for settled sessions, e.g. "now", "12m", "2h", "3d". */
export function formatAge(ms: number): string {
	const total = Math.max(0, Math.floor(ms / 1000));
	if (total < 60) return 'now';
	const minutes = Math.floor(total / 60);
	if (minutes < 60) return `${minutes}m`;
	const hours = Math.floor(minutes / 60);
	if (hours < 24) return `${hours}h`;
	const days = Math.floor(hours / 24);
	if (days < 7) return `${days}d`;
	return `${Math.floor(days / 7)}w`;
}

/** How long ago, for a row at rest: "now", "12m ago", "2h ago". The "ago" is
 *  what tells it from a duration. */
export function formatAgo(ms: number): string {
	const age = formatAge(ms);
	return age === 'now' ? 'now' : `${age} ago`;
}

/** A branch without the prefix every branch here carries ("feat/", "fix/",
 *  "chore/"), so the part that names the work gets the row's width. */
export function shortBranch(branch: string): string {
	return branch.replace(/^(?:feat|fix|chore)\//, '') || branch;
}

/** Device-filter bucket for a remote session that names no device. */
export const UNKNOWN_REMOTE_DEVICE = '__remote_unknown__';

/**
 * Bucket key for the device filter. A local session buckets as `__local__`.
 * A remote session keys by its owner device first: one worker can carry a
 * legacy install id, its network device id or no instance id at all, and all
 * of them must land in one bucket. A remote session never reads as local.
 */
export function sessionDeviceId(s: Session): string {
	if (!s.is_remote) return '__local__';
	return s.owner_device_id || s.instance_id || UNKNOWN_REMOTE_DEVICE;
}

/** Human label for the device icon (title + aria-label; no longer shown as text). */
export function deviceLabel(s: Session): string {
	if (!s.is_remote) return 'This device';
	return s.device_name || 'Unknown device';
}

/** Branch segment on line 3 (worktree branch wins, then the v2 branch field). */
export function branchLabel(s: Session): string | null {
	return s.worktree_branch || s.branch || null;
}

/** Grouping key that folds same-repo clones from several installs into one. */
export const UNGROUPED_PROJECT = '__ungrouped__';

/**
 * What makes two things the same project, for the sidebar's Filter and the
 * project picker alike (#948, #876). The link group wins over a row's own origin,
 * as in the backend's catalog (`_catalog_origin`): a chat started before its
 * project was linked to a git remote keeps the old `local:` origin, and a local
 * project can still have an old `local:` catalog row. A project with neither
 * goes by `local:<id>`, the origin it is catalogued under.
 */
export function projectIdentity(p: { link_group_id?: string | null; origin?: string | null; id?: string | null }): string | null {
	return p.link_group_id || p.origin || (p.id ? `local:${p.id}` : null);
}

/** A session's project, or the ungrouped key for a chat with none. */
export function projectKey(s: Session): string {
	return projectIdentity({ link_group_id: s.link_group_id, origin: s.origin, id: s.project_id }) || UNGROUPED_PROJECT;
}

/**
 * Sidebar group key for each folded duplicate's origin and v2 id: the project
 * it was folded into by a repository change. Chats keep their stored binding;
 * only grouping and the project filter treat them as the kept project.
 */
export function foldedProjectKeys(cluster: LiveClusterProject[]): Map<string, string> {
	const keys = new Map<string, string>();
	for (const c of cluster) for (const alias of c.aliases ?? []) if (c.origin) keys.set(alias, c.origin);
	return keys;
}

/** {@link projectKey}, with a folded duplicate's chats grouped under the kept project. */
export function groupedProjectKey(s: Session, folded: Map<string, string>): string {
	const key = projectKey(s);
	return folded.get(key) ?? key;
}

/** Identity tokens for a still-present local project. */
export type LiveProject = {
	id: string;
	link_group_id?: string | null;
};

/** Identity tokens for a still-present cluster catalog row. */
export type LiveClusterProject = {
	origin: string;
	project_v2_id: string;
	local_project_id: string | null;
	/** Origin and v2 id of a duplicate folded into this project by a repository change. */
	aliases?: string[];
};

/**
 * Keys a session can match against to prove its project still exists:
 * local id, link group, origin, v2 id, and folded duplicates' aliases.
 */
export function liveProjectKeys(
	projects: LiveProject[],
	cluster: LiveClusterProject[]
): Set<string> {
	const keys = new Set<string>();
	for (const p of projects) {
		keys.add(p.id);
		if (p.link_group_id) keys.add(p.link_group_id);
	}
	for (const c of cluster) {
		if (c.origin) keys.add(c.origin);
		if (c.project_v2_id) keys.add(c.project_v2_id);
		if (c.local_project_id) keys.add(c.local_project_id);
		for (const alias of c.aliases ?? []) keys.add(alias);
	}
	return keys;
}

/**
 * True when the session is attached to a project that is gone from both the
 * local list and the cluster catalog (deleted, or no checkout left anywhere).
 * Ungrouped chats (no project) stay visible.
 *
 * `liveKeys` is null until both catalogs have answered: an empty catalog then
 * means "not loaded yet", not "every project was deleted". Hiding project
 * chats until it lands made them pop in above the first paint's rows on a
 * full load, pushing the whole list down (#804).
 *
 * `catalogIncomplete` says the cluster catalog left out a worker that did not
 * answer in time. Another worker's chat may belong to a project only that
 * worker lists, so its absence then proves nothing; the next complete answer
 * decides. This worker's own projects are always in the local list.
 */
export function isRemovedProjectSession(
	s: Session,
	liveKeys: Set<string> | null,
	catalogIncomplete = false
): boolean {
	if (!liveKeys) return false;
	if (catalogIncomplete && s.is_remote) return false;
	// Remote checkouts stay on their owner. A missing local checkout catalog
	// entry cannot prove deletion of a named, replicated shared project.
	if (s.is_remote && s.project_v2_id && s.project_name) return false;
	// A chat this worker runs that names no project record is one the server
	// kept on purpose: removing a project keeps chats bound only by a shared
	// identity, and a record's delete clears project_id on any later chat.
	// Hidden, it could not be reopened; it stays listed under its identity.
	if (!s.is_remote && !s.project_id) return false;
	const key = projectKey(s);
	if (key === UNGROUPED_PROJECT) return false;
	if (liveKeys.has(key)) return false;
	if (s.project_id && liveKeys.has(s.project_id)) return false;
	if (s.origin && liveKeys.has(s.origin)) return false;
	if (s.project_v2_id && liveKeys.has(s.project_v2_id)) return false;
	if (s.link_group_id && liveKeys.has(s.link_group_id)) return false;
	return true;
}

/**
 * True when the owning install was deleted from the cluster registry.
 * Enrichment leaves `device_name` empty in that case. Local / this-device
 * sessions are never treated as removed.
 */
export function isRemovedDeviceSession(s: Session): boolean {
	return Boolean(s.is_remote) && !s.device_name;
}

/** Internal worker/command sessions never belong in the sidebar navigator. */
function isSidebarSession(s: Session): boolean {
	return !s.hidden;
}

/** Sessions the sidebar may list: not hidden, and not from a removed project or device. */
export function isVisibleSidebarSession(
	s: Session,
	liveKeys: Set<string> | null,
	catalogIncomplete = false
): boolean {
	return isSidebarSession(s) && !isRemovedProjectSession(s, liveKeys, catalogIncomplete)
		&& !isRemovedDeviceSession(s);
}

/**
 * Which sidepanel lane a row belongs to.
 *
 * `mode` is nullable on the server and was only ever written for voice calls,
 * so every pre-modes row arrives with it absent — those are code sessions, and
 * an unrecognised value falls back the same way rather than vanishing from all
 * three lists.
 */
export function sessionModeOf(s: Session): SessionMode {
	return normalizeSessionMode(s.mode);
}

/** Sessions the archive shelf owns (backend sets status='archived'). */
export function isArchived(s: Session): boolean {
	return s.status === 'archived'; // Decode old metadata only; never a sidebar lane or readonly state.
}

/** A sidebar row action. Unsnooze moves a snoozed row back to Active. */
export type CardAction = 'settle' | 'activate' | 'snooze' | 'unsnooze';

/**
 * The actions a row offers, in on-screen order. The first is what a left
 * swipe commits: Settle for an Active row, Move to Active for a settled or
 * snoozed one (a snooze whose time has passed counts as Active). When the
 * list can open the picker, every row that is not archived also offers
 * Snooze: a snoozed row to pick a new wake time, a settled one to come back
 * at a set time. A snoozed row also offers Settle, which ends its snooze.
 */
export function cardActions(
	s: Pick<Session, 'is_active' | 'status'> & Partial<Pick<Session, 'snoozed_until'>>,
	now: number = Date.now(),
	canSnooze = false
): CardAction[] {
	if (s.status === 'archived') return ['activate'];
	// A snooze whose time has passed is Active already, before the server says so.
	if (s.is_active || isSnoozeDue(s, now)) return canSnooze ? ['settle', 'snooze'] : ['settle'];
	if (isSnoozed(s, now)) return canSnooze ? ['unsnooze', 'snooze', 'settle'] : ['unsnooze', 'settle'];
	return canSnooze ? ['activate', 'snooze'] : ['activate'];
}

/**
 * What a touch or pen swipe commits in each direction. Left is the row's
 * first action (Settle, or Move to Active). Right is Snooze on any row that
 * offers it: a snooze needs a time, so the swipe only opens the picker and
 * the row stays where it is until one is picked. A row without Snooze has no
 * right swipe.
 */
export function swipeActions(actions: readonly CardAction[]): { left: CardAction; right: 'snooze' | null } {
	return { left: actions[0], right: actions.includes('snooze') ? 'snooze' : null };
}

/**
 * How many things a session is waiting on the user for: the single "Needs
 * you" count (spec §5) behind the sidebar row, the TurnNavigator dot and the
 * tab title. It unions the permission/question prompts (assistant confirms
 * are permission prompts), Vault requests and, for the open
 * session, a prose question. A remote session's owner state wins over the
 * local attention map, matching `deriveStatus`. Archived rows never count.
 *
 * The open session clears its background attention entry but a reconnect
 * snapshot can restore it, so its prompt count is the larger of the two
 * views of the same queue rather than their sum.
 */
export function needsYouCount(
	s: Pick<Session, 'status' | 'is_remote' | 'remote_runtime_state'> & Partial<Pick<Session, 'has_running_tasks' | 'parked_task_kind'>>,
	attention: { count: number } | null | undefined,
	vaultPending = 0,
	open: OpenSessionNeeds | null = null
): number {
	if (isArchived(s as Session)) return 0;
	const remoteWaiting = s.remote_runtime_state === 'permission' || s.remote_runtime_state === 'question' ? 1 : 0;
	const background = s.is_remote ? remoteWaiting : Math.max(0, attention?.count ?? 0);
	const prompts = open ? Math.max(background, open.permissions + open.questions) : background;
	const liveWork = s.is_remote
		? !!s.remote_runtime_state && s.remote_runtime_state !== 'idle'
		: s.has_running_tasks || !!s.parked_task_kind;
	return Math.max(0, vaultPending) + prompts + (open?.proseQuestion && !liveWork ? 1 : 0);
}

/** Whether a session is waiting on the user right now (see `needsYouCount`). */
export function sessionNeedsYou(
	s: Pick<Session, 'status' | 'is_remote' | 'remote_runtime_state'> & Partial<Pick<Session, 'has_running_tasks' | 'parked_task_kind'>>,
	attention: { count: number } | null | undefined,
	vaultPending = 0,
	open: OpenSessionNeeds | null = null
): boolean {
	return needsYouCount(s, attention, vaultPending, open) > 0;
}

/** The tab title with the number of things waiting on the user in front. */
export function attentionTitle(base: string, count: number): string {
	return count > 0 ? `(${count}) ${base}` : base;
}

/** Minimum touch target edge, in CSS px (WCAG 2.5.5 / platform guidance). */
export const MIN_TAP_TARGET = 44;

/**
 * Whether a tap at (x, y) lands on `rect` once it is grown, about its centre,
 * to at least `min` px each way. The PR chip on a session row is a 16 px line
 * of text inside lines that clip their overflow, so its touch target is
 * widened in hit-testing instead of in layout: the row keeps its density.
 */
export function withinTapTarget(
	rect: { left: number; top: number; width: number; height: number },
	x: number,
	y: number,
	min: number = MIN_TAP_TARGET
): boolean {
	const padX = Math.max(0, (min - rect.width) / 2);
	const padY = Math.max(0, (min - rect.height) / 2);
	return (
		x >= rect.left - padX &&
		x <= rect.left + rect.width + padX &&
		y >= rect.top - padY &&
		y <= rect.top + rect.height + padY
	);
}
