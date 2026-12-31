/**
 * Which worker the phone app is connected to, and how to connect it to
 * another one (issue #1816).
 *
 * This is the APP's connection — the worker whose UI and chats this phone
 * shows — and is kept apart from a chat's "Runs on" worker, which the chat
 * controls move.
 *
 * Two lists describe the workers. The app's (`worker-list` capability) says
 * which ones this phone can connect to and which was used last. The page's own
 * directory (`/cluster/installs`) knows what their chats are doing. They are
 * matched by origin, so each worker shows once. Only an origin that names one
 * worker counts: anything less leaves the row without facts, never with
 * another worker's.
 *
 * Switching is the app's own job, offered four ways, best first:
 *  - `worker-list`: ask the app to connect to one of its workers by id.
 *  - `worker-switch` capability: navigate the phone UI to
 *    `/mobile/?connect=<worker origin>`; the app intercepts it, finds that
 *    paired worker and reopens chat there.
 *  - a plain browser (no app runtime): open that worker's own /mobile/.
 *  - an app without either: say so.
 */
import { workerDisplayName } from '$lib/components/ui/worker-name';
import type { LineState } from '$lib/components/ui/StateLine.svelte';
import { originOf, type NativeWorker } from '$lib/api/native-shell';
import type { Install } from '$lib/api/installs';
import type { Session } from '$lib/api/sessions';

/** Native capability name an app build adds once it handles `?connect=`. */
export const WORKER_SWITCH_CAPABILITY = 'worker-switch';

export interface ConnectionWorker {
	id: string;
	name: string;
	/** null: nobody knows. */
	online: boolean | null;
	current: boolean;
	/** Chats at work, and chats waiting for the owner. */
	running: number;
	needs: number;
	/** Whether the page sees this worker's chats, so "Idle" is a fact. */
	known: boolean;
	baseUrl: string | null;
	/** The app's id for it: connect by this. Then `id` is the same one. */
	appId?: string;
	/** What the account's other workers call it (application updates). */
	deviceId?: string;
	/** False: the app has to be signed in to it first. */
	authorized?: boolean;
}

/** A session counts as running while a turn or background work is live. */
export function sessionRunning(session: Session, streaming: ReadonlySet<string>): boolean {
	if (streaming.has(session.id)) return true;
	if (session.work_started_at) return true;
	// Waiting only on a wake-up it scheduled: nothing of it runs until then.
	if (session.next_wake_at && !session.parked_task_kind) return false;
	if (session.has_running_tasks) return true;
	return session.remote_runtime_state === 'working' || session.remote_runtime_state === 'parked';
}

function ownerKeys(install: Install): string[] {
	return [install.id, install.device_id, install.legacy_instance_id].filter((v): v is string => !!v);
}

/**
 * The page's own directory: each worker with what its chats are doing.
 * `currentOnline` is fresh connection evidence from the page's bounded worker
 * refresh (false on failure/offline, true on success). Without it, use the
 * directory's state, including for self: a cached page is not proof of reachability.
 */
export function connectionWorkers(
	installs: readonly Install[],
	sessions: readonly Session[],
	streaming: ReadonlySet<string>,
	currentOnline?: boolean,
	needsYou: ReadonlySet<string> = new Set()
): ConnectionWorker[] {
	const usable = installs.filter((i) => i.approved !== false && !i.revoked_at);
	const rows = usable.map((install) => {
		const keys = ownerKeys(install);
		const own = sessions.filter((s) => !s.parent_session_id
			&& (install.is_self ? !s.is_remote : !!s.is_remote && keys.includes(s.owner_device_id || s.instance_id || '')));
		const needs = own.filter((s) => needsYou.has(s.id)).length;
		return {
			used: own.reduce((last, s) => (s.updated_at > last ? s.updated_at : last), ''),
			worker: {
				id: install.id,
				name: workerDisplayName(install.device_name, install.is_self ? 'Local' : 'Worker'),
				online: install.is_self ? (currentOnline ?? install.online) : install.online,
				current: !!install.is_self,
				running: own.filter((s) => !needsYou.has(s.id) && sessionRunning(s, streaming)).length,
				needs,
				known: true,
				baseUrl: install.base_url,
				deviceId: install.device_id
			}
		};
	});
	return byUse(rows.sort((a, b) => (a.used < b.used ? 1 : a.used > b.used ? -1 : a.worker.name.localeCompare(b.worker.name))).map((r) => r.worker));
}

