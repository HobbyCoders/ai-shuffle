/**
 * Phone: a side panel an agent opens in a chat under home is out of sight, so
 * it must not take a Back step until its chat is on screen. The history here is
 * a fake stack; the panel and its Back step are the real ones.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';

const h = vi.hoisted(() => ({ stack: [{}] as Record<string, unknown>[], index: 0 }));
vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (_url: string, state: Record<string, unknown>) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			page.state = state as App.PageState;
		},
		replaceState: async (_url: string, state: Record<string, unknown>) => {
			h.stack[h.index] = state;
			page.state = state as App.PageState;
		}
	};
});

import { page } from '$app/state';
import { platform } from '$lib/stores/platform.svelte';
import { appHistory, followOverlays, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import SessionSidePanel from './SessionSidePanel.test.svelte';

const settled = async () => {
	for (let i = 0; i < 3; i++) {
		await new Promise((r) => setTimeout(r, 0));
		await appHistory.settled();
	}
};

beforeEach(() => {
	resetAppHistoryForTests();
	platform.set('mobile');
	h.stack = [{}];
	h.index = 0;
	page.state = {} as App.PageState;
	const land = (delta: number) => setTimeout(() => {
		h.index = Math.max(0, h.index + delta);
		page.state = h.stack[h.index] as App.PageState;
	}, 0);
	vi.spyOn(history, 'back').mockImplementation(() => void land(-1));
	vi.spyOn(history, 'go').mockImplementation((delta = 0) => void land(delta));
});
afterEach(() => {
	cleanup();
	platform.set('desktop');
	vi.restoreAllMocks();
});

it('takes its Back step only once the chat it opened in is on screen', async () => {
	const props = { active: 'browser' as const, expanded: false, width: 640, mobile: true,
		onClose: vi.fn(), onResize: vi.fn(), onExpand: vi.fn() };
	const view = render(SessionSidePanel, { ...props, covered: true });
	await settled();
	expect(h.index).toBe(0);
	await view.rerender({ ...props, covered: false });
	await settled();
	expect(h.stack[h.index]).toEqual({ sidePanel: true });
	history.back();
	await settled();
	// What the app does with every entry Back lands on.
	followOverlays(h.stack[h.index]);
	expect(props.onClose).toHaveBeenCalledOnce();
});
