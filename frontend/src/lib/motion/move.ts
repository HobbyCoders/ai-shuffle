import { reducedMotion, springs, type Spring } from './spring';

/** Where something is, in viewport pixels. A DOMRect fits. */
export interface Spot {
	left: number;
	top: number;
	width: number;
	height: number;
}

export interface PlayOptions {
	spring?: Spring;
	delay?: number;
	fill?: FillMode;
	/** flyText: what the source says where the page draws it itself (a placeholder). */
	text?: string;
}

const FALLBACK_EASING = 'cubic-bezier(0.2, 0.9, 0.25, 1)';

/**
 * Animate with a spring. Returns null when nothing moves: reduced motion, no
 * WAAPI (tests), or the element is gone. Never leaves styles behind.
 */
export function play(el: Element | null | undefined, frames: Keyframe[], options: PlayOptions = {}): Animation | null {
	if (!el?.isConnected || typeof el.animate !== 'function' || reducedMotion()) return null;
	const { spring = springs.move, delay = 0, fill = 'backwards' } = options;
	const timing: KeyframeAnimationOptions = { duration: spring.duration, delay, fill, easing: spring.easing };
	try {
		return el.animate(frames, timing);
	} catch {
		// A WebView from before linear() easing.
		return el.animate(frames, { ...timing, duration: Math.min(spring.duration, 420), easing: FALLBACK_EASING });
	}
}

/** Resolves when the animation ends or is cancelled; at once for null. */
export function settled(animation: Animation | null): Promise<void> {
	return animation ? animation.finished.then(() => {}, () => {}) : Promise.resolve();
}

/** Move an element to where it is now from where something else was. */
export function flyFrom(el: HTMLElement | null | undefined, from: Spot, options: PlayOptions & { scale?: number } = {}): Animation | null {
	if (!el) return null;
	const to = el.getBoundingClientRect();
	if (!to.width || !from.width) return null;
	const { scale = 1, ...rest } = options;
	return play(el, [
		{ transformOrigin: '0 0', transform: `translate(${from.left - to.left}px, ${from.top - to.top}px) scale(${scale})` },
		{ transformOrigin: '0 0', transform: 'none' }
	], { spring: springs.soft, ...rest });
}

/** How text is set. Not `font`: a browser reads that back empty once the page sets font features. */
export function typeOf(style: CSSStyleDeclaration) {
	const { fontFamily, fontSize, fontWeight, fontStyle, fontFeatureSettings, letterSpacing, lineHeight } = style;
	return { fontFamily, fontSize, fontWeight, fontStyle, fontFeatureSettings, letterSpacing, lineHeight };
}

/**
 * Fly a copy of some text from one place to another over a view change, then
 * show the real target. The copy sits on <body>, so the screens under it can
 * swap freely. `target` is asked for on the next frame, after the new view is
 * in the DOM; when it answers null the copy just goes away.
 */
export async function flyText(source: HTMLElement, target: () => HTMLElement | null, options: PlayOptions = {}): Promise<void> {
	if (reducedMotion() || typeof source.animate !== 'function') return;
	const from = source.getBoundingClientRect();
	if (!from.width) return;
	const style = getComputedStyle(source);
	const ghost = document.createElement('div');
	ghost.textContent = options.text ?? source.textContent;
	ghost.setAttribute('aria-hidden', 'true');
	Object.assign(ghost.style, {
		position: 'fixed', left: `${from.left}px`, top: `${from.top}px`, width: `${Math.ceil(from.width) + 1}px`, zIndex: '400',
		...typeOf(style), color: style.color,
		whiteSpace: style.whiteSpace, overflow: 'hidden', textOverflow: 'ellipsis', pointerEvents: 'none', transformOrigin: '0 0'
	});
	document.body.append(ghost);
	try {
		await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
		const to = target();
		if (!to) return;
		const spot = to.getBoundingClientRect();
		const scale = parseFloat(getComputedStyle(to).fontSize) / parseFloat(style.fontSize) || 1;
		// An animation, not a style: two flights to one target cannot leave it hidden.
		const veil = to.animate([{ opacity: 0 }, { opacity: 0 }], { duration: 10_000 });
		await settled(play(ghost, [
			{ transform: 'none' },
			{ transform: `translate(${spot.left - from.left}px, ${spot.top - from.top}px) scale(${scale})` }
		], { spring: springs.move, fill: 'both', ...options }));
		veil.cancel();
	} finally {
		ghost.remove();
	}
}

/** Change an element's height with a spring instead of a jump. */
export function growTo(el: HTMLElement | null | undefined, before: number, options: PlayOptions = {}): Animation | null {
	if (!el) return null;
	const after = el.offsetHeight;
	if (Math.abs(before - after) < 1) return null;
	return play(el, [{ height: `${before}px` }, { height: `${after}px` }], options);
}
