/**
 * Dragging a chat row to a new place in its group. SessionCard decides when a
 * press becomes a move (a mouse drag, or a finger that held first) and hands
 * the pointer over; from then on it is followed here.
 *
 * Nothing in the DOM moves while the row is held: it follows the pointer and
 * the rows it passes step aside, all by transform. A browser drops a touch
 * whose element is re-inserted, and a list that re-lays itself out under the
 * pointer cannot be aimed at. The new order lands once, on release, and every
 * row then glides from where it was drawn to where it now is.
 */
import { tick } from 'svelte';

/** How close to the list's edge the pointer scrolls it, and how fast at most. */
const EDGE_PX = 48;
const EDGE_SPEED = 12;
/** The sticky lane header covers the top of the list. */
const HEADER_PX = 36;
const GLIDE_MS = 180;

interface Slot { id: string; top: number; height: number }

export interface MoveStart {
	id: string;
	/** The group's rows, top to bottom. The row moves only among these. */
	ids: string[];
	list: HTMLElement;
	pointerId: number;
	/** Where the press began, and where the pointer is now. */
	startY: number;
	clientY: number;
	onDrop: (id: string, ids: string[]) => void;
}

/** Where the row held `dy` px from its own slot would land: it takes a
 *  neighbour's place once it covers half of it. */
export function landingIndex(slots: readonly Omit<Slot, 'id'>[], from: number, dy: number): number {
	const top = slots[from].top + dy;
	const bottom = top + slots[from].height;
	const middle = (i: number) => slots[i].top + slots[i].height / 2;
	let to = from;
	while (to < slots.length - 1 && bottom > middle(to + 1)) to++;
	if (to === from) while (to > 0 && top < middle(to - 1)) to--;
	return to;
}

/** `ids` with the one at `from` taken out and put back at `to`. */
export function reordered(ids: readonly string[], from: number, to: number): string[] {
	const next = [...ids];
	next.splice(to, 0, ...next.splice(from, 1));
	return next;
}

const rowsIn = (list: HTMLElement) => [...list.querySelectorAll<HTMLElement>('[data-session-card]')];

/**
 * Apply `change`, then glide the rows of `ids` from where they were drawn to
 * their new places, `moved` on top. Focus survives: a browser blurs a focused
 * row it re-inserts. `reveal` scrolls `moved` into view where it ends up, which
 * has to happen before the glide draws it somewhere else.
 */
