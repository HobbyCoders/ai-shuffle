/**
 * The phone app's home: the chat list, full screen, under every chat and page.
 *
 * Home is a place in history like a chat (`home` in an entry's state) and the
 * lowest one: a pick, a page or New chat adds its entry over it, Back returns
 * to it, and Back on it leaves the app. `open` says what is on screen; the chat
 * (`layout.activeView`) stays as it was under it. The web UI has no home.
 */
import { platform } from '$lib/stores/platform.svelte';
import { currentEntryId, returnVisit } from './app-history.svelte';

/** This tab's record of the number of home's history entry. */
const HOME_KEY = 'app-history.home';

let open = $state(false);

export const phoneHome = {
	get open(): boolean {
		return open;
	},
	set open(value: boolean) {
		open = value && platform.isMobile;
	}
};

/** Home's entry is the one the browser stands on. */
export function noteHomeEntry(id: number | null): void {
	if (id === null) return;
	try {
		sessionStorage.setItem(HOME_KEY, String(id));
	} catch {
		// Storage blocked: going home rewrites the current entry instead.
	}
}

function homeEntry(): number | null {
	try {
		const id = Number(sessionStorage.getItem(HOME_KEY) ?? NaN);
		return Number.isFinite(id) ? id : null;
	} catch {
		return null;
	}
}

/** How many Back steps lead to home's entry; 0 when it is not under this one. */
export function stepsToHome(): number {
	const id = currentEntryId();
	const home = homeEntry();
	if (id === null || home === null) return 0;
	const steps = id - home;
	return steps > 0 && steps < history.length ? steps : 0;
}

/** The address names a chat or a Settings page. */
const linked = (search: string) => {
	const params = new URLSearchParams(search);
	return params.has('session') || params.has('settings');
};

/**
 * What the app opens on, before the first render: home, unless a link names a
 * chat or a Settings page, or the page was loaded again on something over home.
 */
export function openOnHome(search: string = window.location.search): boolean {
	phoneHome.open = !linked(search) && !(returnVisit() && stepsToHome() > 0);
	return phoneHome.open;
}
