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
 *
 * Which chat is the agent's is remembered on this device: until the first
 * answer its conversation would otherwise stand in the lanes as an ordinary
 * chat, with Settle and Snooze on it. It is remembered for one account, and
 * only to draw with: `confirm` asks before anything is changed on its word.
 */
import { getOwnerAgent, renameOwnerAgent, retireOwnerAgent, startOwnerAgent, type OwnerAgent } from '$lib/api/owner-agent';
import { resourceSync } from '$lib/services/resource-sync';

const POLL_MS = 60_000;
const REMEMBERED_KEY = 'aishuffle:owner-agent';

let current = $state<OwnerAgent | null>(null);
let loaded = $state(false);
let starting = $state(false);
// A reset retires every request already on its way.
let epoch = 0;
let inflight: Promise<OwnerAgent | null> | null = null;
let watchers = 0;
let stopWatching: (() => void) | null = null;
/** The account the answers belong to; without one nothing is remembered. */
let account: string | null = null;

function remember(agent: OwnerAgent | null): void {
	try {
		if (agent && account) {
			const { id, name, conversation_session_id } = agent;
			localStorage.setItem(REMEMBERED_KEY, JSON.stringify({ account, id, name, conversation_session_id }));
		} else localStorage.removeItem(REMEMBERED_KEY);
	} catch {
		/* storage is unavailable: the row waits for the first answer */
	}
}

/** The agent this device last saw. Its status is not known yet, so nothing is claimed. */
function remembered(): OwnerAgent | null {
	try {
		const saved = JSON.parse(localStorage.getItem(REMEMBERED_KEY) ?? 'null');
		if (!account || saved?.account !== account) return null;
		if (typeof saved.id !== 'string' || typeof saved.name !== 'string' || typeof saved.conversation_session_id !== 'string') return null;
		return { id: saved.id, name: saved.name, conversation_session_id: saved.conversation_session_id, home_device_id: null, status: 'idle', waiting_count: 0 };
	} catch {
		return null;
	}
}

/** Take an answer about the agent. */
function hold(agent: OwnerAgent | null): void {
	current = agent;
	loaded = true;
	remember(agent);
}

function refresh(): Promise<OwnerAgent | null> {
	if (inflight) return inflight;
	const mine = epoch;
	const request = getOwnerAgent()
		.then((agent) => {
			if (mine === epoch) hold(agent);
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
 * Whether the agent shown is the server's word, asking once when it is not
 * yet. False: it could not be reached, so do nothing to "the agent". Where
 * nobody watches (a sign-in that has no agent) there is nothing to ask.
 */
async function confirm(): Promise<boolean> {
	if (!loaded && watchers) await refresh();
	return loaded || !watchers;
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
		if (mine === epoch) hold(agent);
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
	hold(null);
}

/**
 * Rename the agent: everything that names it follows at once, and a request
 * already on its way can't bring the old name back. Rejects with the API
 * error, keeping the name shown.
 */
async function rename(name: string): Promise<void> {
	const mine = epoch;
	const agent = await renameOwnerAgent(name);
	if (mine !== epoch) return; // Retired or signed out meanwhile.
	epoch++;
	inflight = null;
	hold(agent);
}

function beginWatching(): () => void {
	if (!loaded) current ??= remembered();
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
	confirm,
	start,
	rename,
	retire,
	/** Keep the answer fresh while something shows it, for `owner` (their account's key); returns the stop. */
	watch(owner: string | null = null): () => void {
		account = owner;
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
		remember(null);
	}
};
