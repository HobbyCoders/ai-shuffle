import { play, settled } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * A sent message flies from the composer into its bubble (desktop).
 *
 * The composer notes where the words were as it clears; the transcript row that
 * turns up with those words takes them. A copy of the bubble makes the trip
 * inside the chat view, so it can cross from the composer into the scroller.
 * The row itself is in place, invisible, from its first frame. Without a match
 * within a moment (a queued message, a refused send) nothing happens.
 */
const TAKE_WITHIN_MS = 1500;
/** Longer messages would drag a wall of text across the page. */
const MAX_HEIGHT = 260;

const key = (text: string) => text.replace(/\s+/g, ' ').trim().slice(0, 60);

let waiting: { left: number; top: number; key: string; at: number } | null = null;
let flight: { key: string; ghost: HTMLElement | null; bubble: HTMLElement } | null = null;

/** Call just before the composer clears. */
export function noteSend(editor: HTMLElement | null | undefined, text: string): void {
	const box = editor?.firstElementChild?.getBoundingClientRect();
	waiting = box?.width && !reducedMotion() ? { left: box.left, top: box.top, key: key(text), at: performance.now() } : null;
}

/** Swap in one frame: the app fades opacity changes by default. */
function show(bubble: HTMLElement, shown: boolean) {
	bubble.style.transition = 'none';
	bubble.style.opacity = shown ? '' : '0';
	if (shown) requestAnimationFrame(() => { if (!bubble.style.opacity) bubble.style.transition = ''; });
}

function land() {
	if (!flight) return;
	show(flight.bubble, true);
	flight.ghost?.remove();
	flight = null;
}

function take(row: HTMLElement, text: string | null) {
	if (text === null || (!waiting && !flight)) return;
	const bubble = row.querySelector<HTMLElement>('.bubble');
	// The row was replaced by its saved copy on the way: that one is the target now.
	if (flight && bubble && key(text) === flight.key) {
		show(bubble, false);
		flight.bubble = bubble;
		return;
	}
	const from = waiting;
	if (!from || !bubble || key(text) !== from.key) return;
	waiting = null;
	const view = row.closest<HTMLElement>('.chat-view');
	if (!view || performance.now() - from.at > TAKE_WITHIN_MS) return;
	land();
	show(bubble, false);
	const mine: NonNullable<typeof flight> = { key: from.key, ghost: null, bubble };
	flight = mine;
	// Mounting the row is this frame's work. Measure and copy in the next one, and
	// aim in the one after, once the transcript has settled its scroll.
	requestAnimationFrame(() => {
		if (flight !== mine) return;
		const start = lift(mine, view, from);
		if (!start) return land();
		requestAnimationFrame(() => void fly(mine, view, start));
	});
}

/** Put the copy where the words were typed; null when the bubble cannot fly. */
function lift(mine: NonNullable<typeof flight>, view: HTMLElement, from: { left: number; top: number }) {
	const size = mine.bubble.getBoundingClientRect();
	const frame = view.getBoundingClientRect();
	const inner = mine.bubble.querySelector('.bubble-text')?.getBoundingClientRect();
	if (!size.width || size.height > MAX_HEIGHT || !inner) return null;
	const start = `translate(${from.left - frame.left - (inner.left - size.left)}px, ${from.top - frame.top - (inner.top - size.top)}px)`;
	const ghost = mine.bubble.cloneNode(true) as HTMLElement;
	ghost.classList.add('send-ghost');
	ghost.setAttribute('aria-hidden', 'true');
	ghost.removeAttribute('title');
	Object.assign(ghost.style, {
		position: 'absolute', left: '0', top: '0', width: `${size.width}px`, zIndex: '45', opacity: '',
		pointerEvents: 'none', backgroundColor: 'var(--composer-bg)', borderColor: 'transparent', transform: start
	});
	view.append(ghost);
	mine.ghost = ghost;
	return start;
}

async function fly(mine: NonNullable<typeof flight>, view: HTMLElement, start: string) {
	const ghost = mine.ghost;
	if (flight !== mine || !ghost) return;
	const target = mine.bubble.isConnected ? mine.bubble.getBoundingClientRect() : null;
	const at = view.getBoundingClientRect();
	if (target?.width) {
		ghost.style.backgroundColor = ghost.style.borderColor = '';
		play(ghost, [{ backgroundColor: 'var(--composer-bg)', borderColor: 'transparent' }, {}], { spring: springs.quick });
		await settled(play(ghost, [
			{ transform: start },
			{ transform: `translate(${target.left - at.left}px, ${target.top - at.top}px)` }
		], { spring: springs.move, fill: 'both' }));
	}
	if (flight === mine) land();
}

/** On each transcript row; `text` is the message when a person sent it, else null. */
export function arrive(row: HTMLElement, text: string | null) {
	take(row, text);
	return {
		destroy() {
			const mine = flight;
			// Another chat is on screen now: the copy must not outlive its row.
			if (mine && row.contains(mine.bubble)) queueMicrotask(() => { if (flight === mine && !mine.bubble.isConnected) land(); });
		}
	};
}
