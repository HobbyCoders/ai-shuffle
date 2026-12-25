/**
 * How the phone composer's card moves (docs/specs/phone-chat-controls.md).
 *
 * The layout always takes its final size at once: the transcript never reflows
 * per frame and a tap always lands on the real button. What moves is paint
 * only. The card's surface is one layer taller than the card and clipped to it,
 * so its top edge travels by moving the clip, and the text travels with it.
 * What waits on the person (the prompt dock) sits right above the card and is
 * painted by that same surface: the card grows to hold it and shrinks back.
 */
import { flyText, play, settled, typeOf } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/** How far the surface reaches above the composer (`.composer-surface`): the room its edge has to travel. */
export const HEADROOM = 720;

/** What the card holds above the composer right now, or null. */
let prompt: HTMLElement | null = null;
const followers = new Set<(answered?: Node) => void>();
const announce = () => followers.forEach((follow) => follow());

/** Svelte action for the prompt the composer's card grows to hold. */
export function cardPrompt(node: HTMLElement): { destroy: () => void } {
	prompt = node;
	const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(announce);
	observer?.observe(node);
	return {
		destroy: () => {
			observer?.disconnect();
			if (prompt === node) prompt = null;
			const answered = node.cloneNode(true);
			// Once the node is out of the page, and still before the next paint.
			queueMicrotask(() => followers.forEach((follow) => follow(answered)));
		}
	};
}

const clip = (top: number, radius: string) => `inset(${top}px 0px 0px 0px round ${radius})`;

export interface CardParts {
	island: HTMLElement;
	/** The layer that paints the card, reaching HEADROOM above the island. */
	surface: HTMLElement;
	/** The text, moved along with the edge above it. */
	text: () => HTMLElement | null;
	/** How much of the island the card covers now: all of it, or a new chat's control row. */
	cardHeight: () => number;
}

/** Follow the card's size for as long as it is on screen. */
export function followCard({ island, surface, text, cardHeight }: CardParts): () => void {
	if (typeof ResizeObserver === 'undefined') return () => {};
	let total = 0;
	let shown = 0;
	let running: Animation | null = null;
	let textRunning: Animation | null = null;
	let promptRunning: Animation | null = null;
	let lineRunning: Animation | null = null;

	const follow = (answered?: Node) => {
		if (!island.isConnected) return;
		const lift = prompt?.isConnected ? prompt.offsetHeight : 0;
		const own = cardHeight();
		if (!own) return;
		const next = own + lift;
		surface.style.setProperty('--card-lift', `${lift}px`);
		// The first size, and a size read while hidden, is where it starts.
		const before = !shown ? 0 : running?.playState === 'running'
			? total - (parseFloat(getComputedStyle(surface).clipPath.slice('inset('.length)) || 0)
			: shown;
		total = island.offsetHeight + HEADROOM;
		shown = next;
		if (!before || Math.abs(before - next) < 1) return;
		running?.cancel();
		textRunning?.cancel();
		promptRunning?.cancel();
		lineRunning?.cancel();
		const radius = getComputedStyle(surface).getPropertyValue('--composer-radius').trim() || '0px';
		running = play(surface, [{ clipPath: clip(total - before, radius) }, { clipPath: clip(total - next, radius) }]);
		const travel = next - before;
		if (running && answered instanceof HTMLElement && !lift) leaveWith(surface, answered, island.offsetHeight);
		// The line above the card rides on its edge.
		if (lift) lineRunning = play(prompt?.previousElementSibling, [{ transform: `translateY(${travel}px)` }, { transform: 'none' }]);
		if (lift) {
			// The prompt shows only as far as the card has grown.
			if (travel > 0) promptRunning = play(prompt, [{ clipPath: `inset(${Math.min(lift, travel)}px 0px 0px 0px)` }, { clipPath: 'inset(0px)' }]);
			return;
		}
		// Only a step of a line or two: a sent or restored draft has its own way in.
		if (Math.abs(travel) > 80) return;
		textRunning = play(text(), [
			{ transform: `translateY(${travel}px)`, clipPath: `inset(0px 0px ${Math.max(0, travel)}px 0px)` },
			{ transform: 'none', clipPath: 'inset(0px)' }
		]);
	};
	const observer = new ResizeObserver(() => follow());
	observer.observe(island);
	followers.add(follow);
	return () => {
		observer.disconnect();
		followers.delete(follow);
		running?.cancel();
		textRunning?.cancel();
		promptRunning?.cancel();
		lineRunning?.cancel();
	};
}

