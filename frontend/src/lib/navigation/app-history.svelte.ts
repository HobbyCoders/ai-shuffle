/**
 * The one writer of the app's own browser history steps (SvelteKit shallow
 * routing), shared by the web UI and the phone app.
 *
 * Chats, Settings, the sidebar drawer and the phone's composer sheets each
 * add history entries. Browser history is asynchronous: `history.back()`
 * lands some time later (SvelteKit applies the entry's `page.state` after the
 * `popstate` event), and SvelteKit's `pushState` resolves its target before it
 * writes. Writers acting on their own interleaved: a push made while a pop was
 * still in flight landed first and the pop then took it away again, which is
 * why callers used to wait on timers.
 *
 * Every step here goes through one queue and starts only once the step before
 * it has landed, so callers ask in the order they mean and never wait. A
 * step's state is built when it runs, from the entry it is applied to.
 *
 * Overlays (the drawer, Settings, the controls sheet) own entries on top of
 * the stack. Each is an `overlayEntry`: opening pushes its marked entry,
 * closing it in the app pops it, and Back off it closes the overlay. A
 * navigation that adds an entry of its own (a chat pick, opening Settings)
 * first leaves the other overlays, so its entry lands where they were opened.
 *
 * Places with an address of their own (`addressRule`) get it on every entry
 * written here, so the address bar always names the entry the app stands on.
 */
import { pushState, replaceState } from '$app/navigation';
import { page } from '$app/state';
import { platform } from '$lib/stores/platform.svelte';

export type HistoryState = Record<string, unknown>;
/** Builds a step's state from the state of the entry it is applied to; null skips the step. */
export type BuildState = (current: HistoryState) => HistoryState | null;

let tail: Promise<unknown> = Promise.resolve();
/** Steps asked for and not yet landed. */
let pending = 0;
/** Bumped by the test reset, so a step from before it never counts after. */
let generation = 0;

function enqueue<T>(step: () => Promise<T>): Promise<T> {
	const idle = pending === 0;
	const mine = generation;
	pending += 1;
	// With nothing in flight the step starts now, in the caller's own turn.
	const started = idle ? step() : tail.then(step);
	const run = started.finally(() => {
		if (mine !== generation) return;
		pending -= 1;
		if (pending === 0) settleAddress();
	});
	tail = run.catch(() => {});
	return run;
}

/** Keys only an overlay's own entries carry; never copied onto another entry. */
const overlayKeys = new Set<string>();

/** Mark state keys as belonging to one overlay's entries only. */
export function registerOverlayKeys(...keys: string[]): void {
	for (const key of keys) overlayKeys.add(key);
}

/** The state of the entry the app stands on, without any overlay's own keys. */
export function baseHistoryState(): HistoryState {
	const base: HistoryState = {};
	for (const [key, value] of Object.entries((page.state ?? {}) as HistoryState)) {
		if (!overlayKeys.has(key)) base[key] = value;
	}
	return base;
}

/** Markers of every overlay entry made; see `withoutClosedMarkers`. */
const overlayMarkers = new Set<string>();

/**
 * `current` without the marker of an overlay that is not open. An entry Back
 * or Forward left behind can carry the marker of an overlay that could not
 * show on it; an entry added over it must not claim that overlay, or the
 * overlay opening later would take the new entry for its own and pop it.
 */
function withoutClosedMarkers(current: HistoryState): HistoryState {
	const open = new Set([...layers].map((layer) => layer.marker));
	for (const marker of overlayMarkers) {
		if (!open.has(marker)) delete current[marker];
	}
	return current;
}

/** Writes an entry's search parameters from its state; null leaves them off. */
export type AddressRule = (state: HistoryState) => Record<string, string> | null;

const addressRules: { params: readonly string[]; rule: AddressRule }[] = [];

/**
 * A place with an address of its own (Settings' `?settings=<page>`): every
 * entry written here gets `params` from `rule`, so the address bar names what
 * the entry shows and a reload or a copied link can open it again.
 */
