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
	/** flyText: up first, then sideways, for a title that has text under it. */
	rise?: boolean;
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

interface TextPlace {
	/** Where its first line starts, and the middle of that line. */
	left: number;
	mid: number;
	/** The right edge its words may reach. */
	right: number;
	oneLine: boolean;
	/** Cut short with an ellipsis. */
	cut: boolean;
	style: CSSStyleDeclaration;
}

const lineOf = (style: CSSStyleDeclaration) => parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.2;

/** Where an element draws its text: the words themselves, whatever box and line height they stand in. */
function textPlace(el: HTMLElement): TextPlace {
	const words = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
	let node = words.nextNode() as Text | null;
	while (node && !node.data.trim()) node = words.nextNode() as Text | null;
	const parent = node?.parentElement;
	if (node && parent) {
		const range = document.createRange();
		range.selectNodeContents(node);
		const lines = [...(range.getClientRects?.() ?? [])];
		if (lines[0]?.width) {
			return {
				left: lines[0].left, mid: (lines[0].top + lines[0].bottom) / 2, right: parent.getBoundingClientRect().right,
				oneLine: lines.every((line) => Math.abs(line.top - lines[0].top) < 2),
				cut: parent.scrollWidth > parent.clientWidth + 1 && getComputedStyle(parent).textOverflow === 'ellipsis',
				style: getComputedStyle(parent)
			};
		}
	}
	// Drawn by the page itself: the value of a field, or an empty editor's placeholder.
	const host = el.querySelector<HTMLElement>('.is-editor-empty') ?? el;
	const placeholder = getComputedStyle(host, '::before');
	const style = placeholder.content && !['none', 'normal'].includes(placeholder.content) ? placeholder : getComputedStyle(host);
	const inset = getComputedStyle(host);
	const box = host.getBoundingClientRect();
	const line = lineOf(style);
	const top = box.top + (parseFloat(inset.borderTopWidth) || 0) + (parseFloat(inset.paddingTop) || 0);
	return {
		left: box.left + (parseFloat(inset.borderLeftWidth) || 0) + (parseFloat(inset.paddingLeft) || 0),
		mid: host instanceof HTMLInputElement ? box.top + box.height / 2 : top + line / 2,
		right: box.right, oneLine: host instanceof HTMLInputElement || box.height < line * 1.9, cut: false, style
	};
}

/**
 * Fly a copy of some text from one place to another over a view change, then
 * show the real target. The copy sits on <body>, so the screens under it can
 * swap freely. `target` is asked for once the new view is in the DOM; when it
 * answers null the copy just goes away.
 *
 * One line turns into the other on its way: size, weight, spacing and colour.
 * It is set in the target's own type and only starts out scaled, so its last
 * frame is the target. What starts on several lines keeps its own type.
 */
export async function flyText(source: HTMLElement, target: () => HTMLElement | null, options: PlayOptions = {}): Promise<void> {
	if (reducedMotion() || typeof source.animate !== 'function') return;
	if (!source.getBoundingClientRect().width) return;
	const { text, rise = false, ...timing } = options;
	const from = textPlace(source);
	// Live styles change with the page: what is needed later is read now.
	const was = { ...typeOf(from.style), color: from.style.color };
	const line = lineOf(from.style);
	const ghost = document.createElement('div');
	ghost.textContent = text ?? (source.textContent ?? '').trim();
	ghost.setAttribute('aria-hidden', 'true');
	Object.assign(ghost.style, {
		position: 'fixed', left: `${from.left}px`, top: `${from.mid - line / 2}px`, width: `${Math.ceil(from.right - from.left) + 1}px`, zIndex: '400',
		...was, lineHeight: `${line}px`,
		whiteSpace: from.oneLine ? 'nowrap' : from.style.whiteSpace, overflow: 'hidden', textOverflow: 'ellipsis', pointerEvents: 'none', transformOrigin: '0 0'
	});
	document.body.append(ghost);
	const frame = () => new Promise((done) => requestAnimationFrame(done));
	// An animation, not a style: two flights to one target cannot leave it hidden.
	const hide = (el: HTMLElement | null) => el?.animate([{ opacity: 0 }, { opacity: 0 }], { duration: 10_000 });
	let veil: Animation | undefined;
	try {
		await frame();
		const first = target();
		veil = hide(first);
		await frame();
		const to = target();
		if (!to) return;
		if (to !== first) {
			veil?.cancel();
			veil = hide(to);
		}
		const spot = textPlace(to);
		const scale = parseFloat(was.fontSize) / parseFloat(spot.style.fontSize) || 1;
		const x = from.left - spot.left;
		const y = from.mid - spot.mid;
		const rides = { spring: springs.move, fill: 'both' as const, ...timing };
		if (!from.oneLine) {
			await settled(play(ghost, [
				{ transform: 'none' },
				{ transform: `translate(${-x}px, ${spot.mid - line / scale / 2 - (from.mid - line / 2)}px) scale(${1 / scale})` }
			], rides));
			return;
		}
		const height = lineOf(spot.style);
		const type = typeOf(spot.style);
		Object.assign(ghost.style, type, { left: `${spot.left}px`, top: `${spot.mid - height / 2}px`, width: 'max-content', lineHeight: `${height}px`, color: spot.style.color, overflow: 'visible', transformOrigin: `0 ${height / 2}px` });
		// More lines than it had: wrapped as they will be, they open under the first.
		if (!spot.oneLine) {
			Object.assign(ghost.style, { width: `${spot.right - spot.left}px`, whiteSpace: spot.style.whiteSpace, overflowWrap: spot.style.overflowWrap, overflowX: 'visible', overflowY: 'clip' });
			ghost.style.setProperty('text-wrap', spot.style.getPropertyValue('text-wrap'));
			play(ghost, [{ height: `${height}px` }, { height: `${ghost.offsetHeight}px` }], rides);
		}
		// Half a pixel of rounding is a visible step on landing.
		ghost.style.top = `${spot.mid * 2 - height / 2 - textPlace(ghost).mid}px`;
		// The ellipsis opens or closes on the way.
		if (spot.oneLine && (from.cut || spot.cut)) {
			const whole = ghost.getBoundingClientRect().width + 1;
			const widths = [from.cut ? (from.right - from.left) / scale : whole, spot.cut ? spot.right - spot.left : whole];
			Object.assign(ghost.style, { overflowX: 'clip', overflowY: 'visible', width: `${widths[1]}px` });
			play(ghost, [{ width: `${widths[0]}px` }, { width: `${widths[1]}px` }], rides);
		}
		const spacing = (parseFloat(was.letterSpacing) || 0) / scale;
		play(ghost, [{ color: was.color }, { color: spot.style.color }], rides);
		// Other widths would wrap other words.
		if (spot.oneLine) play(ghost, [
			{ fontWeight: was.fontWeight, letterSpacing: `${spacing}px` },
			{ fontWeight: type.fontWeight, letterSpacing: `${parseFloat(type.letterSpacing) || 0}px` }
		], rides);
		if (rise) {
			// Up first, then over: past what stands under its new place.
			play(ghost, [{ transform: `translateY(${y}px) scale(${scale})` }, { transform: 'none' }], { ...rides, spring: springs.quick });
			await settled(play(ghost, [{ translate: `${x}px 0` }, { translate: '0 0' }], rides));
		} else {
			await settled(play(ghost, [{ transform: `translate(${x}px, ${y}px) scale(${scale})` }, { transform: 'none' }], rides));
		}
	} finally {
		veil?.cancel();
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
