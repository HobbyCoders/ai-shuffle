/**
 * The chat list's one movement: a row that changes place, or closes the gap
 * another row left, glides there instead of jumping.
 *
 * `placesIn` reads where the marked elements are drawn before a change;
 * `glideFrom` runs after it and moves each from there. Only what is on screen
 * moves, only downwards or upwards, and nothing depends on it finishing.
 */
import { play } from '$lib/motion/move';
import { springs } from '$lib/motion/spring';

/** How far past the list's edges a row still counts: one that comes into sight glides in from there. */
const MARGIN = 160;
/** More rows than this changing place at once is a new list, not a move. */
const MOST = 20;
/** More new rows than this is a page of history, or a lane opening. */
const MOST_NEW = 3;

const marked = (list: HTMLElement) => [...list.querySelectorAll<HTMLElement>('[data-session-card], [data-glide]')];
const keyOf = (el: HTMLElement) => el.dataset.sessionCard ?? el.dataset.glide ?? '';

/** Glides under way: a new one starts from where the row is drawn, so the old one ends. */
const gliding = new WeakMap<HTMLElement, Animation>();

/** End a row's glide, so what opens beside it measures where the row rests. */
export function endGlide(el: HTMLElement): void {
	gliding.get(el)?.cancel();
	gliding.delete(el);
}

export type Places = Map<string, number>;

/** Where each marked element in sight is drawn, by its key. Null when the list is not on screen. */
export function placesIn(list: HTMLElement): Places | null {
	const view = list.getBoundingClientRect();
	if (!view.height) return null;
	const places: Places = new Map();
	for (const el of marked(list)) {
		const { top, bottom } = el.getBoundingClientRect();
		if (bottom > view.top - MARGIN && top < view.bottom + MARGIN) places.set(keyOf(el), top);
	}
	return places;
}

export function glideFrom(list: HTMLElement, before: Places): void {
	const view = list.getBoundingClientRect();
	const moved: [HTMLElement, number][] = [];
	const fresh: HTMLElement[] = [];
	for (const el of marked(list)) endGlide(el);
	for (const el of marked(list)) {
		const { top, bottom } = el.getBoundingClientRect();
		if (bottom <= view.top || top >= view.bottom) continue;
		const from = before.get(keyOf(el));
		if (from === undefined) fresh.push(el);
		else if (Math.abs(from - top) >= 1) moved.push([el, from - top]);
	}
	if (moved.length > MOST) return;
	for (const [el, dy] of moved) {
		const glide = play(el, [{ transform: `translateY(${dy}px)` }, { transform: 'none' }], { spring: springs.move });
		if (glide) gliding.set(el, glide);
	}
	if (fresh.length <= MOST_NEW) for (const el of fresh) play(el, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick });
}

/** The selected row's highlight, sliding from the row it was on to the row it is on. */
export class SelectionGlide {
	#mark: HTMLElement | null = null;

	/** `from` and `to` are rows of `list`. Returns false when there is nothing to show. */
	slide(list: HTMLElement, from: DOMRect | null, to: HTMLElement | null): boolean {
		const start = this.#mark?.getBoundingClientRect() ?? from;
		this.stop();
		if (!start || !to) return false;
		const view = list.getBoundingClientRect();
		const end = to.getBoundingClientRect();
		const seen = (r: DOMRect) => r.height > 0 && r.bottom > view.top && r.top < view.bottom;
		if (!seen(start) || !seen(end) || Math.abs(start.top - end.top) < 1) return false;
		const mark = document.createElement('div');
		mark.className = 'row-highlight';
		mark.setAttribute('aria-hidden', 'true');
		Object.assign(mark.style, {
			left: `${end.left - view.left}px`, top: `${end.top - view.top + list.scrollTop}px`,
			width: `${end.width}px`, height: `${end.height}px`
		});
		// Last, behind every row: the list's first child is styled as such.
		list.append(mark);
		const animation = play(mark, [{ transform: `translateY(${start.top - end.top}px)` }, { transform: 'none' }], { spring: springs.quick });
		if (!animation) {
			mark.remove();
			return false;
		}
		this.#mark = mark;
		list.dataset.gliding = '';
		const done = () => { if (this.#mark === mark) this.stop(list); };
		animation.finished.then(done, done);
		return true;
	}

	stop(list: HTMLElement | null = this.#mark?.parentElement ?? null): void {
		this.#mark?.remove();
		this.#mark = null;
		if (list) delete list.dataset.gliding;
	}
}