export function addressRule(params: readonly string[], rule: AddressRule): void {
	addressRules.push({ params, rule });
}

/**
 * Where SvelteKit keeps its own record of a history entry. Its `historyIndex`
 * numbers the entry and, unlike the entry's `page.state`, survives a reload.
 */
const KIT_ENTRY_KEY = 'sveltekit:metadata';

/** The number of the entry the browser stands on; null before the router numbered it. */
export function currentEntryId(): number | null {
	if (typeof history === 'undefined') return null;
	const entry = (history.state as Record<string, unknown> | null)?.[KIT_ENTRY_KEY];
	const id = (entry as { historyIndex?: unknown } | null | undefined)?.historyIndex;
	return typeof id === 'number' ? id : null;
}

/** This tab's record of the entries its app gave an address (`addressedHere`). */
const ADDRESSED_KEY = 'app-history.addressed';
/** Plenty for one tab's Back stack; the oldest go first. */
const ADDRESSED_LIMIT = 100;

function readAddressed(): number[] {
	try {
		const ids: unknown = JSON.parse(sessionStorage.getItem(ADDRESSED_KEY) ?? '[]');
		return Array.isArray(ids) ? ids.filter((id): id is number => typeof id === 'number') : [];
	} catch {
		return [];
	}
}

/** Remember that the current entry got its address from a rule, in this tab. */
function noteAddressed(state: HistoryState): void {
	if (!addressRules.some(({ rule }) => Object.keys(rule(state) ?? {}).length > 0)) return;
	const id = currentEntryId();
	if (id === null) return;
	const ids = readAddressed();
	if (ids.at(-1) === id) return;
	try {
		sessionStorage.setItem(ADDRESSED_KEY, JSON.stringify([...ids.filter((known) => known !== id), id].slice(-ADDRESSED_LIMIT)));
	} catch {
		// Storage blocked: a reload treats the address as a link.
	}
}

/** The document was reloaded or brought back by Back/Forward: the history around it is the app's own. */
export function returnVisit(): boolean {
	const entry = globalThis.performance?.getEntriesByType?.('navigation')?.[0] as PerformanceNavigationTiming | undefined;
	return entry?.type === 'reload' || entry?.type === 'back_forward';
}

/**
 * True when this tab's app wrote the address of the entry the browser stands
 * on. A reload cannot tell otherwise: SvelteKit empties the entry's state, and
 * an address is in the bar just the same when a link put it there and the app
 * never loaded on it (the first load failed and the reader reloaded).
 */
export function addressedHere(): boolean {
	const id = currentEntryId();
	return id !== null && readAddressed().includes(id);
}

/** This tab's record of the entries that belong to a cover (`leaveReloadedCovers`). */
const COVERS_KEY = 'app-history.covers';

function readCovers(): number[] {
	try {
		const ids: unknown = JSON.parse(sessionStorage.getItem(COVERS_KEY) ?? '[]');
		return Array.isArray(ids) ? ids.filter((id): id is number => typeof id === 'number') : [];
	} catch {
		return [];
	}
}

/** Phone: remember whether the entry just added belongs to a cover. Numbers are used again after Back. */
function noteCover(cover: boolean): void {
	const id = currentEntryId();
	if (!platform.isMobile || id === null) return;
	const known = readCovers();
	const ids = known.filter((other) => other !== id);
	if (cover) ids.push(id);
	else if (ids.length === known.length) return;
	try {
		sessionStorage.setItem(COVERS_KEY, JSON.stringify(ids.slice(-ADDRESSED_LIMIT)));
	} catch {
		// Storage blocked: Back after a reload may need a second press.
	}
}

const onCover = () => {
	const id = currentEntryId();
	return id !== null && readCovers().includes(id);
};

/** The phone was loaded again on the entry of a cover, which is not open now. */
export const loadedOnCover = () => platform.isMobile && returnVisit() && onCover();

