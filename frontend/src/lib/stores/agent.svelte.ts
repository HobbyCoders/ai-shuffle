/**
 * The owner's always-on agent as this worker sees it (issue #2261): the
 * pinned sidebar row, the "Start your agent on …" entry and the first-run
 * greeting all read it.
 *
 * `GET /owner/agent` is asked when the sidebar mounts, every minute while
 * the page is visible, when it becomes visible again, when the "Runs on" menu
 * opens, and when a worker says the agent changed (the `owner_agent` live-sync
 * name: a post arrived or an action was decided). Another worker learns about
 * a new agent from the `agent_directory:` copy that worker publishes, so the
 * row turns up there within a minute. A failed request keeps the last answer:
 * a blip must not make the row vanish or bring the start entry back.
 */
import { getOwnerAgent, retireOwnerAgent, startOwnerAgent, type OwnerAgent } from '$lib/api/owner-agent';
import { resourceSync } from '$lib/services/resource-sync';

const POLL_MS = 60_000;

let current = $state<OwnerAgent | null>(null);
let loaded = $state(false);
let starting = $state(false);
// A reset retires every request already on its way.
let epoch = 0;
let inflight: Promise<OwnerAgent | null> | null = null;
let watchers = 0;
let stopWatching: (() => void) | null = null;

function refresh(): Promise<OwnerAgent | null> {
	if (inflight) return inflight;
	const mine = epoch;
	const request = getOwnerAgent()
		.then((agent) => {
			if (mine === epoch) {
				current = agent;
				loaded = true;
			}
			return agent;
		})
		.catch(() => current)
		.finally(() => {
			if (inflight === request) inflight = null;
		});
	inflight = request;
	return request;
}

/**
 * Create the agent on `workerId` (null: this worker). Resolves to the agent,
 * which the caller opens; rejects with the API error, whose detail is the
 * server's sentence. A second call while one is on its way is refused.
 */
async function start(workerId: string | null): Promise<OwnerAgent> {
	if (starting) throw new Error('Your agent is already being started.');
	starting = true;
	const mine = epoch;
	try {
		const agent = await startOwnerAgent(workerId);
		if (mine === epoch) {
			current = agent;
			loaded = true;
		}
		return agent;
	} finally {
		starting = false;
	}
}

/**
 * Retire the agent. On success (or when none was active) the row goes and the
 * start entry returns at once; a request already on its way can't bring the
 * old answer back. Rejects with the API error, keeping the agent shown.
 */
async function retire(): Promise<void> {
	await retireOwnerAgent();
	epoch++;
	inflight = null;
	current = null;
	loaded = true;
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
	const unsubscribe = resourceSync.subscribe(['owner_agent'], refresh);
	return () => {
		unsubscribe();
		clearInterval(timer);
		document.removeEventListener('visibilitychange', onVisible);
	};
}

export const ownerAgent = {
	/** The agent, or null when none exists (or before the first answer). */
	get current(): OwnerAgent | null {
		return current;
	},
	/** Whether this worker has answered at least once. */
	get loaded(): boolean {
		return loaded;
	},
	/** A start request is on its way. */
	get starting(): boolean {
		return starting;
	},
	/** The agent's conversation id, if there is one. */
	get conversationId(): string | null {
		return current?.conversation_session_id ?? null;
	},
	/** Whether `sessionId` is the agent's conversation. */
	isConversation(sessionId: string | null | undefined): boolean {
		return !!sessionId && sessionId === current?.conversation_session_id;
	},
	refresh,
	start,
	retire,
	/** Keep the answer fresh while something shows it; returns the stop. */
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
	/** Forget the answer (sign-out) and drop requests on their way. */
	reset(): void {
		epoch++;
		inflight = null;
		current = null;
		loaded = false;
	}
};
