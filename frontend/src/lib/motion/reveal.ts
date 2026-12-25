import { flushSync } from 'svelte';
import { reducedMotion } from './spring';

/** Change the theme so it spreads out from the control that changed it. */
export function revealFrom(origin: Element | null | undefined, change: () => void): void {
	const spot = origin?.getBoundingClientRect();
	if (!spot?.width || typeof document.startViewTransition !== 'function' || reducedMotion()) {
		change();
		return;
	}
	const x = spot.left + spot.width / 2;
	const y = spot.top + spot.height / 2;
	const radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
	document.documentElement.dataset.reveal = '';
	const transition = document.startViewTransition(() => flushSync(change));
	transition.ready.then(() => {
		document.documentElement.animate(
			{ clipPath: [`circle(0 at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`] },
			{ duration: 560, easing: 'cubic-bezier(0.4, 0, 0.15, 1)', pseudoElement: '::view-transition-new(root)' }
		);
	}, () => {});
	const done = () => { delete document.documentElement.dataset.reveal; };
	transition.finished.then(done, done);
}