/**
 * The phone reloaded with a cover open (the drawer, a sheet, a page's detail).
 * The cover is not open on the loaded page, so its entry would be a Back step
 * that changes nothing: step off it, and off the covers under it.
 */
export async function leaveReloadedCovers(): Promise<void> {
	if (!loadedOnCover()) return;
	while (onCover()) {
		if (!(await appHistory.back(1, onCover))) return;
	}
}

/** The address an entry holding `state` gets; '' when it is the current one. */
export function addressFor(state: HistoryState): string {
	if (typeof location === 'undefined' || addressRules.length === 0) return '';
	const url = new URL(location.href);
	for (const { params, rule } of addressRules) {
		for (const param of params) url.searchParams.delete(param);
		for (const [param, value] of Object.entries(rule(state) ?? {})) url.searchParams.set(param, value);
	}
	return url.href === location.href ? '' : `${url.pathname}${url.search}${url.hash}`;
}

/** Give the current entry the address its state calls for. Only the address changes. */
function rewriteAddress(): boolean {
	const state = { ...((page.state ?? {}) as HistoryState) };
	const url = addressFor(state);
	if (!url) return false;
	try {
		// The entry keeps its state, the router's own included, so nothing that
		// follows entries sees a new one.
		history.replaceState(history.state, '', url);
		noteAddressed(state);
		return true;
	} catch {
		return false;
	}
}

/** `readdress` calls made while a step was in flight; answered once none is. */
let addressWaiters: ((rewrote: boolean) => void)[] = [];

function settleAddress(): void {
	if (addressWaiters.length === 0) return;
	const waiters = addressWaiters;
	addressWaiters = [];
	const rewrote = rewriteAddress();
	for (const resolve of waiters) resolve(rewrote);
}

/** Told the number of the entry a write landed on, before any later step runs. */
type OnLanded = (id: number | null) => void;

async function write(kind: 'push' | 'replace', build: BuildState, onLanded?: OnLanded, cover = false): Promise<boolean> {
	const current = { ...((page.state ?? {}) as HistoryState) };
	const next = build(kind === 'push' ? withoutClosedMarkers(current) : current);
	if (!next) return false;
	try {
		await (kind === 'push' ? pushState : replaceState)(addressFor(next), next as App.PageState);
		noteAddressed(next);
		if (kind === 'push') noteCover(cover);
		onLanded?.(currentEntryId());
		return true;
	} catch {
		// Router not ready (early boot, tests): there is no entry, the UI still works.
		return false;
	}
}

/**
 * Only for a traversal the browser never performs (fewer entries behind than
 * asked for): the queue must not stay blocked. Not a coordination delay; a
 * traversal that happens always ends the wait first.
 */
const TRAVERSAL_SAFETY_MS = 3000;

/**
 * Wait until the browser has traversed and SvelteKit has applied the entry it
 * landed on. SvelteKit sets a new `page.state` for every entry it lands on
 * (after `popstate`, once it has resolved the route), and nothing else writes
 * an entry while this step holds the queue. Resolves with the state landed on,
 * or null when the browser did not move.
 */
function traverse(steps: number): Promise<HistoryState | null> {
	if (typeof window === 'undefined' || steps < 1) return Promise.resolve(null);
	return new Promise((resolve) => {
		const before = page.state;
		let finished = false;
		const finish = (landed: HistoryState | null) => {
			if (finished) return;
			finished = true;
			clearTimeout(safety);
			stop();
			resolve(landed);
		};
		const stop = $effect.root(() => {
			$effect(() => {
				// The router's own work for this entry ends with this update.
				const state = page.state;
				if (state !== before) queueMicrotask(() => finish({ ...((state ?? {}) as HistoryState) }));
			});
		});
		const safety = setTimeout(() => finish(null), TRAVERSAL_SAFETY_MS);
		try {
			if (steps === 1) history.back();
			else history.go(-steps);
		} catch {
			finish(null);
		}
	});
}

