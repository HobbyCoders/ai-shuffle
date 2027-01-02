/**
 * Settings navigation state: current category, the selected item per
 * collection, the tab per item, the phone-stack step, and one-shot targets
 * (an anchor to reveal, a row to expand).
 *
 * External callers use `openSettings(target)`. Inside Settings, components
 * call `settingsNav.go(target)` (links between categories, search results),
 * `selectCategory`, `selectItem` and `setTab`.
 *
 * Opening Settings is one history entry of its own (navigation/overlay-history),
 * so Back from it returns to the chat it was opened over. Stacked (phone) mode:
 * each step deeper pushes another entry through the shared history queue, so
 * Android Back pops one level. SettingsShell feeds `page.state` back in
 * through `followHistory`. Every Settings entry carries `settingsOpen`.
 */
import { get } from 'svelte/store';
import {
	addressedHere,
	addressRule,
	appHistory,
	claimOverlayEntry,
	currentEntryId,
	registerOverlayKeys,
	returnVisit,
	type HistoryState
} from '$lib/navigation/app-history.svelte';
import { activeView, layout } from '$lib/stores/layout.svelte';
import { panesStack } from '$lib/stores/view-panel.svelte';
import { isCategoryId, PAGE_TYPES, type CategoryId, type SettingsTarget, type SettingsView } from './types';

/** What a Settings history entry carries in `page.state`. */
export interface SettingsHistoryState {
	settingsView?: SettingsView;
	settingsDepth?: number;
	settingsCategory?: CategoryId;
	settingsItem?: string;
	/** Entries below this depth belong to an earlier stack (see `staleBelow`). */
	settingsStaleBelow?: number;
	/** The stack stands on the entry Settings' overlay pushed (`SETTINGS_OWNED`). */
	settingsOwned?: boolean;
	/** A detail opened from its own list, which is the entry just below it. */
	settingsOverList?: boolean;
}

// A Settings position belongs to Settings' entries only: a chat entry never copies one.
registerOverlayKeys(
	'settingsOpen', 'settingsView', 'settingsDepth', 'settingsCategory', 'settingsItem', 'settingsStaleBelow', 'settingsOwned',
	'settingsOverList'
);

/** Old `openSettingsTab(tab)` names and where they live now. */
export const LEGACY_TAB_MAP: Readonly<Record<string, SettingsTarget>> = {
	account: { category: 'general' },
	chat: { category: 'general' },
	voice: { category: 'voice' },
	providers: { category: 'providers' },
	license: { category: 'cloud' },
	cloud: { category: 'cloud' },
	api: { category: 'integrations' },
	plugins: { category: 'plugins' },
	system: { category: 'security' },
	logs: { category: 'logs' }
};

/**
 * Rows that moved to another category. Old deep links (encoded targets in a
 * saved layout, links in docs or notifications) still land on the new row.
 */
export const MOVED_ANCHORS: Readonly<Record<string, SettingsTarget>> = {
	'system.license': { category: 'cloud', anchor: 'cloud.account' },
	'system.seats': { category: 'cloud', anchor: 'cloud.remoteWorkers' },
	// No license key any more: the plan follows the signed-in account.
	'system.licenseKey': { category: 'cloud', anchor: 'cloud.account' },
	'system.deactivate': { category: 'cloud', anchor: 'cloud.account' },
	'cloud.key': { category: 'cloud', anchor: 'cloud.account' },
	'cloud.deactivate': { category: 'cloud', anchor: 'cloud.account' },
	'cloud.plan': { category: 'cloud', anchor: 'cloud.account' },
	// Chat instructions left Security for Agent instructions, and Memory
	// health left System for Memory, in the Settings reorganization.
	'security.secInstr': { category: 'agents', anchor: 'agents.instructions' },
	'system.memoryHealth': { category: 'memory', item: 'health', anchor: 'memory.health' },
	// Learned behaviour was a page of its own until it joined Memory.
	'learning.list': { category: 'memory', anchor: 'memory.list' },
	'learning.enabled': { category: 'memory', item: 'learning', anchor: 'memory.learning' },
	'learning.dailyCalls': { category: 'memory', item: 'learning', anchor: 'memory.learningCalls' },
	// Default models media options became remembered generation choices (#379).
	'models.imageAspect': { category: 'models', item: 'gen-image' },
	'models.imageResolution': { category: 'models', item: 'gen-image' },
	'models.videoAspect': { category: 'models', item: 'gen-video' },
	'models.videoDuration': { category: 'models', item: 'gen-video' },
	'models.videoResolution': { category: 'models', item: 'gen-video' }
};

