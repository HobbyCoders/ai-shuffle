/**
 * One motion language for the phone and the desktop.
 *
 * Things move from where they were to where they are. A person's action starts
 * the movement; nothing animates just because it scrolled into view. With
 * reduced motion everything lands at once.
 */

export interface Spring {
	/** Milliseconds until it rests. */
	duration: number;
	/** A CSS easing (`linear(...)`), usable in WAAPI and in a transition. */
	easing: string;
}

/** `ms` is how long it feels, `bounce` 0 (none) to 0.4. */
export function spring(ms: number, bounce = 0): Spring {
	const w = (2 * Math.PI) / ms;
	const z = 1 - bounce;
	const duration = (z >= 1 ? 8.5 : 7) / (z * w);
	const damped = w * Math.sqrt(Math.max(0, 1 - z * z));
	const points: number[] = [];
	for (let i = 0; i <= 32; i++) {
		const t = (i / 32) * duration;
		const x = z >= 1
			? 1 - Math.exp(-w * t) * (1 + w * t)
			: 1 - Math.exp(-z * w * t) * (Math.cos(damped * t) + ((z * w) / damped) * Math.sin(damped * t));
		points.push(i === 32 ? 1 : Number(x.toFixed(4)));
	}
	return { duration, easing: `linear(${points.join(',')})` };
}

export const springs = {
	/** Small answers: a label, a tick, a highlight. */
	quick: spring(240),
	/** The default: a row, a sheet, a bar changing size. */
	move: spring(420, 0.1),
	/** Large or long travel: text flying into a chat. */
	soft: spring(560, 0.04),
	/** A knob let go, a badge landing. */
	bouncy: spring(460, 0.28)
} as const;

export function reducedMotion(): boolean {
	return typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches;
}
