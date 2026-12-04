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
import { settingsNav } from '$lib/settings/navigation.svelte';
import { backToChats } from '$lib/services/session-navigation';
import { overlayEntry } from './app-history.svelte';

/** Marks Settings' own entries: the one it opened on and every step inside it. */
export const SETTINGS_ENTRY = 'settingsOpen';
/** Marks the sidebar drawer's entry (the phone app's drawer uses the same one). */
export const DRAWER_ENTRY = 'mobileDrawer';

/**
 * The page Settings was opened over. Back lands on the entry that page stood
 * on, so it shows again: a feature page (Automations' "Open Claude settings")
 * or, otherwise, the chat.
 */
let beneathSettings: ActiveView | null = null;

/** Settings: Back from the page it opened on returns to the page it was opened over. */
export const settingsEntry = overlayEntry(
	SETTINGS_ENTRY,
	() => {
		if (layout.current.activeView?.type !== 'settings') return;
		const beneath = beneathSettings;
		if (beneath && beneath.type !== 'session' && beneath.type !== 'settings') layout.openFeaturePage(beneath.type);
		else backToChats();
	},
	{ depth: () => (settingsNav.stacked ? settingsNav.depth : 0), navigation: true }
);

/** The web sidebar drawer: Back closes it and keeps the page under it. */
export const webDrawerEntry = overlayEntry(DRAWER_ENTRY, () => layout.setSidebarCollapsed(true));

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
			// above Settings' (opening Settings closes the drawer), and that entry
			// carries Settings' marker too, so Settings popping first would take it.
			if (!drawer && drawerShown) webDrawerEntry.dismissed();
			if (!settings && settingsShown) settingsEntry.dismissed();
			if (settings && !settingsShown) settingsEntry.opened();
			if (drawer && !drawerShown) webDrawerEntry.opened();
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
