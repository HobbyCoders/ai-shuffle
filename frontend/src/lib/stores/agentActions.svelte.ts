/**
 * Live state of the agent's pending actions (#2261, phase 2): what each
 * approval card shows has happened, and what the waiting strip counts.
 *
 * The cards in the thread say what was proposed (the post's
 * `proposed_actions`); this store asks the actions API what happened since.
 * It asks:
 *  - when a card it has not seen is drawn (a post arrived, or the thread was
 *    reloaded): those ids, and the waiting list with them;
 *  - after the owner's own decision: that answer at once, then the list;
 *    after an approval, again a few times over the next half minute while the
 *    app sends it, so "Waiting to send" turns into what happened;
 *  - every minute while the agent conversation is open and the page is
 *    visible, and when the page becomes visible again, so a decision made on
 *    another device or in the chat app shows here too.
 * Nothing is kept across a reload: every card asks again, so a reload or a
 * second device always shows what the agent's worker holds.
 *
 * The strip's count is `state=needs_owner` (waiting, handed or unsure): the
 * same rule the server uses for the sidebar's `waiting_count`.
 */
import {
	AgentActionError,
	MAX_ACTION_IDS,
	decideAgentAction,
	listAgentActions,
	type AgentAction,
	type AgentActionDecision
} from '$lib/api/owner-agent';
import { ownerAgent } from '$lib/stores/agent.svelte';
import { isFinished } from '$lib/utils/agent-action';
import { randomUUID } from '$lib/utils/id';

const POLL_MS = 60_000;
/** Cards drawn in the same moment (a reload) share one request. */
const BATCH_MS = 40;
/** After an approval: ask again at these delays while a card is still sending. */
const FOLLOW_UP_MS = [2_000, 5_000, 10_000, 20_000];

let byId = $state<Record<string, AgentAction>>({});
/** Ids the API said do not exist (or were not returned when asked by id). */
let missing = $state<Record<string, true>>({});
let waitingIds = $state<string[]>([]);
let waitingLoaded = $state(false);
/** The last refusal to list ("can't reach the agent's worker"), cleared by the next answer. */
let unavailable = $state<string | null>(null);

const tracked = new Map<string, number>();
const pendingIds = new Set<string>();
let batchTimer: ReturnType<typeof setTimeout> | null = null;
let epoch = 0;
let watchers = 0;
let stopWatching: (() => void) | null = null;
let followTimer: ReturnType<typeof setTimeout> | null = null;
let followStep = 0;

/**
 * The owner's decision on its way, per action: kept here, not on the card,
 * so switching chats or scrolling the card out of the drawn window and back
 * neither unlocks its buttons nor forgets the request id.
 */
let busyById = $state<Record<string, AgentActionDecision>>({});
const inflightDecisions = new Map<string, Promise<AgentAction>>();
/**
 * The last tap per action that got no definite answer (no reply, a timeout,
 * or the agent's worker could not be asked): the same tap again goes under
 * the same request id, so the server answers it as the first one instead of
 * acting twice (a resend above all). `at` and `attempts` are the row as it
 * stood then: once the row moves on (a later update, another attempt count)
 * the tap reached the server and is forgotten, and its request id joins
 * `delivered` so a late failure of that same request is not reported as
 * "couldn't reach". A Send again after that is a new tap, sent with the new
 * attempt count: the server refuses one made on a card that predates it.
 */
interface Unanswered {
	decision: AgentActionDecision;
	requestId: string;
	key: string;
	at: string | null;
	attempts: number;
}
const unanswered = new Map<string, Unanswered>();
const delivered = new Set<string>();

function newer(a: AgentAction | undefined, b: AgentAction): boolean {
	if (!a) return true;
	const at = Date.parse(a.updated_at ?? '');
	const bt = Date.parse(b.updated_at ?? '');
	// Same or unknown times: the later answer wins.
	return Number.isNaN(at) || Number.isNaN(bt) || bt >= at;
}