export const appHistory = {
	/**
	 * Add an entry over the current one. Resolves true once it has landed.
	 * `build` gets the current state without the markers of overlays that are
	 * not open. `onLanded` gets the number of the entry written, read before a
	 * step queued after this one can move the browser on. `cover`: the entry
	 * belongs to something shown over the page, which a reload does not bring back.
	 */
	push(build: BuildState, onLanded?: OnLanded, { cover = false }: { cover?: boolean } = {}): Promise<boolean> {
		return enqueue(() => write('push', build, onLanded, cover));
	},
	/** Rewrite the current entry. Resolves true once it has landed; `onLanded` as for `push`. */
	replace(build: BuildState, onLanded?: OnLanded): Promise<boolean> {
		return enqueue(() => write('replace', build, onLanded));
	},
	/**
	 * Give the current entry the address its state now calls for, when that
	 * changed without a step of its own (a wide Settings page switched, which
	 * adds no Back step). Resolves true when it rewrote the entry.
	 */
	readdress(): Promise<boolean> {
		// Never a step of the queue: it neither delays the steps after it nor
		// keeps `busy` set, which would hide a Back the reader takes meanwhile
		// from the followers. With steps in flight it waits for the entry they
		// land on; several calls then make one rewrite.
		//
		// Asked once the change that called it has finished: the same change
		// can also close an overlay, whose pop is queued only then (the web
		// drawer over a medium-width Settings closes on the page pick). Decided
		// now, the rewrite would name the new page on the drawer's entry, and the
		// pop would then land on the entry under it, still naming the old page,
		// until a second rewrite. Decided after, it waits for the pop and names
		// the entry the pop lands on, once.
		return new Promise((resolve) =>
			queueMicrotask(() => {
				if (pending === 0) resolve(rewriteAddress());
				else addressWaiters.push(resolve);
			})
		);
	},
	/**
	 * Step back `steps` entries when `still` agrees. Both are asked when the step
	 * runs, with the state it would leave. Resolves once the step has landed,
	 * with the state landed on; null when no step was taken. Followers skip the
	 * app's own steps, so a caller that needs the place it lands on applied
	 * applies it.
	 */
	back(
		steps: number | ((current: HistoryState) => number) = 1,
		still?: (current: HistoryState) => boolean
	): Promise<HistoryState | null> {
		return enqueue(async () => {
			const current = { ...((page.state ?? {}) as HistoryState) };
			if (still && !still(current)) return null;
			return traverse(typeof steps === 'function' ? steps(current) : steps);
		});
	},
	/**
	 * True while a step asked for here has not landed. A `page.state` change
	 * then comes from the app's own step, not from the reader's Back or Forward.
	 */
	get busy(): boolean {
		return pending > 0;
	},
	/**
	 * True while the app shows what Back or Forward landed on (`asFollower`): the
	 * change on screen already has its entry, so nobody adds one for it.
	 */
	get following(): boolean {
		return following;
	},
	/** Resolves once every step asked for so far has landed. */
	settled(): Promise<void> {
		return enqueue(async () => {});
	}
};

let following = false;

/** Make the app show the entry Back or Forward landed on; see `appHistory.following`. */
export function asFollower(show: () => void): void {
	const outer = following;
	following = true;
	try {
		show();
	} finally {
		following = outer;
	}
}

/** Overlays whose entry is in history (or on its way), in the order they opened. */
const layers = new Set<OverlayEntry>();

/**
 * A navigation adds an entry of its own: every open overlay but `except`
 * leaves first, the one opened last (whose entry is on top) first.
 */
export function leaveOverlays(except?: OverlayEntry): void {
	for (const layer of [...layers].reverse()) {
		if (layer === except) continue;
		layers.delete(layer);
		layer.dismissed();
	}
}

