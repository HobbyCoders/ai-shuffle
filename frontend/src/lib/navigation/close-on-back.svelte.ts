/**
 * A dialog that is one Back step of its own, like the app's other overlays:
 * opening it adds a history entry over the page, browser Back closes it and
 * leaves the page as it was, closing it in the app pops that entry, and
 * Forward onto the entry shows it again. Call from a component's script (it
 * sets up an effect there).
 *
 * `isOpen` is read reactively. `close` closes the dialog without touching
 * history: Back has already left its entry. A dialog that refuses to close (a
 * request it started is still running) keeps showing and gets its entry back,
 * so the next Back closes it. `reopen` shows it again without touching history
 * and says whether it could. Many owners can share a marker (one per row);
 * Forward shows the dialog of the one that opened last, named by `key` (what
 * the dialog is for, such as its transcript row), so the same row mounted
 * again (paged out of the transcript and back) still has it, and no other row
 * does. An owner with no key (null) is never shown by Forward.
 */
import { tick, untrack } from 'svelte';
import { platform } from '$lib/stores/platform.svelte';
import { overlayEntry } from './app-history.svelte';

const lastOpened = new Map<string, string | null>();

export function closeOnBack(
	marker: string,
	{ key, isOpen, close, reopen, afterOthers = false }: {
		key: () => string | null; isOpen: () => boolean; close: () => void; reopen: () => boolean;
		/** Take the Back step once a dialog closed by the same change has given up its own. */
		afterOthers?: boolean;
	}
): void {
	const entry = overlayEntry(
		marker,
		() => {
			close();
			if (isOpen()) entry.opened();
		},
		{
			reopen: () => {
				const name = key();
				return name !== null && lastOpened.get(marker) === name && reopen();
			}
		}
	);
	let gone = false;
	$effect(() => {
		const open = isOpen();
		untrack(() => {
			if (open) {
				lastOpened.set(marker, key());
				if (!afterOthers) entry.opened();
				else void tick().then(() => { if (!gone && isOpen()) entry.opened(); });
			} else entry.dismissed();
		});
	});
	// The owner went away with the dialog open (its row left the transcript):
	// pop the entry only if the app still stands on it. A teardown reads state
	// as it was before the change that ended it, so the pop asks after it.
	$effect(() => () => {
		gone = true;
		queueMicrotask(() => {
			entry.dismissed();
			entry.release();
		});
	});
}

/**
 * A dialog, menu or panel of the phone app: Android Back closes it, and only
 * it. `close` is what its own Close does; one that is busy may refuse, and one
 * on a page of its own may go back to its first page, and Back is asked again
 * next time. The web UI, where these are not Back steps, is unchanged.
 */
export function closeOnPhoneBack(marker: string, isOpen: () => boolean, close: () => void): void {
	if (!untrack(() => platform.isMobile)) return;
	closeOnBack(marker, { key: () => null, isOpen, close, reopen: () => false, afterOthers: true });
}