/** Current first, then who waits for the owner, then as they came (last used first), offline last. */
function byUse(workers: ConnectionWorker[]): ConnectionWorker[] {
	const rank = (w: ConnectionWorker) => (w.current ? 0 : w.online === false ? 3 : w.needs ? 1 : 2);
	return [...workers].sort((a, b) => rank(a) - rank(b));
}

/** What tells one row from another. The app's ids and the directory's are not one set. */
export function workerKey(worker: ConnectionWorker): string {
	return worker.appId ? `app:${worker.appId}` : worker.id;
}

/**
 * The app's list with the directory's facts, each worker once. Only the app can
 * connect this phone, so a worker it does not know is left out; the one the
 * page is on always shows.
 */
export function mergeWorkers(directory: readonly ConnectionWorker[], app: readonly NativeWorker[] | null, currentOnline?: boolean): ConnectionWorker[] {
	if (!app?.length) return [...directory];
	const self = directory.find((w) => w.current);
	/** Two workers behind one address (an old install and its replacement) name neither. */
	const at = (origin: string | null) => {
		const there = origin ? directory.filter((w) => originOf(w.baseUrl) === origin) : [];
		return there.length === 1 ? there[0] : undefined;
	};
	// The app says which one this page is on. Where an address says otherwise, the page knows best.
	const own = self && app.find((w) => at(w.origin) === self);
	const said = app.find((w) => w.current);
	const wrong = !!said?.origin && said !== own && (!!own || !!at(said.origin));
	const here = said && !wrong ? said : own;
	const merged = app.filter((entry) => entry === here || entry !== own).map((entry): ConnectionWorker => {
		const current = entry === here;
		const match = current ? self : at(entry.origin);
		return {
			id: entry.id,
			name: workerDisplayName(entry.name, current ? 'Local' : 'Worker'),
			online: current ? (currentOnline ?? entry.online) : (entry.online ?? match?.online ?? null),
			current,
			running: match?.running ?? 0,
			needs: match?.needs ?? 0,
			known: !!match,
			baseUrl: match?.baseUrl ?? entry.origin,
			appId: entry.id,
			deviceId: match?.deviceId,
			authorized: entry.authorized
		};
	});
	return byUse(self && !here ? [self, ...merged] : merged);
}

/** How a worker stands: one line and at most two words. */
export function workerState(worker: ConnectionWorker): { line: LineState | null; text: string } {
	if (worker.online === false) return { line: null, text: 'Offline' };
	if (worker.authorized === false) return { line: null, text: 'Sign in' };
	if (worker.needs) return { line: 'needs', text: worker.needs === 1 ? 'Needs you' : `${worker.needs} need you` };
	if (worker.running) return { line: 'working', text: `${worker.running} working` };
	if (worker.online === null) return { line: null, text: '' };
	return { line: 'done', text: worker.known ? 'Idle' : 'Online' };
}

export type SwitchRoute =
	| { kind: 'current' }
	| { kind: 'native'; id: string }
	| { kind: 'app'; url: string }
	| { kind: 'browser'; url: string }
	| { kind: 'unavailable'; reason: string };

/** How a tap on `worker` connects the app to it. */
export function switchRoute(
	worker: ConnectionWorker,
	env: { inApp: boolean; canSwitch: boolean; pageUrl: string }
): SwitchRoute {
	if (worker.current) return { kind: 'current' };
	// The app knows best what it can reach, and answers with a reason.
	if (worker.appId) return { kind: 'native', id: worker.appId };
	const target = originOf(worker.baseUrl);
	if (!target) return { kind: 'unavailable', reason: `${worker.name} has no address to connect to` };
	if (worker.online === false) return { kind: 'unavailable', reason: `${worker.name} is offline` };
	if (env.inApp && env.canSwitch) {
		const url = new URL(env.pageUrl);
		const base = url.pathname.startsWith('/mobile') ? '/mobile/' : '/';
		return { kind: 'app', url: `${url.origin}${base}?connect=${encodeURIComponent(target)}` };
	}
	if (!env.inApp) return { kind: 'browser', url: `${target}/mobile/` };
	return { kind: 'unavailable', reason: 'Update the app to switch workers here' };
}