/** Whether `action` is a later version of the row an unanswered tap was made on. */
function movedOn(tap: Unanswered, action: AgentAction): boolean {
	if ((action.attempts ?? 0) !== tap.attempts) return true;
	const before = Date.parse(tap.at ?? '');
	const now = Date.parse(action.updated_at ?? '');
	return !Number.isNaN(before) && !Number.isNaN(now) && now > before;
}

function store(actions: AgentAction[]): void {
	if (!actions.length) return;
	const next = { ...byId };
	let changed = false;
	for (const action of actions) {
		if (newer(next[action.id], action)) {
			next[action.id] = action;
			changed = true;
		}
		const tap = unanswered.get(action.id);
		if (tap && movedOn(tap, action)) {
			unanswered.delete(action.id);
			if (inflightDecisions.has(action.id)) delivered.add(tap.requestId);
		}
	}
	if (changed) byId = next;
	if (actions.some((a) => missing[a.id])) {
		const left = { ...missing };
		for (const a of actions) delete left[a.id];
		missing = left;
	}
}

function chunks<T>(list: T[], size: number): T[][] {
	const out: T[][] = [];
	for (let i = 0; i < list.length; i += size) out.push(list.slice(i, i + size));
	return out;
}

async function fetchIds(ids: string[], mine: number): Promise<void> {
	for (const part of chunks(ids, MAX_ACTION_IDS)) {
		const actions = await listAgentActions('all', { ids: part, limit: MAX_ACTION_IDS });
		if (mine !== epoch) return;
		store(actions);
		const got = new Set(actions.map((a) => a.id));
		forget(part.filter((id) => !got.has(id)));
	}
}

/**
 * Actions the agent's worker no longer has (asked by id and not returned, or
 * a decision answered 404: the agent was retired, perhaps on another
 * device): their cards stop offering buttons and say so.
 */
function forget(ids: string[]): void {
	if (!ids.length) return;
	missing = { ...missing, ...Object.fromEntries(ids.map((id) => [id, true as const])) };
	if (ids.some((id) => byId[id])) {
		const left = { ...byId };
		for (const id of ids) delete left[id];
		byId = left;
	}
	waitingIds = waitingIds.filter((id) => !ids.includes(id));
	for (const id of ids) unanswered.delete(id);
}

async function fetchWaiting(mine: number): Promise<void> {
	const actions = await listAgentActions('needs_owner', { limit: 200 });
	if (mine !== epoch) return;
	store(actions);
	waitingIds = actions.map((a) => a.id);
	waitingLoaded = true;
}

let inflight: Promise<void> | null = null;
let again = false;

/**
 * Ask for the waiting list and every drawn card that can still change (or
 * that was never answered). A call while one is on its way runs once more
 * after it, so an answer never predates the event that asked.
 */
function refresh(): Promise<void> {
	if (inflight) {
		again = true;
		return inflight;
	}
	const mine = epoch;
	const ids = new Set(pendingIds);
	pendingIds.clear();
	for (const id of tracked.keys()) {
		const known = byId[id];
		if (!known || !isFinished(known.status)) ids.add(id);
	}
	const run = (async () => {
		try {
			await Promise.all([fetchWaiting(mine), ids.size ? fetchIds([...ids], mine) : Promise.resolve()]);
			if (mine === epoch) unavailable = null;
		} catch (error) {
			if (mine !== epoch) return;
			// Kept: the last answer stays on the cards; the ids are asked again next time.
			for (const id of ids) if (!byId[id]) pendingIds.add(id);
			unavailable = error instanceof AgentActionError ? error.message : 'The waiting actions could not be loaded.';
		}
	})().finally(() => {
		if (inflight === run) inflight = null;
		if (again && mine === epoch) {
			again = false;
			void refresh();
		}
	});
	inflight = run;
	return run;
}

function scheduleBatch(): void {
	if (batchTimer) return;
	batchTimer = setTimeout(() => {
		batchTimer = null;
		void refresh();
	}, BATCH_MS);
}

/**
 * Register drawn cards; returns the release. A card this store has not
 * answered for makes it ask (with the waiting list, since a new card usually
 * means a new post).
 */