/**
 * Default models items that were removed (#379): the four generation tools
 * became remembered choices; transform tools are pinned from the catalog.
 */
export const MOVED_MODEL_ITEMS: Readonly<Record<string, string>> = {
	t2i: 'gen-image',
	t2v: 'gen-video',
	t23d: 'gen-3d',
	t2a: 'gen-audio',
	edit: 'catalog',
	i2v: 'catalog',
	i23d: 'catalog',
	a2a: 'catalog',
	stt: 'catalog'
};

/** Pages that joined another one. Their items' ids still open there. */
const MERGED_PAGES: Readonly<Record<string, CategoryId>> = { learning: 'memory' };

/** Fixed items of the former Learned behaviour page, on Memory now. */
const MOVED_MEMORY_ITEMS: Readonly<Record<string, string>> = { setup: 'learning', activity: 'learning', 'new-rule': 'new-memory' };

/** A page id, old or new, as the page it is now; null when there is none. */
function pageNow(id: unknown): CategoryId | null {
	return isCategoryId(id) ? id : typeof id === 'string' && Object.hasOwn(MERGED_PAGES, id) ? MERGED_PAGES[id] : null;
}

/** A target whose anchor moved, rewritten to where that row lives now. */
export function redirectTarget(target: SettingsTarget): SettingsTarget {
	const item = target.category === 'models' && target.item ? MOVED_MODEL_ITEMS[target.item] : undefined;
	// Transform tools are pinned from the catalog's fal.ai tab.
	if (item) return { category: 'models', item, ...(item === 'catalog' ? { tab: 'fal' } : {}) };
	const moved = target.anchor ? MOVED_ANCHORS[target.anchor] : undefined;
	const memory = target.category === 'memory' && target.item ? MOVED_MEMORY_ITEMS[target.item] : undefined;
	if (!moved) return memory ? { ...target, item: memory } : target;
	const open = target.open && MOVED_ANCHORS[target.open]?.anchor;
	return { ...moved, ...(open ? { open } : {}) };
}

const TARGET_KEYS = ['category', 'item', 'tab', 'anchor', 'open'] as const;

/** Serialize a target into the layout store's `itemId` (a query string). */
export function encodeTarget(target: SettingsTarget): string {
	const params = new URLSearchParams();
	for (const key of TARGET_KEYS) {
		const value = target[key];
		if (value) params.set(key, value);
	}
	return params.toString();
}

/** Parse an `itemId`. Accepts encoded targets, bare category ids and legacy tab names. */
export function decodeTarget(raw: string | null | undefined): SettingsTarget | null {
	if (!raw) return null;
	const text = raw.trim();
	if (!text.includes('=')) {
		const page = pageNow(text);
		if (page) return { category: page };
		const legacy = LEGACY_TAB_MAP[text];
		return legacy ? { ...legacy } : null;
	}
	const params = new URLSearchParams(text);
	const category = pageNow(params.get('category'));
	if (!category) return null;
	const target: SettingsTarget = { category };
	for (const key of ['item', 'tab', 'anchor', 'open'] as const) {
		const value = params.get(key);
		if (value) target[key] = value;
	}
	return redirectTarget(target);
}

/** The search parameters of a Settings address: `?settings=<page>[&item=<id>]`. */
export const SETTINGS_PARAM = 'settings';
export const SETTINGS_ITEM_PARAM = 'item';

/**
 * The Settings page an address names: a target, `index` for an address with
 * no page it knows (Settings opens where it would anyway), or null when the
 * address names no Settings page. Legacy tab names are accepted as pages.
 */
export function settingsAddressTarget(search: string): SettingsTarget | 'index' | null {
	const params = new URLSearchParams(search);
	if (!params.has(SETTINGS_PARAM)) return null;
	const page = params.get(SETTINGS_PARAM)?.trim() ?? '';
	const target = page && !page.includes('=') ? decodeTarget(page) : null;
	if (!target) return 'index';
	const item = params.get(SETTINGS_ITEM_PARAM);
	return item && !target.item ? redirectTarget({ ...target, item }) : target;
}

const STORAGE_KEY = 'settings.nav';

