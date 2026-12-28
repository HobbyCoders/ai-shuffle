import { flyFrom, play, settled } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * The Git pill and its panel are one thing in two sizes. The panel is already
 * in place when this runs; it is drawn through a window that opens from the
 * pill (or closes back to it), wherever a movement before it had got to. While
 * it moves, the parent (`.growing`) casts the shadow, so that keeps the shape too.
 */
const OPEN = 'inset(0px 0px 0px 0px round 20px)';
let leaving: { still: HTMLElement; end: () => void } | null = null;

function pillWindow(panel: HTMLElement, pill: Element): string {
	const p = pill.getBoundingClientRect(), box = panel.getBoundingClientRect();
	const top = p.top - box.top, right = box.right - p.right;
	// Measured from the corner they share: opening it reads Git again, and what
	// that brings may change the panel's height on the way.
	return `inset(${top}px ${right}px calc(100% - ${top + p.height}px) calc(100% - ${right + p.width}px) round ${p.height / 2}px)`;
}
const drawn = (el: HTMLElement) => {
	const clip = getComputedStyle(el).clipPath;
	return clip && clip !== 'none' ? clip : null;
};

/**
 * What the pill says, on a copy that lies over the panel while one becomes the
 * other: its words fade as the panel's come, so there is never an empty surface.
 */
function pillFace(pill: HTMLElement, host: HTMLElement): HTMLElement {
	const face = pill.cloneNode(true) as HTMLElement;
	const p = pill.getBoundingClientRect(), h = host.getBoundingClientRect();
	for (const name of [...face.getAttributeNames()]) if (name !== 'class') face.removeAttribute(name);
	face.inert = true;
	face.setAttribute('aria-hidden', 'true');
	face.classList.remove('open');
	// Words that just changed roll in; the copy has them already.
	for (const word of face.querySelectorAll('[data-was]')) { word.classList.remove('moved'); word.removeAttribute('data-was'); }
	face.classList.add('face');
	Object.assign(face.style, { top: `${p.top - h.top}px`, left: `${p.left - h.left}px`, width: `${p.width}px` });
	host.append(face);
	return face;
}

export function growPanel(panel: HTMLElement, pill: HTMLElement, numbers: HTMLElement | null): void {
	const from = (leaving && drawn(leaving.still)) ?? pillWindow(panel, pill);
	const host = panel.parentElement;
	leaving?.end();
	const animation = play(panel, [{ clipPath: from }, { clipPath: OPEN }], { spring: springs.move });
	const small = pill.querySelector<HTMLElement>('.stat-line');
	const flying = small && numbers;
	if (animation && host) {
		host.classList.add('growing');
		const face = pillFace(pill, host);
		void settled(play(face, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' })).then(() => face.remove());
		// The changed lines do not fade: they are the panel's own, on their way,
		// and what stood beside them goes along instead of being crossed.
		if (flying) {
			face.querySelector<HTMLElement>('.stat-line')!.style.visibility = 'hidden';
			const s = small.getBoundingClientRect(), n = numbers.getBoundingClientRect();
			play(face, [{ transform: 'none' }, { transform: `translate(${n.left - s.left}px, ${n.top - s.top}px)` }], { spring: springs.move, fill: 'both' });
		}
		void settled(animation).then(() => { if (!leaving) host.classList.remove('growing'); });
	}
	for (const el of panel.children) {
		if (flying && el.contains(numbers)) continue;
		play(el, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick });
	}
	if (flying) flyFrom(numbers, small.getBoundingClientRect(), { spring: springs.move, scale: parseFloat(getComputedStyle(small).fontSize) / parseFloat(getComputedStyle(numbers).fontSize) });
}

/** Read while the panel is still there; the returned call runs once it is gone. */
export function shrinkPanel(panel: HTMLElement, pill: HTMLElement): (() => void) | null {
	if (reducedMotion() || typeof panel.animate !== 'function') return null;
	const host = panel.parentElement;
	const from = drawn(panel) ?? OPEN;
	const to = pillWindow(panel, pill);
	const scrolled = panel.scrollTop;
	const still = panel.cloneNode(true) as HTMLElement;
	still.inert = true;
	still.setAttribute('aria-hidden', 'true');
	for (const name of ['role', 'aria-label', 'tabindex']) still.removeAttribute(name);
	for (const el of still.querySelectorAll('[id]')) el.removeAttribute('id');
	still.classList.add('leaving');
	return () => {
		if (!host?.isConnected) return;
		leaving?.end();
		host.append(still);
		still.scrollTop = scrolled;
		// The pill waits, unseen but there for the focus, until it is all that is left.
		const face = pillFace(pill, host);
		host.classList.add('growing', 'closing');
		const animation = play(still, [{ clipPath: from }, { clipPath: to }], { spring: springs.move, fill: 'both' });
		for (const el of still.children) play(el, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' });
		play(face, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick, fill: 'both' });
		const mine = leaving = {
			still,
			end() {
				still.remove();
				face.remove();
				if (leaving !== mine) return;
				leaving = null;
				host.classList.remove('growing', 'closing');
			}
		};
		void settled(animation).then(() => mine.end());
	};
}