function track(ids: string[]): () => void {
	let fresh = false;
	for (const id of ids) {
		tracked.set(id, (tracked.get(id) ?? 0) + 1);
		if (!byId[id] && !missing[id]) {
			pendingIds.add(id);
			fresh = true;
		}
	}
	if (fresh) scheduleBatch();
	let released = false;
	return () => {
		if (released) return;
		released = true;
		for (const id of ids) {
			const n = (tracked.get(id) ?? 1) - 1;
			if (n <= 0) tracked.delete(id);
			else tracked.set(id, n);
		}
	};
}

/** Whether a drawn card is approved and still on its way. */
function sending(): boolean {
	for (const id of tracked.keys()) {
		const status = byId[id]?.status;
		if (status === 'approved' || status === 'executing') return true;
	}
	return false;
}

function scheduleFollowUp(): void {
	if (followTimer) clearTimeout(followTimer);
	followTimer = null;
	if (followStep >= FOLLOW_UP_MS.length) return;
	const mine = epoch;
	followTimer = setTimeout(async () => {
		followTimer = null;
		followStep += 1;
		await refresh();
		if (mine === epoch && sending()) scheduleFollowUp();
	}, FOLLOW_UP_MS[followStep]);
}

/** Ask again shortly while what the owner approved is being sent (bounded). */
function followUp(): void {
	followStep = 0;
	scheduleFollowUp();
}

/**
 * Whether a refused call may still have been applied: no reply at all, a
 * timeout, a server error, or the agent's worker could not be asked (a
 * forwarded decision whose reply was lost is answered `unavailable`).
 */
function undetermined(error: unknown): boolean {
	if (!(error instanceof AgentActionError)) return true;
	return error.code === 'unavailable' || error.status === 0 || error.status === 408 || error.status >= 500;
}

async function send(
	id: string,
	decision: AgentActionDecision,
	expectedHash: string,
	editedPayload: Record<string, unknown> | null,
	expectedAttempts: number | undefined,
	requestId: string | undefined
): Promise<AgentAction> {
	const known = byId[id];
	// The attempt count of the row the card draws (a resend sends it).
	const attempts = expectedAttempts ?? known?.attempts ?? 0;
	// The same tap (decision, hash, edit, attempt count) after no definite
	// answer reuses its request id; anything else is a new request.
	const key = JSON.stringify([expectedHash, editedPayload, attempts]);
	const tap = unanswered.get(id);
	const reuse = tap && tap.decision === decision && tap.key === key ? tap.requestId : null;
	const mine = epoch;
	unanswered.set(id, {
		decision, key, requestId: requestId ?? reuse ?? randomUUID(),
		at: reuse ? tap!.at : known?.updated_at ?? null,
		attempts: reuse ? tap!.attempts : attempts
	});
	const sent = unanswered.get(id)!.requestId;
	try {
		const { action } = await decideAgentAction(id, decision, {
			expectedHash, editedPayload, requestId: sent, expectedAttempts: attempts
		});
		if (mine !== epoch) return action;
		unanswered.delete(id);
		store([action]);
		if (!['waiting', 'handed', 'unsure'].includes(action.status)) waitingIds = waitingIds.filter((w) => w !== id);
		if (action.status === 'approved' || action.status === 'executing') followUp();
		return action;
	} catch (error) {
		if (mine === epoch) {
			if (!undetermined(error) && unanswered.get(id)?.requestId === sent) unanswered.delete(id);
			if (error instanceof AgentActionError && error.action) store([error.action]);
			if (error instanceof AgentActionError && (error.code === 'not_found' || error.status === 404)) forget([id]);
			// No answer, but the row has moved on since this tap: it reached the
			// server. The card already shows what happened; no "try again".
			const now = byId[id];
			if (undetermined(error) && delivered.has(sent) && now) return now;
		}
		throw error;
	} finally {
		delivered.delete(sent);
		if (mine === epoch) {
			void refresh();
			void ownerAgent.refresh();
		}
	}
}

/**
 * The owner's decision on one action. Resolves to the action as it stands
 * now; rejects with an AgentActionError whose `action` (when present) is the
 * current version, which is stored so the card redraws from it. The waiting
 * list and the sidebar's count are asked again either way.
 *
 * One at a time per action: a call while one is on its way gets that one's
 * answer (no second request). `expectedAttempts` is the attempt count of the
 * row the card draws (by default the one this store holds). `requestId`
 * overrides the id the store picks (tests).
 */
