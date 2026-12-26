import { growTo, play, settled } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * Approvals and questions opening out of the composer and going back into it.
 *
 * `promptSpot` reads the screen before the change and `movePrompt` plays it
 * after. The page is final by then: the closing card is a picture of itself,
 * and the transcript glides from where its rows were.
 */
export interface PromptSpot {
	/** The composer's box, or the approval card standing in for it. */
	face: DOMRect | null;
	card: { box: DOMRect; height: number; still: HTMLElement } | null;
	row: { el: Element; top: number } | null;
}

const CARD = '.approval-dock:not(.prompt-still), .question-tray-dock:not([hidden]):not(.prompt-still)';
const face = (el: Element) => el.querySelector('.approval-card, .question-tray') ?? el;
let leaving: HTMLElement | null = null;

const composerBox = (view: HTMLElement) => view.querySelector('.input-slot .chat-island')?.getBoundingClientRect() ?? null;

/** The lowest message on screen: it shows how far the transcript moved. */
function lastRow(view: HTMLElement): PromptSpot['row'] {
	const scroller = view.querySelector('.msg-scroll')?.getBoundingClientRect();
	if (!scroller) return null;
	const rows = view.querySelectorAll('.msg-virtualized');
	for (let i = rows.length - 1; i >= 0; i--) {
		const box = rows[i].getBoundingClientRect();
		if (box.top < scroller.bottom && box.bottom > scroller.top) return { el: rows[i], top: box.top };
	}
	return null;
}

export function promptSpot(view: HTMLElement): PromptSpot | null {
	if (reducedMotion() || typeof view.animate !== 'function') return null;
	const card = view.querySelector<HTMLElement>(CARD);
	const still = card?.cloneNode(true) as HTMLElement | undefined;
	return {
		face: composerBox(view),
		card: card && still ? { box: card.getBoundingClientRect(), height: face(card).getBoundingClientRect().height, still } : null,
		row: lastRow(view)
	};
}

const inset = (outer: DOMRect, inner: DOMRect, radius: string) =>
	`inset(${Math.max(0, inner.top - outer.top)}px ${Math.max(0, outer.right - inner.right)}px ${Math.max(0, outer.bottom - inner.bottom)}px ${Math.max(0, inner.left - outer.left)}px round ${radius})`;

/** `approved` closes the gap in the line above the card as it goes. */
export function movePrompt(view: HTMLElement, was: PromptSpot | null, approved = false): void {
	leaving?.remove();
	leaving = null;
	if (!was) return;
	const dock = view.querySelector<HTMLElement>(CARD);
	const composer = composerBox(view);
	if (dock) {
		const card = face(dock);
		const box = card.getBoundingClientRect();
		const radius = getComputedStyle(card).borderTopLeftRadius;
		if (was.card) {
			growTo(card as HTMLElement, was.card.height);
		} else if (was.face) {
			const inPlace = dock.classList.contains('approval-dock');
			play(card, [
				{ clipPath: inPlace ? inset(box, was.face, radius) : `inset(100% 0 0 0 round ${radius})`, transform: inPlace ? 'none' : 'translateY(24px)' },
				{ clipPath: `inset(-24px round ${radius})`, transform: 'none' }
			], { spring: springs.move });
			play(card.firstElementChild, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick });
			play(dock.querySelector('.state-line'), [{ transform: 'scaleX(0.4)', opacity: 0 }, { transform: 'none', opacity: 1 }], { spring: springs.move });
		}
	} else if (was.card && composer) {
		const { still, box } = was.card;
		const frame = view.getBoundingClientRect();
		still.classList.add('prompt-still');
		still.setAttribute('aria-hidden', 'true');
		still.inert = true;
		for (const el of still.querySelectorAll('[id], [name]')) { el.removeAttribute('id'); el.removeAttribute('name'); }
		Object.assign(still.style, {
			position: 'absolute', left: `${box.left - frame.left}px`, top: `${box.top - frame.top}px`,
			width: `${box.width}px`, height: `${box.height}px`, zIndex: '45', pointerEvents: 'none'
		});
		view.append(still);
		leaving = still;
		const card = face(still);
		const at = card.getBoundingClientRect();
		const radius = getComputedStyle(card).borderTopLeftRadius;
		const inPlace = still.classList.contains('approval-dock');
		const line = still.querySelector<HTMLElement>('.state-line');
		if (line && approved) { void line.offsetWidth; line.style.setProperty('--gap', '0'); }
		play(line, [{ opacity: 1, offset: 0 }, { opacity: 1, offset: 0.6 }, { opacity: 0, offset: 1 }], { spring: springs.move, fill: 'both' });
		play(card.firstElementChild, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' });
		void settled(play(card, [
			{ clipPath: `inset(0 round ${radius})`, opacity: 1, transform: 'none' },
			{ opacity: 1, offset: 0.35 },
			{ clipPath: inPlace ? inset(at, composer, radius) : `inset(100% 0 0 0 round ${radius})`, opacity: 0, transform: inPlace ? 'none' : 'translateY(24px)' }
		], { spring: springs.move, fill: 'both' })).then(() => { still.remove(); if (leaving === still) leaving = null; });
	}
	// The transcript settles its scroll as its pane is measured, before the paint;
	// this observer runs after its own.
	const scroller = view.querySelector('.msg-scroll');
	const { row } = was;
	if (!row || !scroller) return;
	const settledPane = new ResizeObserver(() => {
		settledPane.disconnect();
		const by = row.el.isConnected ? row.top - row.el.getBoundingClientRect().top : 0;
		if (Math.abs(by) > 1) play(view.querySelector('.chat-column'), [{ transform: `translateY(${by}px)` }, { transform: 'none' }], { spring: springs.move });
	});
	settledPane.observe(scroller);
}