interface Persisted {
	category?: string;
	selected?: Record<string, string>;
	tabs?: Record<string, string>;
	view?: SettingsView;
	/** The history entries Settings stood on, by number, and what each held. */
	entries?: OwnEntry[];
}

/** Plenty for one tab's Back stack of Settings pages; the oldest go first. */
const OWN_ENTRY_LIMIT = 50;

interface OwnEntry {
	id: number;
	state: SettingsHistoryState;
}

/**
 * The Settings position an entry holds, or null. Other features spread
 * `page.state` into their own entries, so the markers alone prove nothing. The
 * phone drawer's copy really is this position, but an entry naming a chat
 * belongs to chat history: landing on it opens that chat.
 */
function settingsPosition(state: SettingsHistoryState | null | undefined): SettingsHistoryState | null {
	return state?.settingsView && !isChatEntry(state) ? state : null;
}

/**
 * The entry Settings writes over or above `current`: `state`, in the stack
 * `current` belongs to. Each entry of a stack says whether Settings' overlay
 * pushed its first one (`settingsOwned`), so a reload knows whether closing
 * Settings may pop them. Set on `state` too, which `noteEntry` remembers.
 */
function inStack(state: SettingsHistoryState, current: HistoryState): HistoryState {
	if (current.settingsOwned === true) state.settingsOwned = true;
	else delete state.settingsOwned;
	return { ...state, settingsOpen: true };
}

/**
 * Write a Settings entry through the queue, as `noteEntry` expects it:
 * resolves with the number of the entry the write landed on, null when none
 * was written. The number is taken when the write lands, not when this
 * settles: a step queued behind it (a page then its detail) has moved the
 * browser on by then.
 */
function writeEntry(kind: 'push' | 'replace', build: (current: HistoryState) => HistoryState): Promise<number | null> {
	let landedOn: number | null = null;
	return appHistory[kind](build, (id) => {
		landedOn = id;
	}).then((ok) => (ok ? landedOn : null));
}

function isChatEntry(state: unknown): boolean {
	return !!(state as { chatSession?: string } | null | undefined)?.chatSession;
}

/** How deep a leftover Settings history entry sits; 0 for any other entry. */
function retainedDepth(state: SettingsHistoryState | null | undefined): number {
	const position = settingsPosition(state);
	return position && position.settingsView !== 'index' ? position.settingsDepth ?? 0 : 0;
}

function tabKey(category: CategoryId, item: string): string {
	return `${category}:${item}`;
}

export class SettingsNavigation {
	category = $state<CategoryId>('general');
	selected = $state<Partial<Record<CategoryId, string>>>({});
	tabs = $state<Record<string, string>>({});
	/** Phone-stack step. Only meaningful while `stacked`. */
	view = $state<SettingsView>('page');
	/** True when the shell shows one pane at a time (phone app or ≤600px wide). */
	stacked = $state(false);
	/**
	 * Collections whose open item replaces the list outside stacked mode
	 * (`replaceOnSelect`, or a page too narrow for both). CollectionPage keeps
	 * it current while mounted; `showList` reads it.
	 */
	onePane = $state<Partial<Record<CategoryId, boolean>>>({});
	/** Setting id to scroll to and flash once its row renders. */
	pendingAnchor = $state<string | null>(null);
	/** List item to scroll to and flash (search hit on an item with no anchor). */
	pendingItem = $state<string | null>(null);
	/** Row id whose ExpandToggle should open once rendered. */
	pendingOpen = $state<string | null>(null);
	/** Heading that should take focus after a navigation. */
	focusRequest = $state<{ pane: 'page' | 'detail'; n: number } | null>(null);
	/** Bumps when the search box should take focus. */
	searchFocusRequest = $state(0);
	/** Settings history entries from the first one to this one (stacked mode only). */
	depth = 0;
	/**
	 * Entries below this depth were left by an earlier stack, so the pages they
	 * name are not what the reader is on now. Back skips them to the index.
	 */
	private staleBelow = 0;
	/** The detail on screen was opened from its list, the entry below it (stacked mode only). */
	private overList = false;
	/** The reader chose a page here: a reload or a shrink to one pane keeps it (#1043). */
	private hasPlace = false;
	/** The entries Settings stood on in this tab (`noteEntry`), oldest first. */
	private ownEntries: OwnEntry[] = [];
	/** Mounted SettingsShell count; `openSettings` updates in place when > 0. */
	mounted = 0;
	/** On-screen SettingsShell count: while > 0, Ctrl+K focuses Settings search. */
	private searchClaims = 0;

