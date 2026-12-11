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

function newer(a: AgentAction | undefined, b: AgentAction): boolean {
	if (!a) return true;
	const at = Date.parse(a.updated_at ?? '');
	const bt = Date.parse(b.updated_at ?? '');
	// Same or unknown times: the later answer wins.
	return Number.isNaN(at) || Number.isNaN(bt) || bt >= at;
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
		const gone = part.filter((id) => !got.has(id));
		if (gone.length) missing = { ...missing, ...Object.fromEntries(gone.map((id) => [id, true as const])) };
	}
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

/**
 * The owner's decision. Resolves to the action as it stands now; rejects
 * with an AgentActionError whose `action` (when present) is the current
 * version, which is stored so the card redraws from it. The waiting list
 * and the sidebar's count are asked again either way.
 */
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

async function decide(
	id: string,
	decision: AgentActionDecision,
	{ expectedHash, editedPayload = null, requestId = randomUUID() }: {
		expectedHash: string;
		editedPayload?: Record<string, unknown> | null;
		requestId?: string;
	}
): Promise<AgentAction> {
	try {
		const { action } = await decideAgentAction(id, decision, { expectedHash, editedPayload, requestId });
		store([action]);
		if (!['waiting', 'handed', 'unsure'].includes(action.status)) waitingIds = waitingIds.filter((w) => w !== id);
		if (action.status === 'approved' || action.status === 'executing') followUp();
		return action;
	} catch (error) {
		if (error instanceof AgentActionError && error.action) store([error.action]);
		throw error;
	} finally {
		void refresh();
		void ownerAgent.refresh();
	}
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
			}
		};
	},
	/** Forget everything (sign-out, tests) and drop answers on their way. */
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
		tracked.clear();
		byId = {};
		missing = {};
		waitingIds = [];
		waitingLoaded = false;
		unavailable = null;
	}
};
