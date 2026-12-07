/**
 * A `/?session=<id>` deep link that boot has read but not opened yet.
 *
 * The app opens a deep-linked session only after init and the first data
 * loads, because the session row decides its lane and worktree. Until then the
 * active session is unbound, and the chat surface read that as a New Chat:
 * the "Let's build" hero flashed before the linked chat replaced it. While a
 * link is pending, the chat surface shows its loading state instead.
 */
import { writable } from 'svelte/store';

/** The session id a deep link is about to open, or null. */
export const pendingDeepLink = writable<string | null>(null);

/** Read the link from a URL search string, without consuming it. */
export function deepLinkSessionId(search: string): string | null {
	const id = new URLSearchParams(search).get('session');
	return id ? id : null;
}

/**
 * A Settings link (`/?settings=<page>`) that boot has read but not opened yet.
 * Settings opens only once boot has settled the page (`openSettingsAddress`);
 * until then the main panel shows no chat surface, so the New Chat screen
 * never flashes before Settings replaces it. Navigating during boot drops it.
 */
export const pendingSettingsLink = writable(false);

let bootNavigationClaim: (() => void) | null = null;
/** Whether the registered boot still owes the Settings page its address named. */
let bootOwesSettings = false;

/**
 * Boot registers how the reader's own navigation claims it, and releases it
 * once boot has settled the page. `owesSettings`: the address the app loaded
 * on names a Settings page boot will open.
 */
export function registerBootNavigationClaim(claim: () => void, owesSettings = false): void {
	bootNavigationClaim = claim;
	bootOwesSettings = owesSettings;
}

/** Release a boot's claim; a later boot's (a remount while an earlier boot still runs) stays. */
export function releaseBootNavigationClaim(claim: () => void): void {
	if (bootNavigationClaim !== claim) return;
	bootNavigationClaim = null;
	bootOwesSettings = false;
}

/**
 * The reader left for somewhere of their own choosing (Back to chats, a
 * project's New chat) while boot was still loading: that choice outranks the
 * address the app loaded on. Nothing once boot has settled.
 */
export function claimBootNavigation(): void {
	const claim = bootNavigationClaim;
	bootOwesSettings = false;
	claim?.();
}

/**
 * The reader chose the chats they are already on (the rail's Chats): that
 * outranks a Settings page boot still owes, whether or not the chat is hidden
 * yet. A pending chat link is not claimed; that chat is still on its way.
 */
export function claimBootSettingsLink(): void {
	if (bootOwesSettings) claimBootNavigation();
}

/**
 * Whether the chat surface should present as loading because of a pending
 * deep link: one is pending and the active session is not that session yet.
 */
export function deepLinkLoading(pending: string | null, activeSessionId: string | null | undefined): boolean {
	return pending !== null && activeSessionId !== pending;
}