	/** True while a Settings page on screen owns Ctrl+K (services/search-shortcut.ts). */
	get searchClaimed(): boolean {
		return this.searchClaims > 0;
	}

	/** A SettingsShell came on screen; call the returned function when it leaves. */
	claimSearchShortcut(): () => void {
		this.searchClaims += 1;
		let released = false;
		return () => {
			if (released) return;
			released = true;
			this.searchClaims -= 1;
		};
	}

	constructor(restore = true) {
		if (restore) this.restore();
	}

	/** Item selected in a collection, if any. */
	selectedItem(category: CategoryId = this.category): string | null {
		return this.selected[category] ?? null;
	}

	/**
	 * The address of the page a Settings entry shows. A phone page's entry names
	 * its own page, and the entry Settings opened on names the index. Side by
	 * side, every entry names the page on screen and its open item, whatever a
	 * phone left on the entry: switching pages there adds no entry, and the
	 * open item stays beside its list until it is closed.
	 */
	address(state: SettingsHistoryState): Record<string, string> {
		// Settings loads after the app does, so a reload writes this entry's
		// address before the shell has measured; the shell's own rule says how
		// it will lay out at this width.
		const stacked = this.stacked || panesStack();
		if (!stacked) {
			const item = PAGE_TYPES[this.category] === 'collection' ? this.selected[this.category] : undefined;
			return item ? { [SETTINGS_PARAM]: this.category, [SETTINGS_ITEM_PARAM]: item } : { [SETTINGS_PARAM]: this.category };
		}
		// A reload empties the entry before one pane writes its page back onto
		// it (`startStack`): it names that page at once, not the index for a frame.
		const own = settingsPosition(state) ?? this.positionLostToReload(state);
		if (!own && this.opening) {
			const { category: page, item } = this.opening;
			return item && PAGE_TYPES[page] === 'collection' ? { [SETTINGS_PARAM]: page, [SETTINGS_ITEM_PARAM]: item } : { [SETTINGS_PARAM]: page };
		}
		const category = own?.settingsCategory;
		if (!own || own.settingsView === 'index' || !category || !isCategoryId(category)) return { [SETTINGS_PARAM]: '' };
		return own.settingsView === 'detail' && own.settingsItem
			? { [SETTINGS_PARAM]: category, [SETTINGS_ITEM_PARAM]: own.settingsItem }
			: { [SETTINGS_PARAM]: category };
	}

	/** Current tab of an item: the stored one when still offered, else the first. */
	tabOf(category: CategoryId, item: string | null | undefined, tabs: readonly string[]): string | null {
		if (!tabs.length) return null;
		const stored = item ? this.tabs[tabKey(category, item)] : undefined;
		return stored && tabs.includes(stored) ? stored : tabs[0];
	}

	setTab(category: CategoryId, item: string, tab: string): void {
		this.tabs[tabKey(category, item)] = tab;
		this.persist();
	}

	/** Index click: show a category. */
	selectCategory(category: CategoryId): void {
		this.category = category;
		this.hasPlace = true;
		this.pendingAnchor = null;
		this.pendingItem = null;
		this.pendingOpen = null;
		this.moveTo('page');
		this.requestFocus('page');
		this.persist();
	}

	/** List click: select an item in the current (or given) collection. */
	selectItem(item: string, category: CategoryId = this.category): void {
		const from = this.category;
		this.category = category;
		this.hasPlace = true;
		this.selected[category] = item;
		this.moveTo('detail', from);
		if (this.stacked) this.requestFocus('detail');
		this.persist();
	}

	/**
	 * The open item now goes by another id (a draft was saved): show it in the
	 * same step. A phone gets no new Back step, so Back returns to the list
	 * and not to the draft that no longer exists.
	 */
	replaceItem(item: string, category: CategoryId = this.category): void {
		if (!this.stacked || this.view !== 'detail' || category !== this.category || this.depth === 0) {
			this.selectItem(item, category);
			return;
		}
		this.selected[category] = item;
		const state: SettingsHistoryState = {
			settingsView: 'detail',
			settingsDepth: this.depth,
			settingsCategory: category,
			settingsItem: item,
			...(this.staleBelow ? { settingsStaleBelow: this.staleBelow } : {}),
			...(this.overList ? { settingsOverList: true } : {})
		};
		// Settings' own entry, the one it is standing on.
		this.noteEntry(state, writeEntry('replace', (current) => inStack(state, current)));
		this.requestFocus('detail');
		this.persist();
	}