export async function glideRows(
	list: HTMLElement, ids: readonly string[], moved: string, change: () => void, { reveal = false } = {}
): Promise<void> {
	const wanted = new Set(ids);
	const before = new Map(rowsIn(list).filter((el) => wanted.has(el.dataset.sessionCard!)).map((el) => [el, el.getBoundingClientRect().top]));
	const focused = document.activeElement instanceof HTMLElement && list.contains(document.activeElement) ? document.activeElement : null;
	const scrolled = list.scrollTop;
	// The browser would otherwise follow whichever row it was anchored to.
	list.style.overflowAnchor = 'none';
	change();
	await tick();
	if (focused?.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
	if (list.scrollTop !== scrolled) list.scrollTop = scrolled;
	// Measure rows at rest: one may still be gliding from the last move.
	for (const el of before.keys()) for (const glide of el.getAnimations?.() ?? []) glide.cancel();
	if (reveal) rowsIn(list).find((el) => el.dataset.sessionCard === moved)?.scrollIntoView?.({ block: 'nearest' });
	const reduced = typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
	if (!reduced) {
		for (const [el, top] of before) {
			const travel = top - el.getBoundingClientRect().top;
			if (Math.abs(travel) < 0.5 || !el.animate) continue;
			const zIndex = el.dataset.sessionCard === moved ? 5 : 'auto';
			el.animate([{ transform: `translateY(${travel}px)`, zIndex }, { transform: 'none', zIndex }], {
				duration: GLIDE_MS, easing: 'cubic-bezier(0.16, 1, 0.3, 1)'
			});
		}
	}
	setTimeout(() => list.style.removeProperty('overflow-anchor'), GLIDE_MS);
}

export class RowMove {
	/** The row being moved, or null. */
	id = $state<string | null>(null);
	#ids = $state.raw<string[]>([]);
	#dy = $state(0);
	#to = $state(0);

	#from = 0;
	#slots: Slot[] = [];
	/** The height a row passed over steps aside by: the held row and one gap. */
	#step = 0;
	#start: MoveStart | null = null;
	#clientY = 0;
	#startScroll = 0;
	#frame = 0;

	/** The rows the move is among, for the caller to notice when they change. */
	get ids(): readonly string[] { return this.#ids; }

	/** How far a row is drawn from its own place, or null when nothing moves. */
	shiftOf(id: string): number | null {
		if (this.id === null) return null;
		if (id === this.id) return this.#dy;
		const at = this.#ids.indexOf(id);
		if (at < 0) return null;
		if (at > this.#from && at <= this.#to) return -this.#step;
		if (at < this.#from && at >= this.#to) return this.#step;
		return 0;
	}

	start(start: MoveStart): void {
		this.#stop();
		const { list, ids, id } = start;
		const origin = list.getBoundingClientRect().top - list.scrollTop;
		const byId = new Map(rowsIn(list).map((el) => [el.dataset.sessionCard!, el]));
		const slots: Slot[] = [];
		for (const other of ids) {
			const el = byId.get(other);
			if (!el) return;
			// A row still gliding from the last move is measured where it ends up.
			for (const glide of el.getAnimations?.() ?? []) glide.finish();
			const rect = el.getBoundingClientRect();
			slots.push({ id: other, top: rect.top - origin, height: rect.height });
		}
		const from = ids.indexOf(id);
		if (from < 0 || slots.length < 2) return;
		this.#start = start;
		this.#slots = slots;
		this.#from = from;
		this.#step = slots[from].height + (slots[1].top - slots[0].top - slots[0].height);
		this.#startScroll = list.scrollTop;
		this.#clientY = start.clientY;
		this.#ids = [...ids];
		this.#to = from;
		this.#dy = 0;
		this.id = id;
		// Keeps a mouse that leaves the window, or lifts outside it, ours.
		try { byId.get(id)?.setPointerCapture?.(start.pointerId); } catch { /* the pointer is already gone */ }
		window.addEventListener('pointermove', this.#onMove, { passive: false });
		window.addEventListener('pointerup', this.#onUp);
		window.addEventListener('pointercancel', this.#onCancel);
		this.#follow();
		this.#frame = requestAnimationFrame(this.#scrollAtEdge);
	}

	/** Let go without moving anything: every row glides back. */
	cancel(): void {
		const start = this.#start;
		if (!start) return;
		void glideRows(start.list, this.#ids, start.id, () => this.#stop());
	}

	/** Forget the move at once, with no glide: the list is going away. */
	destroy(): void {
		this.#stop();
	}

	#stop(): void {
		cancelAnimationFrame(this.#frame);
		window.removeEventListener('pointermove', this.#onMove);
		window.removeEventListener('pointerup', this.#onUp);
		window.removeEventListener('pointercancel', this.#onCancel);
		this.#start = null;
		this.id = null;
		this.#ids = [];
	}

	/** The held row's distance from its slot as the pointer asks, unclamped. */
	#asked(start: MoveStart): number {
		return this.#clientY - start.startY + start.list.scrollTop - this.#startScroll;
	}

	#limits(): [min: number, max: number] {
		const own = this.#slots[this.#from];
		const last = this.#slots[this.#slots.length - 1];
		return [this.#slots[0].top - own.top, last.top + last.height - own.top - own.height];
	}

	#follow(): void {
		const start = this.#start;
		if (!start) return;
		const [min, max] = this.#limits();
		this.#dy = Math.max(min, Math.min(max, this.#asked(start)));
		this.#to = landingIndex(this.#slots, this.#from, this.#dy);
	}

	/** Holding the row near the list's edge scrolls it, until the group ends. */
	#scrollAtEdge = (): void => {
		const start = this.#start;
		if (!start) return;
		const { list } = start;
		const rect = list.getBoundingClientRect();
		const [min, max] = this.#limits();
		const asked = this.#asked(start);
		const over = Math.max(0, this.#clientY - (rect.bottom - EDGE_PX));
		const under = Math.max(0, rect.top + HEADER_PX + EDGE_PX - this.#clientY);
		const speed = (depth: number) => Math.max(1, Math.min(1, depth / EDGE_PX) * EDGE_SPEED);
		// Never past the group's end: that would pull the row off the pointer.
		const by = under > 0 ? -Math.min(speed(under), Math.max(0, asked - min))
			: over > 0 ? Math.min(speed(over), Math.max(0, max - asked)) : 0;
		if (by !== 0) {
			list.scrollTop += by;
			this.#follow();
		}
		this.#frame = requestAnimationFrame(this.#scrollAtEdge);
	};

	#onMove = (event: PointerEvent): void => {
		if (event.pointerId !== this.#start?.pointerId) return;
		event.preventDefault();
		this.#clientY = event.clientY;
		this.#follow();
	};

	#onUp = (event: PointerEvent): void => {
		const start = this.#start;
		if (!start || event.pointerId !== start.pointerId) return;
		this.#clientY = event.clientY;
		this.#follow();
		const from = this.#from;
		const to = this.#to;
		if (to === from) return this.cancel();
		const next = reordered(start.ids, from, to);
		void glideRows(start.list, start.ids, start.id, () => {
			this.#stop();
			start.onDrop(start.id, next);
		});
	};

	#onCancel = (event: PointerEvent): void => {
		if (event.pointerId === this.#start?.pointerId) this.cancel();
	};
}
