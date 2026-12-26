/**
 * Messages from the phone UI to the Android app's shell over its
 * `shuffleShell` web-message bridge (android/.../ui/MobileUi.kt
 * `SHELL_BRIDGE`), scoped like `shuffleFileSave` to the top-level phone UI
 * page on the paired worker.
 *
 * The app draws its own worker-name bar until the page says it names the
 * worker itself, so a worker UI from before that keeps the app's.
 *
 * With the `worker-list` capability the app tells the page which workers this
 * phone knows (`shuffleworkers`), connects to one by id, says how that went
 * (`shuffleconnect`), and opens its own pages by section. What it sends is
 * untrusted input: read here, checked, and only ever shown as text. Older app
 * builds have a Workers screen and maybe their own Settings instead
 * (`openNativeWorkers`, `openNativeAppSettings`).
 *
 * The bridge object exists only in app builds that install the listener;
 * everywhere else these calls do nothing and report false.
 */
import { get } from 'svelte/store';
import { isBundledMobile, nativeCapability } from '$lib/api/runtime';
import { hangup, isCallActiveFor, voiceCallState } from '$lib/services/voiceCall';

interface ShellBridge {
	postMessage(message: string): void;
}

function shellBridge(): ShellBridge | null {
	if (typeof window === 'undefined' || !isBundledMobile()) return null;
	const bridge = (window as unknown as { shuffleShell?: Partial<ShellBridge> }).shuffleShell;
	return bridge && typeof bridge.postMessage === 'function' ? (bridge as ShellBridge) : null;
}

function post(message: Record<string, unknown>): boolean {
	const bridge = shellBridge();
	if (!bridge) return false;
	try {
		bridge.postMessage(JSON.stringify(message));
		return true;
	} catch {
		return false;
	}
}

/** Whether the app showing this page takes shell messages. */
export function hasShellBridge(): boolean {
	return shellBridge() !== null;
}

/** Tell the app whether this page names the connected worker itself. */
export function announceWorkerBar(shown: boolean): boolean {
	return post({ type: 'worker-bar', shown });
}

/** Longest wait for a hangup before leaving anyway. */
export const HANGUP_WAIT_MS = 3000;

let leaving = false;

/**
 * Do something that closes this page. A live voice call ends with it, so that
 * is asked first; the hangup reaches the worker before the page goes, but a
 * slow or failing one never blocks the way out. False when the user declined.
 */
export function leaveCall(question: string, go: () => void): boolean {
	// A tap while a hangup is still settling joins that one: the call already
	// reads as ended, so it would otherwise go at once.
	if (leaving) return true;
	const call = get(voiceCallState);
	if (!isCallActiveFor(call.sessionId)) {
		go();
		return true;
	}
	if (!window.confirm(question)) return false;
	const settled = Promise.resolve(hangup('user')).catch(() => undefined);
	const capped = new Promise((resolve) => setTimeout(resolve, HANGUP_WAIT_MS));
	leaving = true;
	void Promise.race([settled, capped]).then(() => {
		leaving = false;
		go();
	});
	return true;
}

/**
 * Open the app's native Workers screen. The app opens it with CLEAR_TOP, which
 * closes the chat screen and with it any voice call. Returns true when handled
 * (opened or declined).
 */
export function openNativeWorkers(): boolean {
	if (!hasShellBridge()) return false;
	leaveCall('Opening Workers ends the current voice call. Continue?', () => post({ type: 'workers' }));
	return true;
}

/** The app opens its own Settings (account, sign out, phone tools) on `{"type":"app-settings"}`. */
export const APP_SETTINGS_CAPABILITY = 'app-settings';

/**
 * Where "App settings" lands in the app showing this page: `settings` when it
 * opens its own Settings screen directly, `workers` on older builds whose
 * Workers screen has a Settings button, or null outside the app. Keep this
 * fallback until a minimum app build supporting app-settings is enforced.
 * Workers uses CLEAR_TOP, so this legacy route cannot preserve chat's Back stack.
 */
export function nativeAppSettingsRoute(): 'settings' | 'workers' | null {
	if (!hasShellBridge()) return null;
	return nativeCapability(APP_SETTINGS_CAPABILITY) ? 'settings' : 'workers';
}

/** Open the app's own Settings screen (account, sign out, phone tools). */
export function openNativeAppSettings(): boolean {
	const route = nativeAppSettingsRoute();
	return route === 'settings' ? post({ type: 'app-settings' }) : route === 'workers' ? openNativeWorkers() : false;
}

// --- The app's own list of workers -----------------------------------------------

/** The app lists its workers, connects by id and opens its pages by section. */
export const WORKER_LIST_CAPABILITY = 'worker-list';

export function hasWorkerList(): boolean {
	return hasShellBridge() && nativeCapability(WORKER_LIST_CAPABILITY);
}

/** One worker this phone knows, as the app tells it. */
export interface NativeWorker {
	id: string;
	name: string;
	/** null: the app has not found out. */
	online: boolean | null;
	current: boolean;
	/** False: the owner has to sign in to it on this phone first. */
	authorized: boolean;
	/** Null for a worker paired directly with the phone. */
	origin: string | null;
}