	/**
	 * Clear a collection's selection (e.g. after deleting the selected item). On
	 * a phone the open detail closes onto its list, and history says so: the
	 * detail's entry becomes the list, so no address names an item that is gone,
	 * and Back then returns to the list's own entry when the detail was opened
	 * from it.
	 */
	clearSelection(category: CategoryId = this.category): void {
		delete this.selected[category];
		if (this.stacked && this.view === 'detail' && category === this.category) this.closeDetail(category);
		this.persist();
	}

	private closeDetail(category: CategoryId): void {
		this.view = 'page';
		// No entry of its own (router not ready): only the view changes.
		if (this.depth === 0) return;
		const state: SettingsHistoryState = {
			settingsView: 'page',
			settingsDepth: this.depth,
			settingsCategory: category,
			...(this.staleBelow ? { settingsStaleBelow: this.staleBelow } : {})
		};
		// The item is gone, so its entry becomes the list: neither Back nor
		// Forward can reopen it.
		const listed = writeEntry('replace', (current) => inStack(state, current));
		if (this.overList) {
			// Opened from the list: Back returns to the list's own entry, so the
			// list is not there twice behind the reader.
			this.stepBack(1);
			return;
		}
		this.noteEntry(state, listed);
	}

	/**
	 * Settings is about to open at `requested`: take its page and item now, with
	 * no history step and no focus. The entry Settings opens with gets its
	 * address from this state when it is written, which is before the shell has
	 * loaded and applied the target (`go`); without this the address named the
	 * page Settings was last on until then.
	 *
	 * `link`: the target is an address (a link, bookmark or reload). It names
	 * exactly what shows, so a page without an item opens on its list, not on
	 * the item last open there, which some pages show in place of the list.
	 */
	preset(requested: SettingsTarget, { link = false }: { link?: boolean } = {}): void {
		const target = redirectTarget(requested);
		this.opening = target;
		this.category = target.category;
		this.hasPlace = true;
		if (target.item) {
			this.selected[target.category] = target.item;
			if (target.tab) this.tabs[tabKey(target.category, target.item)] = target.tab;
		} else if (link && PAGE_TYPES[target.category] === 'collection') {
			delete this.selected[target.category];
			this.persist();
		}
	}

	/**
	 * The target Settings is opening at (`preset`) until the shell applies it
	 * (`go`). Stacked, the entry Settings opens on is the index, but the shell
	 * that builds the Back steps above it loads later: until then that entry
	 * names this target, so no frame shows the index's address.
	 */
	private opening: SettingsTarget | null = null;

	/** Jump to a target: deep links, search results, cross-category links. */
	go(requested: SettingsTarget): void {
		const target = redirectTarget(requested);
		const { category } = target;
		if (this.opening) {
			this.opening = null;
			// The entry Settings opened on gets the index's address back in the
			// same task as the steps above it are pushed, so it is never painted.
			if (this.stacked && this.view === 'index') void appHistory.replace((current) => (settingsPosition(current) ? null : current));
		}
		let from = this.category;
		this.category = category;
		this.hasPlace = true;
		if (target.item) {
			this.selected[category] = target.item;
			if (target.tab) this.tabs[tabKey(category, target.item)] = target.tab;
		}
		this.pendingAnchor = target.anchor ?? null;
		this.pendingItem = !target.anchor && target.item ? target.item : null;
		this.pendingOpen = target.open ?? null;
		const view: SettingsView = PAGE_TYPES[category] === 'collection' && target.item ? 'detail' : 'page';
		if (this.stacked && this.view === 'index' && view === 'detail') {
			this.moveTo('page');
			from = category;
		}
		this.moveTo(view, from);
		if (!target.anchor) this.requestFocus(view === 'detail' ? 'detail' : 'page');
		this.persist();
	}

	/** In-UI back button (stacked mode). Pops the history entry it pushed. */
	back(): void {
		if (this.stacked && this.depth > 0) {
			this.stepBack(1);
			return;
		}
		this.view = this.view === 'detail' ? 'page' : 'index';
		this.notePlace();
	}

