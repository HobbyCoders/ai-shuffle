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
 * the dialog is for, such as its message), so the same row mounted again
 * (paged out of the transcript and back) still has it, and no other row does.
 * Call the returned `forget` once what the dialog was for is gone (a finished
 * rewind removed its message): a later row with the same key is another
 * thing, and Forward must not show the dialog on it.
 */
import { untrack } from 'svelte';
import { overlayEntry } from './app-history.svelte';

const lastOpened = new Map<string, string>();

export function closeOnBack(
	marker: string,
	{ key, isOpen, close, reopen }: { key: () => string; isOpen: () => boolean; close: () => void; reopen: () => boolean }
): { forget: () => void } {
	const entry = overlayEntry(
		marker,
		() => {
			close();
			if (isOpen()) entry.opened();
		},
		{ reopen: () => lastOpened.get(marker) === key() && reopen() }
	);
	$effect(() => {
		const open = isOpen();
		untrack(() => {
			if (open) {
				lastOpened.set(marker, key());
				entry.opened();
			} else entry.dismissed();
		});
	});
	// The owner went away with the dialog open (its row left the transcript):
	// pop the entry only if the app still stands on it. A teardown reads state
	// as it was before the change that ended it, so the pop asks after it.
	$effect(() => () => {
		queueMicrotask(() => {
			entry.dismissed();
			entry.release();
		});
	});
	return {
		forget() {
			if (lastOpened.get(marker) === key()) lastOpened.delete(marker);
		}
	};
}
