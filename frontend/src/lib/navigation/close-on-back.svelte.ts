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
 * only the one that opened last has the entry Forward lands on.
 */
import { untrack } from 'svelte';
import { overlayEntry } from './app-history.svelte';

const lastOpened = new Map<string, symbol>();

export function closeOnBack(marker: string, isOpen: () => boolean, close: () => void, reopen: () => boolean): void {
	const owner = Symbol(marker);
	const entry = overlayEntry(
		marker,
		() => {
			close();
			if (isOpen()) entry.opened();
		},
		{ reopen: () => lastOpened.get(marker) === owner && reopen() }
	);
	$effect(() => {
		const open = isOpen();
		untrack(() => {
			if (open) {
				lastOpened.set(marker, owner);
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
			if (lastOpened.get(marker) === owner) lastOpened.delete(marker);
		});
	});
}