	/**
	 * Show a collection's list after its open item changed what the list
	 * holds (Logs "Same logger"). Stacked, that is the Back step. Where the
	 * open item replaces the list (`onePane`), the item closes so the list
	 * shows; beside the list it stays open.
	 */
	showList(category: CategoryId = this.category): void {
		if (!this.stacked && this.onePane[category]) this.clearSelection(category);
		this.back();
	}

	/** Return to the index (stacked mode), e.g. before focusing search. */
	showIndex(): void {
		if (!this.stacked || this.view === 'index') return;
		if (this.depth > 0) {
			this.stepBack(this.depth);
			return;
		}
		this.view = 'index';
		this.notePlace();
	}

	/**
	 * Called by SettingsShell whenever `page.state` changes (Back/Forward).
	 * `onScreen` is false while Settings is kept mounted behind another view: a
	 * chat opened there says nothing about this stack, so the page stays open.
	 */
	followHistory(state: SettingsHistoryState | null | undefined, onScreen = true): void {
		if (!this.stacked) return;
		if (!onScreen && isChatEntry(state)) {
			this.depth = 0;
			this.staleBelow = 0;
			this.overList = false;
			this.noteEntry(null);
			return;
		}
		const position = settingsPosition(state);
		this.noteEntry(position);
		const view = position?.settingsView ?? 'index';
		this.depth = position?.settingsDepth ?? 0;
		this.overList = position?.settingsOverList === true;
		if (this.depth === 0) this.staleBelow = 0;
		if (this.depth > 0 && this.depth < this.staleBelow) {
			this.view = 'index';
			this.notePlace();
			this.stepBack(this.depth, onScreen);
			return;
		}
		if (position?.settingsCategory && isCategoryId(position.settingsCategory)) {
			this.category = position.settingsCategory;
			if (position.settingsItem) this.selected[position.settingsCategory] = position.settingsItem;
		}
		this.view = view;
		this.notePlace();
	}

	/**
	 * Step back through Settings' own entries. The shell does not follow the
	 * app's own steps (another overlay's pop must not move Settings), so the
	 * place this one lands on is applied here.
	 */
	private stepBack(steps: number, onScreen = true): void {
		void appHistory.back(steps).then((landed) => {
			if (landed) this.followHistory(landed as SettingsHistoryState, onScreen);
		});
	}

	/**
	 * Put the stack at its start. `state` is the history entry the shell is
	 * sitting on: when it is left over from an earlier stack, new steps continue
	 * above it and Back skips it.
	 */
	resetStack(view: SettingsView = 'index', state?: SettingsHistoryState | null): void {
		this.view = view;
		this.depth = retainedDepth(state);
		this.staleBelow = this.depth ? this.depth + 1 : 0;
		this.overList = false;
	}

	/**
	 * The shell just became one pane; every narrowing comes through here. Open
	 * the page the reader is on, else the index. `state` is the entry the shell is
	 * sitting on. If it shows this very page (a reload, a resize that changed
	 * nothing) its Back steps are kept. Otherwise it is history, and history is
	 * only ever added to: the stack continues above it and Back skips the leftovers.
	 */
	startStack(state?: SettingsHistoryState | null): void {
		const place: SettingsView = this.hasPlace && this.view !== 'index' ? this.view : 'index';
		const written = settingsPosition(state);
		const position = written ?? this.positionLostToReload(state);
		// The one rewrite Settings makes: its own entry, proved by number, so
		// Back and Forward can land on it again.
		if (position && !written) this.restoreEntry(position);
		if (place !== 'index' && this.entryShows(position, place)) {
			this.staleBelow = position?.settingsStaleBelow ?? 0;
			this.followHistory(position);
			return;
		}
		this.resetStack('index', position);
		if (place === 'index') return;
		this.moveTo('page');
		if (place === 'detail' && this.selected[this.category]) this.moveTo('detail', this.category);
	}

	/**
	 * SvelteKit empties the current entry's state when a document loads (a
	 * reload, or Back/Forward onto an entry of an earlier document), so the entry
	 * cannot say what it was. Its number can: only entries Settings itself pushed
	 * or stood on are remembered here, which is why a chat entry carrying copied
	 * markers can never be mistaken for one. A number is used again once the
	 * entries above it are replaced, so the entry's address must name the same
	 * page too. The entry may already carry Settings' marker: a reload onto
	 * Settings takes its entry back (`openSettingsAddress`), and that can come first.
	 */
	private positionLostToReload(state: SettingsHistoryState | null | undefined): SettingsHistoryState | null {
		if (state && Object.keys(state).some((key) => key !== 'settingsOpen')) return null;
		const id = currentEntryId();
		const own = id === null ? undefined : this.ownEntries.find((entry) => entry.id === id);
		return own && namesSamePage(own.state, settingsAddressTarget(location.search)) ? own.state : null;
	}

