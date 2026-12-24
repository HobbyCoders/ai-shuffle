/**
 * Live worker presence for the runner pickers.
 *
 * The server derives each install's `online` flag from its heartbeat
 * (`last_seen` within 90 seconds) and pushes no event when it flips, so
 * presence is pulled. One shared list backs every picker: a menu that opens
 * asks for a refresh, and while anything that shows presence is on screen
 * (an open menu, a chip for a picked or owning worker) the list is refreshed
 * on a short interval. When nothing watches, nothing is requested.
 */

import { get, writable } from 'svelte/store';
import { listInstalls, type Install, type InstallsResponse } from '$lib/api/installs';

/** Refresh period while a watcher is active; well inside the 90 s online window. */
export const PRESENCE_REFRESH_MS = 15_000;

/** `null` until the first successful load. */
const store = writable<Install[] | null>(null);

export const workerInstalls = { subscribe: store.subscribe };

let inflight: Promise<Install[]> | null = null;
let watchers = 0;
let timer: ReturnType<typeof setInterval> | null = null;
/** Bumped by the test reset so stale requests and releases are ignored. */
let generation = 0;

/**
 * Reload the install registry. Concurrent callers share one request. A
 * failure rejects and leaves the last known list in place; callers decide
 * how to surface it.
 *
 * A caller with its own deadline passes `signal`: when it aborts, that caller
 * stops waiting and the next call asks again instead of joining the stuck read.
 */
export function refreshWorkerPresence({ signal }: { signal?: AbortSignal } = {}): Promise<Install[]> {
	if (inflight) return signal ? untilAborted(inflight, signal) : inflight;
	const gen = generation;
	let pending: Promise<InstallsResponse>;
	try {
		pending = Promise.resolve(signal ? listInstalls({ signal }) : listInstalls());
	} catch (e) {
		pending = Promise.reject(e);
	}
	const request: Promise<Install[]> = pending.then((res) => {
		// A read given up on never replaces the list a later one brought.
		if (gen === generation && (inflight === request || get(store) === null)) store.set(res.installs);
		return res.installs;
	});
	inflight = request;
	void request.then(
		() => { if (inflight === request) inflight = null; },
		() => { if (inflight === request) inflight = null; }
	);
	return request;
}

function untilAborted(request: Promise<Install[]>, signal: AbortSignal): Promise<Install[]> {
	return new Promise((resolve, reject) => {
		const abort = () => {
			if (inflight === request) inflight = null;
			reject(signal.reason);
		};
		if (signal.aborted) return abort();
		signal.addEventListener('abort', abort, { once: true });
		request.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
	});
}

function tick() {
	// A hidden tab cannot show the dots; skip the request until it is visible.
	if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
	refreshWorkerPresence().catch(() => {
		// Keep the last known presence; the next tick tries again.
	});
}

/**
 * Keep presence fresh while the caller shows it. Loads the list at once if
 * it was never loaded. Returns the release function; the interval stops when
 * the last watcher releases.
 */
export function watchWorkerPresence(): () => void {
	watchers += 1;
	if (!timer) timer = setInterval(tick, PRESENCE_REFRESH_MS);
	if (get(store) === null) tick();
	const gen = generation;
	let released = false;
	return () => {
		if (released || gen !== generation) return;
		released = true;
		watchers -= 1;
		if (watchers <= 0 && timer) {
			clearInterval(timer);
			timer = null;
			watchers = 0;
		}
	};
}

/**
 * Whether an install row stands for the given owner id (install, device or
 * legacy instance id). A network worker's row `id` is its device id, while a
 * picked runner or a session row may carry its instance id: compare through
 * this, never with `===` on `id`.
 */
export function matches(install: Install, id: string): boolean {
	return install.id === id || install.device_id === id || install.legacy_instance_id === id;
}

/** A saved Runs on pick can name this worker by either device or instance id. */
export function isLocalRunner(installs: Install[] | null, id?: string | null): boolean {
	return !id || !!installs?.some(worker => worker.is_self && matches(worker, id));
}

/**
 * Presence of one worker, looked up by any of its ids, else by its display
 * name. `null` means unknown: not loaded yet, or not in the registry.
 */
export function presenceOf(
	installs: Install[] | null,
	ids: Array<string | null | undefined>,
	name?: string | null
): boolean | null {
	if (!installs) return null;
	for (const id of ids) {
		if (!id) continue;
		const hit = installs.find((i) => matches(i, id));
		if (hit) return hit.online;
	}
	if (name) {
		const named = installs.filter((i) => i.device_name === name);
		// A name shared by two workers cannot say which one owns the chat.
		if (named.length === 1) return named[0].online;
	}
	return null;
}

/** Test hook: forget the cached list and stop any interval. */
export function resetWorkerPresence(): void {
	generation += 1;
	store.set(null);
	inflight = null;
	watchers = 0;
	if (timer) {
		clearInterval(timer);
		timer = null;
	}
}
