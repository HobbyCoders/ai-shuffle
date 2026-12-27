/**
 * How this window shows the composer.
 *
 * Every window has the same composer, the same code rather than a look-alike:
 * the line, the box, the tools and the lists. `active` says that it is a phone's:
 * the phone app, or a web window at phone width. Its lists are sheets there,
 * and float next to what opened them on a wider window.
 */
import { platform } from '$lib/stores/platform.svelte';

/** Width at or below which a web window takes the phone's layout. */
export const PHONE_LAYOUT_QUERY = '(max-width: 480px)';

const media = typeof window !== 'undefined' && typeof window.matchMedia === 'function' ? window.matchMedia(PHONE_LAYOUT_QUERY) : null;

let narrow = $state(media?.matches ?? false);
media?.addEventListener?.('change', (event) => { narrow = event.matches; });

export const phoneLayout = {
	/** True when this window has the phone's layout. */
	get active(): boolean {
		return platform.isMobile || narrow;
	}
};