const MAX_WORKERS = 50;
const MAX_ID = 128;
const MAX_NAME = 80;
const MAX_REASON = 200;

/** One line of plain text, or '' for anything else. */
function line(raw: unknown, max: number): string {
	// eslint-disable-next-line no-control-regex
	return typeof raw === 'string' ? raw.replace(/[\u0000-\u001f\u007f-\u009f\u2028-\u202e\u2066-\u2069]+/g, ' ').trim().slice(0, max) : '';
}

/** The http(s) origin of a URL, or null. */
export function originOf(raw: unknown): string | null {
	if (typeof raw !== 'string') return null;
	try {
		const url = new URL(raw);
		return url.protocol === 'https:' || url.protocol === 'http:' ? url.origin : null;
	} catch {
		return null;
	}
}

/** Of one worker listed twice: the connected entry, then the one that can connect. */
function better(a: NativeWorker, b: NativeWorker): NativeWorker {
	return !a.current && (b.current || (b.authorized && !a.authorized)) ? b : a;
}

/**
 * The workers in a `shuffleworkers` detail, each id and each address once, or
 * null when it is not a list. The id is what a tap connects to, so it decides
 * who an entry is: one that gives an id a second address says nothing sure
 * about either, and that worker is left without one.
 */
export function parseNativeWorkers(detail: unknown): NativeWorker[] | null {
	const raw = (detail as { workers?: unknown } | null | undefined)?.workers;
	if (!Array.isArray(raw)) return null;
	const byId = new Map<string, NativeWorker>();
	const disputed = new Set<string>();
	for (const entry of raw.slice(0, MAX_WORKERS)) {
		if (!entry || typeof entry !== 'object') continue;
		const { id, name, online, current, authorized, origin } = entry as Record<string, unknown>;
		if (typeof id !== 'string' || !id || id.length > MAX_ID) continue;
		const worker: NativeWorker = {
			id,
			name: line(name, MAX_NAME) || 'Worker',
			online: typeof online === 'boolean' ? online : null,
			current: current === true,
			authorized: authorized !== false,
			origin: originOf(origin)
		};
		const twin = byId.get(id);
		if (twin?.origin && worker.origin && twin.origin !== worker.origin) disputed.add(id);
		byId.set(id, twin ? { ...better(twin, worker), origin: twin.origin ?? worker.origin } : worker);
	}
	const out: NativeWorker[] = [];
	for (const [id, worker] of byId) {
		if (disputed.has(id)) worker.origin = null;
		const twin = worker.origin ? out.findIndex((w) => w.origin === worker.origin) : -1;
		if (twin < 0) out.push(worker);
		else out[twin] = better(out[twin], worker);
	}
	const connected = out.find((w) => w.current);
	return out.map((w) => (w.current && w !== connected ? { ...w, current: false } : w));
}

/** Ask the app for its workers and hear every change. Returns the way to stop. */
export function watchNativeWorkers(onList: (workers: NativeWorker[]) => void): () => void {
	if (!hasWorkerList()) return () => {};
	const heard = (event: Event) => {
		const workers = parseNativeWorkers((event as CustomEvent).detail);
		if (workers) onList(workers);
	};
	window.addEventListener('shuffleworkers', heard);
	post({ type: 'worker-list' });
	return () => window.removeEventListener('shuffleworkers', heard);
}

export interface NativeConnect {
	worker: string;
	state: 'connecting' | 'refused';
	message: string;
}

/** Hear how a connection the page asked for goes. */
export function watchNativeConnect(onState: (state: NativeConnect) => void): () => void {
	if (!hasWorkerList()) return () => {};
	const heard = (event: Event) => {
		const detail = (event as CustomEvent).detail as Record<string, unknown> | null | undefined;
		if (!detail || typeof detail.worker !== 'string') return;
		if (detail.state !== 'connecting' && detail.state !== 'refused') return;
		onState({ worker: detail.worker, state: detail.state, message: line(detail.message, MAX_REASON) });
	};
	window.addEventListener('shuffleconnect', heard);
	return () => window.removeEventListener('shuffleconnect', heard);
}

/** Connect the app to one of its workers. The answer comes through `watchNativeConnect`. */
export function connectNativeWorker(id: string): boolean {
	return hasWorkerList() && post({ type: 'connect', worker: id });
}

/** Open the app's page for linking another worker; its Workers screen on older builds. */
export function addNativeWorker(): boolean {
	return hasWorkerList() ? post({ type: 'add-worker' }) : openNativeWorkers();
}

export type PhoneSection = 'account' | 'workers' | 'tools';

/** Open the app's "This phone" page at a section. */
export function openPhoneSection(section: PhoneSection): boolean {
	return hasWorkerList() && post({ type: 'app-settings', section });
}

let readySent = false;

/**
 * Tell the app the first useful screen is on the glass, so it can take its
 * loading surface away. Call it when that screen is in the DOM: it waits for
 * the paint and says so once per page.
 */
export function announceUiReady(): void {
	if (readySent || !hasWorkerList()) return;
	readySent = true;
	const say = () => { if (!post({ type: 'ui-ready' })) readySent = false; };
	// The second frame starts after the first was painted.
	requestAnimationFrame(() => requestAnimationFrame(say));
}
