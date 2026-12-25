/**
 * The phone's guard against a double tap going through a sheet or dialog that
 * just closed. The second tap lands where the sheet was, on whatever the page
 * has there (a tab, a send button). A touch that starts within a moment of the
 * close has its click taken away, so it presses and focuses nothing.
 *
 * It covers nothing: a swipe or a scroll in that moment works as usual, and so
 * do a mouse, a keyboard and a screen reader's own click.
 *
 * PhoneSheet and the composer's sheets raise it as they close; focusTrap raises
 * it when a modal dialog goes away. It does nothing on the web.
 */
import { platform } from '$lib/stores/platform.svelte';

/** Longer than a double tap (300ms and its press) and a sheet's slide out (220ms). */
export const TAP_SHIELD_MS = 380;

let raised = false;
/** The touch now on the screen, or just lifted, began while the guard was up. */
let caught = false;
let listening = false;
let timer: ReturnType<typeof setTimeout> | undefined;

function press(event: PointerEvent) {
	caught = raised && event.pointerType === 'touch';
}

/** What a tap leaves behind once the finger lifts. `detail` is 0 for a click no finger made. */
function swallow(event: MouseEvent) {
	if (!caught || event.detail === 0) return;
	event.stopPropagation();
	event.preventDefault();
}

export function shieldTaps() {
	if (!platform.isMobile || typeof window === 'undefined') return;
	if (!listening) {
		listening = true;
		window.addEventListener('pointerdown', press, true);
		window.addEventListener('mousedown', swallow, true);
		window.addEventListener('click', swallow, true);
	}
	raised = true;
	clearTimeout(timer);
	timer = setTimeout(() => (raised = false), TAP_SHIELD_MS);
}
