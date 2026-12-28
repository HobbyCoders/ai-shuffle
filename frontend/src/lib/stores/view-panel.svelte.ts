/**
 * How much room a page has, and whether its list and its detail share it. Pages
 * lie in the card beside the side panel, so the window's width does not say; the
 * desktop shell (AppLayout) does. Without a shell the window is the measure.
 */
import { platform } from './platform.svelte';

/** Below this the list and the detail take turns. */
const STACK_BELOW = 680;
const STACK_WINDOW = 600;

let room = $state(0);
export const pageRoom = {
	/** The card's width; 0 while no shell has said. */
	get width(): number { return room; },
	set width(value: number) { room = value; }
};

/**
 * The desktop's side panel shows one thing at a time over its bar: the chats, the
 * open page's own list, or search. The panel (Sidebar) says where the other two
 * go; a page (ViewShell) and search (SpotlightSearch) put themselves there.
 * `list` is null while the panel has no room beside the card: the page then keeps
 * its list in the card.
 */
export const sidePanel = $state({
	list: null as HTMLElement | null,
	search: null as HTMLElement | null,
	/** The panel is on screen (search may be over the page's list): choices a page keeps in its list need no second place in the card. */
	open: false,
	/** Search is open: the panel is on screen for it even where it is hidden otherwise. */
	searching: false,
	closeSearch: null as (() => void) | null
});

/** What each page had open last, so it comes back on that. For this run of the app. */
export const lastOpen: Record<string, string | undefined> = {};

/** Whether a page shell (ViewShell) shows one pane at a time: on a phone, or in a narrow card. */
export function panesStack(windowWidth = typeof window === 'undefined' ? 0 : window.innerWidth): boolean {
	if (platform.isMobile) return true;
	return room > 0 ? room < STACK_BELOW : windowWidth > 0 && windowWidth <= STACK_WINDOW;
}