function decide(
	id: string,
	decision: AgentActionDecision,
	{ expectedHash, editedPayload = null, expectedAttempts, requestId }: {
		expectedHash: string;
		editedPayload?: Record<string, unknown> | null;
		expectedAttempts?: number;
		requestId?: string;
	}
): Promise<AgentAction> {
	const running = inflightDecisions.get(id);
	if (running) return running;
	busyById = { ...busyById, [id]: decision };
	const mine = epoch;
	const run = send(id, decision, expectedHash, editedPayload, expectedAttempts, requestId).finally(() => {
		if (inflightDecisions.get(id) === run) inflightDecisions.delete(id);
		if (mine === epoch) {
			const rest = { ...busyById };
			delete rest[id];
			busyById = rest;
		}
	});
	inflightDecisions.set(id, run);
	return run;
}

function beginWatching(): () => void {
	void refresh();
	const tick = () => {
		if (typeof document === 'undefined' || document.visibilityState === 'visible') void refresh();
	};
	const timer = setInterval(tick, POLL_MS);
	const onVisible = () => {
		if (document.visibilityState === 'visible') void refresh();
	};
	document.addEventListener('visibilitychange', onVisible);
	return () => {
		clearInterval(timer);
		document.removeEventListener('visibilitychange', onVisible);
	};
}

function oldestFirst(a: AgentAction, b: AgentAction): number {
	return (Date.parse(a.created_at ?? '') || 0) - (Date.parse(b.created_at ?? '') || 0);
}

export const agentActions = {
	/** The action as the API last answered, or undefined before that. */
	get(id: string): AgentAction | undefined {
		return byId[id];
	},
	/** Whether the API said this action does not exist. */
	isMissing(id: string): boolean {
		return !!missing[id];
	},
	/** Waiting, handed or unsure actions, oldest first. */
	get waiting(): AgentAction[] {
		return waitingIds.map((id) => byId[id]).filter((a): a is AgentAction => !!a && ['waiting', 'handed', 'unsure'].includes(a.status)).sort(oldestFirst);
	},
	/** Whether the waiting list has been answered at least once. */
	get waitingLoaded(): boolean {
		return waitingLoaded;
	},
	/** Why the last list failed (the agent's worker can't be reached), or null. */
	get unavailable(): string | null {
		return unavailable;
	},
	/** The decision on its way for this action, or null. */
	busy(id: string): AgentActionDecision | null {
		return busyById[id] ?? null;
	},
	track,
	refresh,
	decide,
	/** Keep the answers fresh while the agent conversation is open; returns the stop. */
	watch(): () => void {
		watchers += 1;
		if (watchers === 1) stopWatching = beginWatching();
		let stopped = false;
		return () => {
			if (stopped) return;
			stopped = true;
			watchers -= 1;
			if (watchers === 0) {
				stopWatching?.();
				stopWatching = null;
				// Nothing asks once the conversation is left: no follow-up, and no
				// first ask for cards that are no longer drawn.
				if (followTimer) clearTimeout(followTimer);
				followTimer = null;
				if (batchTimer && tracked.size === 0) {
					clearTimeout(batchTimer);
					batchTimer = null;
				}
			}
		};
	},
	/**
	 * Forget every answer (sign-out, loss of owner rights, the agent retired)
	 * and drop answers on their way. Nothing is asked until something asks
	 * again. Cards still drawn stay registered (each releases itself when it
	 * goes) and are asked for afresh by the next refresh.
	 */
	reset(): void {
		epoch++;
		inflight = null;
		again = false;
		if (batchTimer) clearTimeout(batchTimer);
		batchTimer = null;
		if (followTimer) clearTimeout(followTimer);
		followTimer = null;
		followStep = 0;
		pendingIds.clear();
		inflightDecisions.clear();
		unanswered.clear();
		delivered.clear();
		busyById = {};
		byId = {};
		missing = {};
		waitingIds = [];
		waitingLoaded = false;
		unavailable = null;
	}
};
