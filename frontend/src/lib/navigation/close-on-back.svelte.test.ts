/**
 * A dialog made one Back step of its own with `closeOnBack`: Back closes it
 * and stays on the page under it; closing it in the app pops its entry.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
import { closeOnBack } from './close-on-back.svelte';

/** The reader's Back, as AppPage's follower hears it. */
function browserBack() {
	h.index = Math.max(0, h.index - 1);
	page.state = h.stack[h.index] as App.PageState;
	followOverlays(page.state as Entry);
}

/** Wait until the shared history queue has run every queued step. */
async function settled() {
	await new Promise((r) => setTimeout(r, 0));
	await appHistory.settled();
}

const open = $state({ value: false });
let close: ReturnType<typeof vi.fn>;
let teardown: (() => void) | null = null;

function mountDialog() {
	teardown = $effect.root(() => {
		closeOnBack('testDialog', () => open.value, close);
	});
	flushSync();
}

beforeEach(() => {
	resetAppHistoryForTests();
	h.stack = [{ chatSession: 'a' }];
	h.index = 0;
	page.state = h.stack[0] as App.PageState;
	open.value = false;
	close = vi.fn(() => {
		open.value = false;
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

afterEach(() => {
	teardown?.();
	teardown = null;
	vi.restoreAllMocks();
});

describe('closeOnBack', () => {
	it('opening pushes one entry over the page, keeping its state', async () => {
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		expect(h.stack).toEqual([{ chatSession: 'a' }, { chatSession: 'a', testDialog: true }]);
		expect(h.index).toBe(1);
	});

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

	it('a dialog that refuses to close keeps showing and adds no second entry when it closes later', async () => {
		close.mockImplementation(() => {});
		mountDialog();
		open.value = true;
		flushSync();
		await settled();
		browserBack();
		flushSync();
		await settled();
		expect(open.value).toBe(true);
		expect(h.index).toBe(0);
		open.value = false;
		flushSync();
		await settled();
		expect(h.index).toBe(0);
		expect(history.back).not.toHaveBeenCalled();
		expect(history.go).not.toHaveBeenCalled();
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
