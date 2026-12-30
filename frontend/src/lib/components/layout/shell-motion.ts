import { play, settled } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * The card's left edge moving over the chat list when the list opens or closes.
 *
 * The layout is already final when this runs: the transcript has reflowed once.
 * Only paint moves here. A `skin` (the card's surface and hairline) travels
 * behind the card, the card is clipped to it, and the content glides from where
 * it was: the top bar's left end with the edge, the centred column by half.
 */
interface Slide { skin: HTMLElement; animations: (Animation | null)[] }
let current: Slide | null = null;

const cardOf = (body: HTMLElement) => body.querySelector<HTMLElement>(':scope > .main-panel');

/** The text is left-aligned, so its left edge is what must not jump. */
function columnLeft(within: HTMLElement): number {
	const surface = within.querySelector('.main-surface');
	const column = surface?.querySelector('.chat-row .chat-input-container');
	if (column) return column.getBoundingClientRect().left;
	const box = surface?.getBoundingClientRect();
	return box ? box.left + box.width / 2 : 0;
}

/** The chat, sliding `x` px to its place. Between whole pixels its last column can show what
 *  lies past the layer's edge, a thin line down the window: that column is cut on the way. */
const slideChat = (surface: Element | null, x: number) => play(surface, [
	{ transform: `translateX(${x}px)`, clipPath: 'inset(0 1px)' },
	{ transform: 'none', clipPath: 'inset(0 1px)' }
], { spring: springs.move });

/** Where the card's left edge and the chat column are drawn now, a running slide included, and the card's corners. */
export interface CardSpot { edge: number; column: number; radius: string }
export function cardSpot(body: HTMLElement | undefined): CardSpot | null {
	const at = current?.skin.isConnected ? current.skin : body && cardOf(body);
	return at && body ? { edge: at.getBoundingClientRect().left, column: columnLeft(body), radius: getComputedStyle(at).borderRadius } : null;
}

function stop() {
	const slide = current;
	current = null;
	if (!slide) return;
	for (const animation of slide.animations) animation?.cancel();
	slide.skin.parentElement?.classList.remove('card-sliding');
	slide.skin.remove();
}

/** Slide the edge from `was` to where the layout put it. Resolves when it rests, or at once. */
export async function slideCard(body: HTMLElement, was: CardSpot | null): Promise<void> {
	stop();
	const card = cardOf(body);
	if (!card || !was || reducedMotion() || typeof card.animate !== 'function') return;
	const to = card.getBoundingClientRect();
	const from = was.edge;
	const by = from - to.left;
	if (Math.abs(by) < 2 || !to.width) return;
	const frame = body.getBoundingClientRect();
	const radius = getComputedStyle(card).borderRadius;

	const skin = document.createElement('div');
	skin.className = 'card-skin';
	skin.classList.toggle('ruled', !!card.querySelector(':scope > .topbar:not(.no-rule)'));
	skin.setAttribute('aria-hidden', 'true');
	Object.assign(skin.style, {
		left: `${to.left - frame.left}px`, right: `${frame.right - to.right}px`,
		top: `${to.top - frame.top}px`, bottom: `${frame.bottom - to.bottom}px`
	});
	body.append(skin);
	body.classList.add('card-sliding');

	const glide = (el: Element | null | undefined, x: number) => play(el, [{ transform: `translateX(${x}px)` }, { transform: 'none' }], { spring: springs.move });
	const list = body.querySelector(':scope > .sidebar-slot .panel-plane');
	const slide: Slide = {
		skin,
		animations: [
			play(skin, [{ left: `${from - frame.left}px`, borderRadius: was.radius }, { left: `${to.left - frame.left}px`, borderRadius: radius }], { spring: springs.move }),
			play(card, [{ clipPath: `inset(0 0 0 ${by}px round ${was.radius})` }, { clipPath: `inset(0 0 0 0 round ${radius})` }], { spring: springs.move }),
			slideChat(body.querySelector('.main-surface'), was.column - columnLeft(body)),
			...[...body.querySelectorAll('.main-panel > .topbar > :not(.tb-right)')].map((el) => glide(el, by)),
			// The list goes under the card a little slower than the edge that covers it.
			play(list, by > 0
				? [{ transform: 'none' }, { transform: `translateX(${-by / 4}px)` }]
				: [{ transform: `translateX(${by / 4}px)` }, { transform: 'none' }], { spring: springs.move })
		]
	};
	current = slide;
	await settled(slide.animations[0]);
	if (current === slide) stop();
}

/** Where the chat column and the side panel's edge are drawn now, and what the panel looks like. */
export interface PanelSpot { column: number; edge: number; still: HTMLElement | null }
let panelSlide: { animations: (Animation | null)[]; still: HTMLElement | null } | null = null;

const PANEL = ':scope > .side-panel:not(.panel-still)';
/** A picture of the panel to slide away: the panel itself is gone at once, its streams with it. */
function stillOf(panel: HTMLElement): HTMLElement {
	const still = panel.cloneNode(panel.getElementsByTagName('*').length < 3000) as HTMLElement;
	still.classList.add('panel-still');
	still.inert = true;
	still.setAttribute('aria-hidden', 'true');
	for (const name of ['aria-label', 'data-ui-mount']) still.removeAttribute(name);
	for (const el of still.querySelectorAll('[id]')) el.removeAttribute('id');
	for (const frame of still.querySelectorAll('iframe, video')) frame.remove();
	const from = panel.querySelectorAll('canvas');
	still.querySelectorAll('canvas').forEach((canvas, i) => {
		try { canvas.getContext('2d')?.drawImage(from[i], 0, 0); } catch { /* an empty or tainted canvas stays blank */ }
	});
	Object.assign(still.style, { position: 'absolute', inset: '0 0 0 auto', width: `${panel.offsetWidth}px`, maxWidth: 'none' });
	return still;
}

/** Read before the panel opens or closes. */
export function panelSpot(content: HTMLElement): PanelSpot {
	const panel = content.querySelector<HTMLElement>(PANEL);
	const drawn = panel ?? panelSlide?.still;
	return {
		column: columnLeft(content),
		edge: drawn?.isConnected ? drawn.getBoundingClientRect().left : content.getBoundingClientRect().right,
		still: panel && !reducedMotion() && typeof panel.animate === 'function' ? stillOf(panel) : null
	};
}

/** Slide the panel's edge and the chat beside it from `was`; null just clears a running slide. */
export function slidePanel(content: HTMLElement, was: PanelSpot | null): void {
	for (const animation of panelSlide?.animations ?? []) animation?.cancel();
	panelSlide?.still?.remove();
	panelSlide = null;
	const surface = content.querySelector<HTMLElement>(':scope > .main-surface');
	if (!was || !surface || reducedMotion()) return;
	const still = was.still;
	if (still) content.append(still);
	const panel = still ?? content.querySelector<HTMLElement>(PANEL);
	if (!panel) return;
	const box = panel.getBoundingClientRect();
	const move = play(panel, [{ transform: `translateX(${was.edge - box.left}px)` }, { transform: `translateX(${still ? box.width : 0}px)` }], { spring: springs.move, fill: still ? 'both' : 'backwards' });
	const slide = {
		still,
		animations: [move,
			// The Git pill floats at the chat's right end, so it goes with this edge.
			play(content.querySelector(':scope > .chat-corner'), [{ transform: `translateX(${was.edge - (still ? content.getBoundingClientRect().right : box.left)}px)` }, { transform: 'none' }], { spring: springs.move }),
			slideChat(surface, was.column - columnLeft(content))]
	};
	panelSlide = slide;
	void settled(move).then(() => { if (panelSlide === slide) panelSlide = null; still?.remove(); });
}