	private restoreEntry(position: SettingsHistoryState): void {
		// Written back, the entry is the overlay's again when its stack was (it
		// says so), so closing Settings in the app pops it and the pages under it.
		// Router not ready: this entry stays empty until the next visit.
		void appHistory.replace(() => ({ ...position, settingsOpen: true })).then((ok) => {
			if (ok && position.settingsOwned === true && get(activeView)?.type === 'settings') claimOverlayEntry('settingsOpen');
		});
	}

	/**
	 * Remember the entry Settings stands on: the current one, or the one a
	 * write lands on (`writeEntry`). Every write is remembered, each by its own
	 * number: a page and its detail pushed together are both entries Back and
	 * Forward can bring a new document onto.
	 */
	private noteEntry(position: SettingsHistoryState | null, landed?: Promise<number | null>): void {
		const record = (id: number | null) => {
			if (id === null) return;
			const entries = this.ownEntries.filter((entry) => entry.id !== id);
			if (position) entries.push({ id, state: position });
			this.ownEntries = entries.slice(-OWN_ENTRY_LIMIT);
			this.persist();
		};
		if (landed) void landed.then(record, () => {});
		else record(currentEntryId());
	}

	private entryShows(position: SettingsHistoryState | null, place: SettingsView): boolean {
		return position?.settingsView === place
			&& position.settingsCategory === this.category
			&& (place !== 'detail' || position.settingsItem === this.selected[this.category]);
	}

	/** Settings closed: the next visit starts at the index again. */
	forgetPlace(): void {
		this.hasPlace = false;
		this.persist();
	}

	consumeAnchor(): string | null {
		const anchor = this.pendingAnchor;
		this.pendingAnchor = null;
		return anchor;
	}

	consumeItem(): string | null {
		const item = this.pendingItem;
		this.pendingItem = null;
		return item;
	}

	/** True once for the row whose expansion a target asked to open. */
	consumeOpen(anchor: string): boolean {
		if (this.pendingOpen !== anchor) return false;
		this.pendingOpen = null;
		return true;
	}

	/** Back to a fresh state (tests; never needed in the app). */
	reset(): void {
		this.ownEntries = [];
		this.category = 'general';
		this.selected = {};
		this.tabs = {};
		this.view = 'page';
		this.stacked = false;
		this.onePane = {};
		this.pendingAnchor = null;
		this.pendingItem = null;
		this.pendingOpen = null;
		this.focusRequest = null;
		this.searchFocusRequest = 0;
		this.depth = 0;
		this.staleBelow = 0;
		this.hasPlace = false;
	}

	requestSearchFocus(): void {
		this.showIndex();
		this.searchFocusRequest += 1;
	}

	private requestFocus(pane: 'page' | 'detail'): void {
		this.focusRequest = { pane, n: (this.focusRequest?.n ?? 0) + 1 };
	}

	/** `from`: the category on screen before this move, when a detail opens. */
	private moveTo(view: SettingsView, from?: CategoryId): void {
		let pushed: SettingsHistoryState | null = null;
		let landed: Promise<number | null> | undefined;
		if (this.stacked && view !== 'index') {
			// Every step into a page or detail is its own Back step, even
			// sideways (detail to another detail via a link).
			const depth = this.depth + 1;
			const overList = view === 'detail' && this.view === 'page' && this.depth > 0 && from === this.category;
			const state: SettingsHistoryState = {
				settingsView: view,
				settingsDepth: depth,
				settingsCategory: this.category,
				...(view === 'detail' && this.selected[this.category] ? { settingsItem: this.selected[this.category] } : {}),
				...(this.staleBelow ? { settingsStaleBelow: this.staleBelow } : {}),
				...(overList ? { settingsOverList: true } : {})
			};
			// Router not ready (tests, early boot): the in-UI back still works.
			landed = writeEntry('push', (current) => inStack(state, current));
			this.depth = depth;
			this.overList = overList;
			pushed = state;
		}
		this.view = view;
		if (pushed) this.noteEntry(pushed, landed);
	}

