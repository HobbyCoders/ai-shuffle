/**
 * A dialog made one Back step of its own with `closeOnBack`: Back closes it
 * and stays on the page under it; closing it in the app pops its entry;
 * Forward onto its entry shows it again.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { flushSync } from 'svelte';
import { page } from '$app/state';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0 }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (_url: string, state: Entry) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			page.state = state as App.PageState;
		},
		replaceState: async (_url: string, state: Entry) => {
			h.stack[h.index] = state;
			page.state = state as App.PageState;
		}
	};
});

import { appHistory, followOverlays, resetAppHistoryForTests } from './app-history.svelte';
import { closeOnBack, closeOnPhoneBack } from './close-on-back.svelte';
import { platform } from '$lib/stores/platform.svelte';

/** The reader's Back, as AppPage's follower hears it. */
function browserBack() {
	h.index = Math.max(0, h.index - 1);
	page.state = h.stack[h.index] as App.PageState;
	followOverlays(page.state as Entry);
}

/** The reader's Forward. */
function browserForward() {
	h.index = Math.min(h.stack.length - 1, h.index + 1);
	page.state = h.stack[h.index] as App.PageState;
	followOverlays(page.state as Entry);
}

/** Wait until the shared history queue has run every queued step. */
async function settled() {
	await new Promise((r) => setTimeout(r, 0));
	await appHistory.settled();
}

const open = $state({ value: false });
const other = $state({ value: false });
let close: Mock<() => void>;
let reopen: Mock<() => boolean>;
let teardown: (() => void) | null = null;

function mountDialog(key: string | null = 'row-1') {
	teardown = $effect.root(() => {
		closeOnBack('testDialog', { key: () => key, isOpen: () => open.value, close, reopen });
	});
	flushSync();
}

beforeEach(() => {
	resetAppHistoryForTests();
	h.stack = [{ chatSession: 'a' }];
	h.index = 0;
	page.state = h.stack[0] as App.PageState;
	open.value = false;
	other.value = false;
	close = vi.fn(() => {
		open.value = false;
	});
	reopen = vi.fn(() => {
		open.value = true;
		return true;
	});
	vi.spyOn(history, 'back').mockImplementation(() =>
		setTimeout(() => {
			h.index = Math.max(0, h.index - 1);
			page.state = h.stack[h.index] as App.PageState;
		}, 5)
	);
	vi.spyOn(history, 'go').mockImplementation((delta = 0) =>
		setTimeout(() => {
			h.index = Math.max(0, h.index + delta);
			page.state = h.stack[h.index] as App.PageState;
		}, 5)
	);
});

afterEach(async () => {
	teardown?.();
	teardown = null;
	// An owner that goes away with its dialog open pops its entry a little later;
	// let that land here, not in the next test.
	await settled();
	vi.restoreAllMocks();
});

describe('closeOnBack', () => {
	it('Back closes the dialog and stays on the page it covered', async () => {
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		expect(close).toHaveBeenCalledOnce();
		expect(open.value).toBe(false);
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
		// Closing after Back pops nothing more.
		expect(history.back).not.toHaveBeenCalled();
		expect(history.go).not.toHaveBeenCalled();
	});

	it('closing in the app pops its entry, so the next Back leaves the page', async () => {
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		open.value = false;
		flushSync();
		await settled();
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
		expect(close).not.toHaveBeenCalled();
	});

	it('a dialog that refuses to close gets its entry back, so the next Back closes it', async () => {
		// Back while its request runs: the dialog stays; the request then fails.
		let busy = true;
		close.mockImplementation(() => {
			if (!busy) open.value = false;
		});
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		expect(open.value).toBe(true);
		expect(h.index).toBe(1);
		expect(page.state).toEqual({ chatSession: 'a', testDialog: true });
		busy = false;
		browserBack();
		flushSync();
		await settled();
		expect(open.value).toBe(false);
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
	});

	it('Forward onto its entry shows it again, adding no entry', async () => {
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		browserForward();
		flushSync();
		await settled();
		expect(reopen).toHaveBeenCalledOnce();
		expect(open.value).toBe(true);
		expect(h.stack).toHaveLength(2);
		expect(h.index).toBe(1);
		// And Back closes it again.
		browserBack();
		flushSync();
		await settled();
		expect(open.value).toBe(false);
		expect(h.index).toBe(0);
	});

	it('of two owners sharing a marker, only the one that opened last reopens on Forward', async () => {
		const otherReopen = vi.fn(() => {
			other.value = true;
			return true;
		});
		const otherClose = vi.fn(() => {
			other.value = false;
		});
		mountDialog();
		const otherTeardown = $effect.root(() => {
			closeOnBack('testDialog', { key: () => 'row-2', isOpen: () => other.value, close: otherClose, reopen: otherReopen });
		});
		flushSync();
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		other.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		browserForward();
		flushSync();
		await settled();
		expect(otherReopen).toHaveBeenCalledOnce();
		expect(reopen).not.toHaveBeenCalled();
		expect(open.value).toBe(false);
		expect(other.value).toBe(true);
		otherTeardown();
	});

	it('the same row mounted again after Back (paged out and in) still reopens on Forward; another row does not', async () => {
		mountDialog('row-1');
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		// Paged out: a different row mounts first, then the same row again.
		teardown?.();
		await settled();
		mountDialog('row-9');
		teardown?.();
		await settled();
		mountDialog('row-1');
		browserForward();
		flushSync();
		await settled();
		expect(reopen).toHaveBeenCalledOnce();
		expect(open.value).toBe(true);
		expect(h.stack).toHaveLength(2);
		expect(h.index).toBe(1);
	});

	it('an owner with no key is never shown by Forward, nor is another keyless owner', async () => {
		mountDialog(null);
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		teardown?.();
		await settled();
		mountDialog(null);
		browserForward();
		flushSync();
		await settled();
		expect(reopen).not.toHaveBeenCalled();
		expect(open.value).toBe(false);
	});

	it('its owner going away with the dialog open pops its entry', async () => {
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		teardown?.();
		teardown = null;
		await settled();
		expect(h.index).toBe(0);
		expect(page.state).toEqual({ chatSession: 'a' });
	});
});

describe('closeOnPhoneBack', () => {
	/** Two dialogs of the phone app, `open` and `other`. */
	function mountTwo() {
		teardown = $effect.root(() => {
			closeOnPhoneBack('testPhoneDialog', () => open.value, close);
			closeOnPhoneBack('testPhoneOther', () => other.value, () => (other.value = false));
		});
		flushSync();
	}
	afterEach(() => platform.set('desktop'));

	it('Back closes the dialog on top and nothing else', async () => {
		platform.set('mobile');
		mountTwo();
		open.value = true;
		flushSync();
		await settled();
		other.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		expect([open.value, other.value, h.index]).toEqual([true, false, 1]);
		browserBack();
		flushSync();
		await settled();
		expect([open.value, h.index]).toEqual([false, 0]);
		expect(close).toHaveBeenCalledOnce();
	});

	it('a dialog that hands over to another leaves one Back step, not two', async () => {
		platform.set('mobile');
		mountTwo();
		// The one that opens is declared first, so its effect runs before the other's.
		other.value = true;
		flushSync();
		await settled();
		other.value = false;
		open.value = true;
		flushSync();
		await settled();
		expect(h.index).toBe(1);
		browserBack();
		flushSync();
		await settled();
		expect([open.value, other.value, h.index]).toEqual([false, false, 0]);
	});

	it('is no Back step in the web UI', async () => {
		mountTwo();
		open.value = true;
		flushSync();
		await settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }]);
	});
});