/** What was answered fades while the edge closes over it. It is a picture: the real one is gone. */
function leaveWith(surface: HTMLElement, picture: HTMLElement, bottom: number): void {
	picture.setAttribute('aria-hidden', 'true');
	picture.removeAttribute('aria-label');
	picture.inert = true;
	for (const marked of [picture, ...picture.querySelectorAll('[id]')]) marked.removeAttribute('id');
	Object.assign(picture.style, { position: 'absolute', left: '0', right: '0', bottom: `${bottom}px` });
	surface.append(picture);
	const fade = play(picture, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' });
	void settled(fade).then(() => picture.remove());
}

/**
 * The circle turns from Talk to Send to Stop: its fill stays, the sign on it
 * turns over. Called with the sign that was there, before the row changed.
 */
export function turnSign(button: HTMLElement | null, was: SVGElement | null): void {
	const now = button?.querySelector('svg');
	if (!button || !now || !was || reducedMotion()) return;
	was.setAttribute('aria-hidden', 'true');
	Object.assign(was.style, { position: 'absolute', inset: '0', margin: 'auto', pointerEvents: 'none' });
	button.append(was);
	play(now, [{ transform: 'scale(0.3) rotate(-70deg)', opacity: 0 }, { transform: 'none', opacity: 1 }], { spring: springs.bouncy });
	void settled(play(was, [{ transform: 'none', opacity: 1 }, { transform: 'scale(0.3) rotate(70deg)', opacity: 0 }], { spring: springs.quick, fill: 'both' }))
		.then(() => was.remove());
}

/** How long a new chat's first bubble may take to appear before its text just stays put. */
const BUBBLE_WAIT_MS = 900;

/**
 * A new chat's first send: the words leave the page they were written on and
 * land in their bubble, and the line under them settles onto the composer.
 * Call it before the editor is cleared.
 */
export async function flyFirstMessage(editor: HTMLElement, line: HTMLElement | null, card: () => HTMLElement | null): Promise<void> {
	if (reducedMotion() || typeof editor.animate !== 'function') return;
	const from = editor.getBoundingClientRect();
	const written = line?.getBoundingClientRect();
	const style = getComputedStyle(editor);
	const words = document.createElement('div');
	words.textContent = editor.innerText.trimEnd();
	words.setAttribute('aria-hidden', 'true');
	Object.assign(words.style, {
		position: 'fixed', left: `${from.left}px`, top: `${from.top}px`, width: `${from.width}px`, zIndex: '400', pointerEvents: 'none',
		...typeOf(style), color: style.color, whiteSpace: 'pre-wrap', overflowWrap: 'break-word'
	});
	document.body.append(words);
	try {
		const bubble = await firstBubble();
		if (!bubble) return;
		if (written) settleLine(written, card()?.getBoundingClientRect());
		const flight = flyText(words, () => bubble, { spring: springs.soft });
		words.style.visibility = 'hidden';
		await flight;
	} finally {
		words.remove();
	}
}

async function firstBubble(): Promise<HTMLElement | null> {
	const until = performance.now() + BUBBLE_WAIT_MS;
	while (performance.now() < until) {
		const found = document.querySelector<HTMLElement>('.chat-column .userrow .bubble-text');
		if (found) return found;
		await new Promise((done) => requestAnimationFrame(done));
	}
	return null;
}

function settleLine(from: DOMRect, card: DOMRect | undefined): void {
	if (!card) return;
	const line = document.createElement('div');
	line.setAttribute('aria-hidden', 'true');
	const top = from.top + from.height / 2;
	Object.assign(line.style, {
		position: 'fixed', left: `${from.left}px`, top: `${top}px`, width: `${from.width}px`, height: '1.8px', borderRadius: '1px',
		background: 'var(--muted-foreground)', zIndex: '399', pointerEvents: 'none'
	});
	document.body.append(line);
	void settled(play(line, [
		{ transform: 'none', opacity: 1 },
		{ transform: `translateY(${card.top - top}px)`, opacity: 0.9, offset: 0.8 },
		{ transform: `translateY(${card.top - top}px) scaleX(0.9)`, opacity: 0 }
	], { spring: springs.soft, fill: 'both' })).then(() => line.remove());
}
