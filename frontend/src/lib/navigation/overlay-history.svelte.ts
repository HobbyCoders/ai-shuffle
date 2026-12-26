/**
 * The layout's own overlays as history entries, for both shells: Settings and
 * the web UI's sidebar drawer (the sidebar over the page at phone width).
 *
 * Both follow the layout store, whose subscribers hear a change in the same
 * call that made it. Opening Settings therefore pushes its entry before
 * Settings mounts and adds steps of its own, and a navigation's pushes queue
 * after the pops of the overlays it closed.
 */
import { layout, type ActiveView } from '$lib/stores/layout.svelte';
import { backToChats, nameLoadedPlace, placeUnderSettings, recordPlace } from '$lib/services/session-navigation';
import { platform } from '$lib/stores/platform.svelte';
import { decodeTarget, openSettings, settingsAddressTarget, settingsNav } from '$lib/settings/navigation.svelte';
import { addressedHere, appHistory, leaveReloadedCovers, loadedOnCover, overlayEntry, returnVisit } from './app-history.svelte';

/** Marks Settings' own entries: the one it opened on and every step inside it. */
export const SETTINGS_ENTRY = 'settingsOpen';
/**
 * Marks the entry Settings' overlay pushed, and Settings' pages above it copy
 * it: that stack is the overlay's, so closing Settings pops it, even after a
 * reload. Settings shown on the page as loaded stands on an entry it did not
 * push, and its pages carry no such mark.
 */
export const SETTINGS_OWNED = 'settingsOwned';
/** Marks the sidebar drawer's entry (the phone app's drawer uses the same one). */
export const DRAWER_ENTRY = 'mobileDrawer';

/**
 * The page Settings was opened over. Back lands on the entry that page stood
 * on, so it shows again: a feature page (Automations' "Open Claude settings")
 * or, otherwise, the chat.
 */
let beneathSettings: ActiveView | null = null;

/**
 * Settings: Back from the page it opened on returns to the page it was opened
 * over. Closing it pops its phone pages too: the entry it leaves says how many
 * there are (`settingsDepth`), even after a widening put the pages side by side.
 * Forward onto its entry opens it again.
 */
export const settingsEntry = overlayEntry(
	SETTINGS_ENTRY,
	() => {
		if (layout.current.activeView?.type !== 'settings') return;
		const beneath = beneathSettings;
		if (beneath && beneath.type !== 'session' && beneath.type !== 'settings') layout.openFeaturePage(beneath.type);
		else backToChats();
	},
	{
		depth: (current) => (typeof current.settingsDepth === 'number' ? current.settingsDepth : 0),
		navigation: true,
		carries: { [SETTINGS_OWNED]: true },
		reopen: () => {
			layout.openFeaturePage('settings');
			return true;
		}
	}
);

/** The web sidebar drawer: Back closes it and keeps the page under it; Forward opens it again. */
export const webDrawerEntry = overlayEntry(DRAWER_ENTRY, () => layout.setSidebarCollapsed(true), {
	reopen: () => {
		if (!layout.current.sidebarOverlay) return false;
		layout.setSidebarCollapsed(false);
		return true;
	}
});

/**
 * The drawer is still open but its entry went with an overlay under it
 * (Settings closed from the rail with its panel open, or opened there): it
 * gets an entry again, over the page now on screen. Checked once the change
 * that closed the overlay has finished, so a drawer that same change closes
 * (a pick from it) gets none.
 */
function keepDrawerEntry(): void {
	const state = layout.current;
	if (state.sidebarOverlay && !state.sidebarCollapsed && !webDrawerEntry.live) webDrawerEntry.opened();
}

/**
 * The drawer closed: its entry goes, once the change that closed it has
 * finished. The rail's Chats button closes the list as it opens the chat and
 * shows it again in the same change; popping the entry then would only push
 * another over the page that is about to close.
 */
function dropDrawerEntry(): void {
	const state = layout.current;
	if (!(state.sidebarOverlay && !state.sidebarCollapsed)) webDrawerEntry.dismissed();
}

/**
 * Boot has settled the page: make Settings agree with the address the app
 * loaded on (`search`).
 *
 * - A reload (or Back/Forward into the app) onto Settings: its entry is the one
 *   it loaded on, and the Back steps under it are still there. Settings takes
 *   that entry over and pushes nothing. The entry is proved this tab's Settings
 *   by number (`addressedHere`), never by the layout: the layout is shared by
 *   every tab, and another tab may have opened a chat (or Settings) since.
 * - A link or bookmark to a Settings page, including one reloaded after its
 *   first load failed: that page opens over an entry without the address, so
 *   Back closes Settings and stays in the app.
 * - The reader moved on during boot (`claimed`): their choice stays and only
 *   the address is put right.
 */
