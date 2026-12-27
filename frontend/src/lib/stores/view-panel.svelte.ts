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

/** Whether a page shell (ViewShell) shows one pane at a time: on a phone, or in a narrow card. */
export function panesStack(windowWidth = typeof window === 'undefined' ? 0 : window.innerWidth): boolean {
	if (platform.isMobile) return true;
	return room > 0 ? room < STACK_BELOW : windowWidth > 0 && windowWidth <= STACK_WINDOW;
}
