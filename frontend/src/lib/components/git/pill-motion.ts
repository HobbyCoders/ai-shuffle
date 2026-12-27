import { flyFrom, play, settled } from '$lib/motion/move';
import { reducedMotion, springs } from '$lib/motion/spring';

/**
 * The Git pill and its panel are one thing in two sizes. The panel is already
 * in place when this runs; it is drawn through a window that opens from the
 * pill (or closes back to it), wherever a movement before it had got to. While
 * it moves, the parent (`.growing`) casts the shadow, so that keeps the shape too.
 */
const OPEN = 'inset(0px 0px 0px 0px round 20px)';
let leaving: { still: HTMLElement; animation: Animation | null } | null = null;

function pillWindow(panel: HTMLElement, pill: Element): string {
	const p = pill.getBoundingClientRect(), box = panel.getBoundingClientRect();
	return `inset(${p.top - box.top}px ${box.right - p.right}px ${box.bottom - p.bottom}px ${p.left - box.left}px round ${p.height / 2}px)`;
}
const drawn = (el: HTMLElement) => {
	const clip = getComputedStyle(el).clipPath;
	return clip && clip !== 'none' ? clip : null;
};

export function growPanel(panel: HTMLElement, pill: HTMLElement, numbers: HTMLElement | null): void {
	const from = (leaving && drawn(leaving.still)) ?? pillWindow(panel, pill);
	leaving?.still.remove();
	leaving = null;
	const host = panel.parentElement;
	const animation = play(panel, [{ clipPath: from }, { clipPath: OPEN }], { spring: springs.move });
	if (animation && host) {
		host.classList.add('growing');
		void settled(animation).then(() => { if (!leaving) host.classList.remove('growing'); });
	}
	const small = pill.querySelector('.stat-line');
	for (const el of panel.children) {
		if (small && numbers && el.contains(numbers)) continue;
		play(el, [{ opacity: 0 }, { opacity: 1 }], { spring: springs.quick, delay: 50 });
	}
	if (small && numbers) flyFrom(numbers, small.getBoundingClientRect(), { spring: springs.move, scale: parseFloat(getComputedStyle(small).fontSize) / parseFloat(getComputedStyle(numbers).fontSize) });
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
		leaving?.still.remove();
		host.append(still);
		still.scrollTop = scrolled;
		const animation = play(still, [{ clipPath: from }, { clipPath: to }], { spring: springs.move, fill: 'both' });
		for (const el of still.children) play(el, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, fill: 'both' });
		// What it closes into is under it: the last of it fades to show that.
		play(still, [{ opacity: 1 }, { opacity: 0 }], { spring: springs.quick, delay: 160, fill: 'both' });
		const mine = leaving = { still, animation };
		host.classList.add('growing');
		void settled(animation).then(() => {
			still.remove();
			if (leaving !== mine) return;
			leaving = null;
			host.classList.remove('growing');
		});
	};
}