export function openSettingsAddress(search: string, claimed = false): void {
	// A cover's entry over Settings carries Settings' address too. Step off it
	// first, or Settings would take the cover's entry for its own.
	if (settingsAddressTarget(search) && loadedOnCover()) {
		void leaveReloadedCovers().then(() => placeSettings(search, claimed));
		return;
	}
	placeSettings(search, claimed);
	// On the phone the loaded entry then names its place, once a cover the
	// reload closed has given up its Back step.
	if (platform.isMobile && layout.current.activeView?.type !== 'settings') void leaveReloadedCovers().then(nameLoadedPlace);
}

function placeSettings(search: string, claimed: boolean): void {
	const target = settingsAddressTarget(search);
	const restored = layout.current.activeView?.type === 'settings';
	if (claimed || (!target && !restored)) {
		void appHistory.readdress();
		return;
	}
	if (!target && returnVisit()) {
		// Every Settings entry carries its address, so a reload or Back/Forward
		// onto an entry without one is not Settings: the layout restored the view
		// the app last showed (Back pressed while a reload was starting lands on
		// the page under Settings as a new document).
		backToChats();
		void appHistory.readdress();
		return;
	}
	if (target && returnVisit() && addressedHere()) {
		// Its rewrite also gives the entry the page's address. Live first, so
		// opening Settings adds no entry; Settings comes back on the page the
		// address names (`placeFromAddress`), which it took before anything showed.
		settingsEntry.adopt();
		if (!restored) layout.openFeaturePage('settings');
		return;
	}
	if (platform.isMobile) placeUnderSettings();
	else void appHistory.replace(() => ({}));
	// The entry Settings opens with names the linked page from its first write.
	if (target && target !== 'index') settingsNav.preset(target, { link: true });
	// The index's own address opens the index, not the page this tab last had
	// open (a phone stack would otherwise be rebuilt up to it).
	else if (target === 'index') settingsNav.forgetPlace();
	if (restored) {
		// Already showing, so no layout change will push its entry.
		settingsEntry.opened();
		if (settingsNav.stacked) settingsNav.resetStack('index');
	}
	if (target && target !== 'index') openSettings(target);
	else if (!restored) layout.openFeaturePage('settings');
}

let installed: (() => void) | null = null;

/** Start following the layout. Returns the stop function; installing twice is one install. */
export function installOverlayHistory(): () => void {
	if (installed) return installed;
	let first = true;
	let settingsShown = false;
	let drawerShown = false;
	let shownView: ActiveView | null = null;
	beneathSettings = null;
	const unsubscribe = layout.subscribe((state) => {
		const settings = state.activeView?.type === 'settings';
		const drawer = state.sidebarOverlay && !state.sidebarCollapsed;
		if (settings && !settingsShown) beneathSettings = first ? null : shownView;
		// The first call is the page as loaded (a reload onto Settings): no step.
		if (!first) {
			// Closings pop top-first: a drawer open over Settings has its entry
			// above Settings' and carries Settings' marker too, so Settings
			// closing pops the drawer's entry first itself; the drawer's own
			// close only follows once its change has finished.
			if (!drawer && drawerShown) queueMicrotask(dropDrawerEntry);
			// The phone's pages have entries of their own, over or under Settings'.
			if (platform.isMobile) recordPlace(shownView, state.activeView, settingsEntry);
			if (!settings && settingsShown) settingsEntry.dismissed();
			if (settings && !settingsShown) {
				// Opened at a target (a search hit, a "set up GitHub" link): Settings'
				// entry names that page from its first write, not the page it was
				// last on until the shell loads and applies the target.
				const target = decodeTarget(state.activeView?.itemId);
				if (target) settingsNav.preset(target);
				settingsEntry.opened();
			}
			if (drawer && !drawerShown) webDrawerEntry.opened();
			else if (drawer && !webDrawerEntry.live) queueMicrotask(keepDrawerEntry);
		}
		first = false;
		settingsShown = settings;
		drawerShown = drawer;
		shownView = state.activeView;
	});
	installed = () => {
		unsubscribe();
		installed = null;
	};
	return installed;
}