	private notePlace(): void {
		this.hasPlace = this.view !== 'index';
		this.persist();
	}

	private persist(): void {
		try {
			const data: Persisted = {
				category: this.category, selected: { ...this.selected }, tabs: { ...this.tabs },
				...(this.hasPlace ? { view: this.view } : {}),
				...(this.ownEntries.length ? { entries: this.ownEntries } : {})
			};
			sessionStorage.setItem(STORAGE_KEY, JSON.stringify(data));
		} catch {
			// Storage blocked: last place is not remembered.
		}
	}

	private restore(): void {
		try {
			const raw = sessionStorage.getItem(STORAGE_KEY);
			if (!raw) return;
			const data = JSON.parse(raw) as Persisted;
			const page = pageNow(data.category);
			if (page) this.category = page;
			if (data.view === 'page' || data.view === 'detail') {
				this.view = data.view;
				this.hasPlace = !!page;
			}
			const selected: Partial<Record<CategoryId, string>> = {};
			for (const [k, v] of Object.entries(data.selected ?? {})) {
				const at = pageNow(k);
				// An old page's item never takes the place of the page's own.
				if (at && typeof v === 'string' && (at === k || !selected[at])) selected[at] = redirectTarget({ category: at, item: v }).item;
			}
			this.selected = selected;
			const tabs: Record<string, string> = {};
			for (const [k, v] of Object.entries(data.tabs ?? {})) if (typeof v === 'string') tabs[k] = v;
			this.tabs = tabs;
			this.ownEntries = (Array.isArray(data.entries) ? data.entries : [])
				.filter((entry) => typeof entry?.id === 'number' && typeof entry.state?.settingsView === 'string');
		} catch {
			// Missing or malformed: start at General.
		}
		this.placeFromAddress();
	}

	/**
	 * A reload, or Back/Forward into the app, onto an entry this tab addressed:
	 * Settings opens on the page that entry's address names, not on the page this
	 * tab had open last. A link loaded since, in another document, moved that.
	 * Runs before anything shows Settings, so no frame shows the other page.
	 */
	private placeFromAddress(): void {
		if (typeof location === 'undefined' || !returnVisit() || !addressedHere()) return;
		const target = settingsAddressTarget(location.search);
		if (!target) return;
		if (target === 'index') {
			this.view = 'index';
			this.hasPlace = false;
			return;
		}
		const own = this.positionLostToReload(null);
		const { category, item, tab } = target;
		this.category = category;
		this.hasPlace = true;
		if (item) {
			this.selected[category] = item;
			if (tab) this.tabs[tabKey(category, item)] = tab;
		} else if (PAGE_TYPES[category] === 'collection' && !panesStack()) {
			// Side by side, an open item would put its id in the address too.
			delete this.selected[category];
		}
		this.view = own?.settingsView ?? (item ? 'detail' : 'page');
	}
}

/** The entry `state` shows the page `target` (an address) names. */
function namesSamePage(state: SettingsHistoryState, target: SettingsTarget | 'index' | null): boolean {
	if (!target) return false;
	if (target === 'index') return state.settingsView === 'index';
	if (state.settingsCategory !== target.category) return false;
	return state.settingsView === 'detail' ? state.settingsItem === target.item : !target.item;
}

export const settingsNav = new SettingsNavigation();

// Settings' entries carry the page they show in the address bar; every other
// entry carries none, so closing Settings clears it.
addressRule([SETTINGS_PARAM, SETTINGS_ITEM_PARAM], (state) =>
	state.settingsOpen ? settingsNav.address(state as SettingsHistoryState) : null
);

/**
 * Open Settings at a target from anywhere in the app. When Settings is already
 * on screen the store moves in place; otherwise the layout opens the Settings
 * page with the target encoded in its one-shot `itemId`.
 */
export function openSettings(target: SettingsTarget): void {
	const onScreen = settingsNav.mounted > 0 && get(activeView)?.type === 'settings';
	if (onScreen) {
		settingsNav.go(target);
		return;
	}
	settingsNav.preset(target);
	layout.openFeaturePage('settings', encodeTarget(target));
}

/** Legacy tab names (`license`, `api`...) mapped onto `openSettings`. Unknown names are ignored. */
export function openSettingsForLegacyTab(tab: string): boolean {
	const target = LEGACY_TAB_MAP[tab];
	if (!target) return false;
	openSettings({ ...target });
	return true;
}