/**
 * An entry its owner pushes and follows itself (a phone feature page's open
 * detail), which a navigation still has to remove before adding its own:
 * `leave` pops it. Returns the release to call once the entry is gone.
 */
export function holdEntry(leave: () => void): () => void {
	const layer: OverlayEntry = { opened() {}, adopt() {}, dismissed: leave, covered() {}, follow() {}, reopen: () => false, release() {}, live: true };
	layers.add(layer);
	return () => {
		layers.delete(layer);
	};
}

/** Overlays that can show again on their own entry, in the order they were made. */
const reopeners: OverlayEntry[] = [];

/** A navigation overlay's claim on the entry under it, by marker (`claimOverlayEntry`). */
const claims = new Map<string, () => void>();

/**
 * A reload onto an overlay's entry. SvelteKit empties a reloaded entry's
 * state, so the overlay shown on the loaded page cannot tell the entry is its
 * own until its owner writes it back (Settings, proved by the entry's number).
 * Then the overlay owns it again, as before the reload: closing the overlay in
 * the app pops its entries, so the next visit does not start on top of them.
 * Only an owner whose entries say the overlay pushed the first of them claims
 * it (its `carries`): an overlay shown on the page as loaded never pushed the
 * entry under its pages, and popping them would leave the app.
 */
export function claimOverlayEntry(marker: string): void {
	claims.get(marker)?.();
}

/**
 * `page.state` changed. Back or Forward left an overlay's entry: that overlay
 * closes. Forward onto the entry of an overlay that is closed shows it again,
 * so the entry is never a stop where Back and Forward change nothing. A change
 * the app's own queued step made says nothing about overlays.
 */
export function followOverlays(state: HistoryState | null | undefined): void {
	if (appHistory.busy) return;
	asFollower(() => showOverlays(state));
}

function showOverlays(state: HistoryState | null | undefined): void {
	for (const layer of [...layers].reverse()) layer.follow(state);
	if (!state) return;
	const shown = new Set([...layers].map((layer) => layer.marker));
	// Navigations first (Settings under a drawer opened over it), then covers,
	// the one made last first: a shell's own drawer outranks the web layout's.
	const order = [...reopeners.filter((entry) => entry.navigation), ...reopeners.filter((entry) => !entry.navigation).reverse()];
	for (const entry of order) {
		if (!entry.marker || shown.has(entry.marker) || !state[entry.marker]) continue;
		if (entry.reopen()) shown.add(entry.marker);
	}
}

export interface OverlayEntry {
	/** The overlay opened in the app: push its entry. */
	opened(): void;
	/**
	 * The page loaded with the overlay already showing, on what was its entry
	 * (a reload): that entry is its own again, marked, and nothing is pushed.
	 */
	adopt(): void;
	/** The overlay closed in the app: pop its entries. */
	dismissed(): void;
	/**
	 * Another place opened over it and its entries stay under that place's: it no
	 * longer owns them, and Back onto them shows it again (`reopen`).
	 */
	covered(): void;
	/** `page.state` changed by Back or Forward: close the overlay when its entry is gone. */
	follow(state: HistoryState | null | undefined): void;
	/** Back or Forward landed on its entry while it was closed: show it, adding no entry. */
	reopen(): boolean;
	/** Its owner went away: forget it. */
	release(): void;
	/** Its entry was asked for and not popped since. */
	readonly live: boolean;
	readonly marker?: string;
	readonly navigation?: boolean;
}

/**
 * The history entry of one overlay, marked with `marker`. `close` closes the
 * overlay without touching history (Back already left its entry). `depth`
 * counts entries the overlay pushed above its own (Settings' phone pages),
 * read from the entry it leaves when the pop runs, since the overlay's own
 * count can change without history changing (a phone-width Settings widened).
 * `navigation`: opening it leaves what was on screen (Settings), so other
 * overlays leave first and its entry starts empty. Otherwise it covers the
 * page (the drawer, a sheet) and its entry keeps the page's state. `reopen`
 * shows the overlay again without touching history and says whether it could;
 * a cover that could not, and opens later on that same entry, adopts it.
 * `carries`: more state the entry it pushes holds besides its marker.
 */
