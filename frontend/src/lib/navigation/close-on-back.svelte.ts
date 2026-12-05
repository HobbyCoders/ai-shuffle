/**
 * A dialog that is one Back step of its own, like the app's other overlays:
 * opening it adds a history entry over the page, browser Back closes it and
 * leaves the page as it was, and closing it in the app pops that entry. Call
 * from a component's script (it sets up an effect there).
 *
 * `isOpen` is read reactively. `close` closes the dialog without touching
 * history: Back has already left its entry. A dialog that refuses to close
 * (a request it started is still running) keeps showing; its entry is gone.
 */
import { untrack } from 'svelte';
import { overlayEntry } from './app-history.svelte';

export function closeOnBack(marker: string, isOpen: () => boolean, close: () => void): void {
	const entry = overlayEntry(marker, close);
	$effect(() => {
		const open = isOpen();
		untrack(() => {
			if (open) entry.opened();
			else entry.dismissed();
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
}
