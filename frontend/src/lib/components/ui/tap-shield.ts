/**
 * The phone's guard against a double tap going through a sheet or dialog that
 * just closed. The second tap lands where the sheet was, on whatever the page
 * has there (a tab, a send button). A touch that starts within a moment of the
 * close, where the closing tap was, has its click taken away, so it presses and
 * focuses nothing.
 *
 * It covers nothing else: a tap on another control, a swipe or a scroll in that
 * moment work as usual, and so do a mouse, a keyboard and a screen reader's own
 * click. A close no touch made (Back, Escape) takes nothing.
 *
 * PhoneSheet and the composer's sheets raise it as they close; focusTrap raises
 * it when a modal dialog goes away; the Workers sheet raises it when its page
 * changes under the finger. It does nothing on the web.
 */
import { platform } from '$lib/stores/platform.svelte';

/** Longer than a double tap (300ms and its press) and a sheet's slide out (220ms). */
export const TAP_SHIELD_MS = 380;

/** How far apart, in px, the two taps of a double tap may land. */
const SAME_SPOT = 48;
/** A close this long after the last touch was not that tap's doing. */
const TOUCH_MADE_IT_MS = 1000;

interface Spot { x: number; y: number; at: number }
/** Where and when the last touch started. */
let last: Spot | null = null;
/** The tap that closed the sheet, while the guard is up. */
let raised: Spot | null = null;
/** The touch now on the screen, or just lifted, began while the guard was up. */
let caught = false;
let timer: ReturnType<typeof setTimeout> | undefined;

function press(event: PointerEvent) {
	caught = false;
	if (event.pointerType !== 'touch') return;
	const { clientX: x, clientY: y } = event;
	caught = !!raised && Math.hypot(x - raised.x, y - raised.y) <= SAME_SPOT;
	last = { x, y, at: Date.now() };
}

/** What a tap leaves behind once the finger lifts. `detail` is 0 for a click no finger made. */
function swallow(event: MouseEvent) {
	if (!caught || event.detail === 0) return;
	event.stopPropagation();
	event.preventDefault();
}

// From the start, so the tap that closes the first sheet is known.
if (typeof window !== 'undefined') {
	window.addEventListener('pointerdown', press, true);
	window.addEventListener('mousedown', swallow, true);
	window.addEventListener('click', swallow, true);
}

/** `answered`: what the last tap asked for has only now replaced what was under the finger, however long it took. */
export function shieldTaps(answered = false) {
	if (!platform.isMobile || !last || (!answered && Date.now() - last.at > TOUCH_MADE_IT_MS)) return;
	raised = last;
	clearTimeout(timer);
	timer = setTimeout(() => (raised = null), TAP_SHIELD_MS);
}
