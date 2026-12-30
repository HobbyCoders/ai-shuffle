/**
 * Press the menu button, slide up to a place, let go: one movement, with a
 * finger or with the mouse.
 *
 * Only a touch that heads up takes it. A tap stays the button's click, and the
 * swipe home never starts on the button (`data-no-drawer-swipe`). The sheet
 * opens under the finger; what can be let go on carries `data-slide-to`, and
 * `data-under` marks the one the finger is on. Letting go there is a tap on it.
 * Anywhere else closes the menu, unless it was a flick. A second finger, or
 * Android taking the touch for a gesture of its own, closes it too. A mouse
 * needs no axis: any drag off the button opens the menu.
 */
/** Movement before a gesture picks an axis. Below it, a touch is a tap. */
export const AXIS_SLOP = 8;

/** A flick this short opens the menu and no more: nobody has read what it ended on. */
export const FLICK_MS = 200;

/** Up enough to be a slide: from a page's button, at the right, Files is a shallow diagonal. */
const MIN_SLOPE = 0.2;

export interface MenuSlide {
	open: () => void;
	close: () => void;
}

/** The sheet takes the focus. Its ring is for a keyboard, so it waits for one. */
function quietFocus() {
	document.documentElement.setAttribute('data-menu-slide', '');
	window.addEventListener('keydown', () => document.documentElement.removeAttribute('data-menu-slide'), { once: true, capture: true });
}

export function slideToPlace(node: HTMLElement, options: MenuSlide) {
	let from: { id: number; x: number; y: number } | null = null;
	let openedAt: number | null = null;
	let under: HTMLElement | null = null;

	function point(el: HTMLElement | null) {
		if (el === under) return;
		under?.removeAttribute('data-under');
		under = el;
		under?.setAttribute('data-under', '');
	}
	const placeAt = (touch: { clientX: number; clientY: number }) =>
		document.elementFromPoint(touch.clientX, touch.clientY)?.closest<HTMLElement>('[data-slide-to]') ?? null;
	function end(): boolean {
		const sliding = openedAt !== null;
		from = null;
		window.removeEventListener('touchstart', another, true);
		openedAt = null;
		return sliding;
	}
	function cancel() {
		point(null);
		if (end()) options.close();
	}

	function start(event: TouchEvent) {
		if (event.touches.length !== 1) return cancel();
		const touch = event.touches[0];
		from = { id: touch.identifier, x: touch.clientX, y: touch.clientY };
		window.addEventListener('touchstart', another, { capture: true, passive: true });
	}
	/** A second finger lands wherever it likes, the sheet included. */
	function another(event: TouchEvent) {
		if (event.touches.length !== 1) cancel();
	}
	function move(event: TouchEvent) {
		const touch = from && Array.from(event.touches).find((t) => t.identifier === from!.id);
		if (!from || !touch) return;
		if (event.touches.length !== 1) return cancel();
		if (openedAt === null) {
			const dx = touch.clientX - from.x;
			const dy = touch.clientY - from.y;
			if (Math.max(Math.abs(dx), Math.abs(dy)) <= AXIS_SLOP) return;
			if (-dy < Math.abs(dx) * MIN_SLOPE || !event.cancelable) { end(); return; }
			openedAt = event.timeStamp;
			quietFocus();
			options.open();
		}
		event.preventDefault();
		point(placeAt(touch));
	}
	function release(event: TouchEvent) {
		const touch = from && Array.from(event.changedTouches).find((t) => t.identifier === from!.id);
		if (!touch) return;
		const opened = openedAt;
		if (!end() || opened === null) return;
		// The slide is not also a click on the button.
		if (event.cancelable) event.preventDefault();
		point(null);
		if (event.touches.length) return options.close();
		if (event.timeStamp - opened < FLICK_MS) return;
		// The sheet may have come up under a finger that has not moved since.
		const target = placeAt(touch);
		if (target) target.click();
		else options.close();
	}

	let press: { x: number; y: number } | null = null;
	function mouseDown(event: MouseEvent) {
		if (event.button !== 0) return;
		press = { x: event.clientX, y: event.clientY };
		window.addEventListener('mousemove', mouseMove);
		window.addEventListener('mouseup', mouseUp);
		window.addEventListener('blur', mouseGone);
	}
	function mouseEnd() {
		press = null;
		openedAt = null;
		window.removeEventListener('mousemove', mouseMove);
		window.removeEventListener('mouseup', mouseUp);
		window.removeEventListener('blur', mouseGone);
	}
	/** The window lost the pointer: nobody will say where it was let go. */
	function mouseGone() {
		const opened = openedAt !== null;
		point(null);
		mouseEnd();
		if (opened) options.close();
	}
	function mouseMove(event: MouseEvent) {
		if (!press) return;
		if (!(event.buttons & 1)) return mouseGone();
		if (openedAt === null) {
			if (Math.max(Math.abs(event.clientX - press.x), Math.abs(event.clientY - press.y)) <= AXIS_SLOP) return;
			openedAt = event.timeStamp;
			quietFocus();
			options.open();
		}
		event.preventDefault();
		point(placeAt(event));
	}
	function mouseUp(event: MouseEvent) {
		if (event.button !== 0) return;
		const opened = openedAt;
		mouseEnd();
		point(null);
		if (opened === null) return;
		if (event.target instanceof Node && node.contains(event.target)) {
			// Let go back on the button: the slide is not also a click on it.
			window.addEventListener('click', swallow, { capture: true, once: true });
			setTimeout(() => window.removeEventListener('click', swallow, true));
		}
		if (event.timeStamp - opened < FLICK_MS) return;
		const target = placeAt(event);
		if (target) target.click();
		else options.close();
	}
	const swallow = (event: Event) => { event.stopPropagation(); event.preventDefault(); };

	node.addEventListener('mousedown', mouseDown);
	node.addEventListener('touchstart', start, { passive: true });
	node.addEventListener('touchmove', move, { passive: false });
	node.addEventListener('touchend', release);
	node.addEventListener('touchcancel', cancel);
	return {
		update(next: MenuSlide) { options = next; },
		destroy() {
			point(null);
			end();
			mouseEnd();
			node.removeEventListener('mousedown', mouseDown);
			node.removeEventListener('touchstart', start);
			node.removeEventListener('touchmove', move);
			node.removeEventListener('touchend', release);
			node.removeEventListener('touchcancel', cancel);
		}
	};
}