export function overlayEntry(
	marker: string,
	close: () => void,
	{
		depth = () => 0,
		navigation = false,
		reopen,
		carries = {}
	}: { depth?: (current: HistoryState) => number; navigation?: boolean; reopen?: () => boolean; carries?: HistoryState } = {}
): OverlayEntry {
	registerOverlayKeys(marker);
	overlayMarkers.add(marker);
	let live = false;
	let landed = false;
	const self: OverlayEntry = {
		marker,
		navigation,
		opened() {
			if (live) return;
			if (navigation) leaveOverlays(self);
			live = true;
			landed = false;
			layers.add(self);
			// A navigation's entry is its own page: it carries nothing of the chat under it.
			const below = (current: HistoryState) => (navigation ? {} : current);
			// A cover opening on an entry that already carries its marker (Forward
			// landed there while it could not show) takes that entry over: a second
			// one would leave the first as a stop where Back keeps it open.
			let adopted = false;
			const build = (current: HistoryState) => {
				adopted = !navigation && !!current[marker];
				return adopted ? null : { ...below(current), ...carries, [marker]: true };
			};
			void appHistory.push(build, undefined, { cover: !navigation }).then((ok) => {
				if (!live) return;
				if (ok || adopted) landed = true;
				else {
					live = false;
					layers.delete(self);
				}
			});
		},
		adopt() {
			if (live) return;
			live = true;
			landed = false;
			layers.add(self);
			void appHistory.replace((current) => ({ ...current, [marker]: true })).then((ok) => {
				if (!live) return;
				if (ok) landed = true;
				else {
					live = false;
					layers.delete(self);
				}
			});
		},
		dismissed() {
			// Layers opened above this one sit above its entry; they leave first,
			// even when the change closing them comes a moment later (a feature
			// page opened from the drawer over Settings).
			const open = [...layers];
			const at = open.indexOf(self);
			if (at >= 0) {
				for (const layer of open.slice(at + 1).reverse()) {
					layers.delete(layer);
					layer.dismissed();
				}
			}
			layers.delete(self);
			if (!live) return;
			live = false;
			landed = false;
			void appHistory.back((current) => 1 + depth(current), (current) => !!current[marker]);
		},
		covered() {
			live = false;
			landed = false;
			layers.delete(self);
		},
		follow(state) {
			if (!live || !landed || state?.[marker]) return;
			live = false;
			landed = false;
			layers.delete(self);
			close();
		},
		reopen() {
			if (live || !reopen) return false;
			// Live before it shows, so the open it causes adds no entry.
			live = true;
			landed = true;
			layers.add(self);
			if (reopen()) return true;
			live = false;
			landed = false;
			layers.delete(self);
			return false;
		},
		release() {
			layers.delete(self);
			const at = reopeners.indexOf(self);
			if (at >= 0) reopeners.splice(at, 1);
			if (claims.get(marker) === claim) claims.delete(marker);
		},
		get live() {
			return live;
		}
	};
	// Its own entry, already in history: owned without adding one.
	const claim = () => {
		if (live) return;
		live = true;
		landed = true;
		layers.add(self);
	};
	if (reopen) reopeners.push(self);
	// Only a navigation's entry is its own page; two drawers share one cover marker.
	if (navigation) claims.set(marker, claim);
	return self;
}

/** Test hook: forget queued steps and open overlays. */
export function resetAppHistoryForTests(): void {
	generation += 1;
	tail = Promise.resolve();
	pending = 0;
	addressWaiters = [];
	layers.clear();
	try {
		sessionStorage.removeItem(ADDRESSED_KEY);
		sessionStorage.removeItem(COVERS_KEY);
	} catch {
		// No storage in this environment.
	}
}
