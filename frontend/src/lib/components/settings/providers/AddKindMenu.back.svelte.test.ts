/**
 * Phone: picking an account kind leaves no Back step of the menu's own behind
 * the setup page it opens. The history here is a fake stack; the menu, its Back
 * step and the setup page's entry are the real ones.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';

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
vi.mock('$lib/settings/access.svelte', () => ({ getSettingsAccess: () => ({ readOnly: false }) }));

import { page } from '$app/state';
import { platform } from '$lib/stores/platform.svelte';
import { appHistory, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import AddKindMenu from './AddKindMenu.svelte';
import type { AddableKind } from './providers-model';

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

it('the setup page stands right over the page the menu was on', async () => {
	const kind = { kind: 'api_key', label: 'API key', title: 'API key', name: 'API key', hint: '' } as unknown as AddableKind;
	const onpick = vi.fn(() => void appHistory.push(() => ({ setupPage: true })));
	render(AddKindMenu, { providerName: 'Example', kinds: [kind], onpick });
	await fireEvent.click(screen.getByRole('button', { name: 'Add account to Example' }));
	await settled();
	expect(h.stack[h.index]).toEqual({ addKind: true });
	await fireEvent.click(screen.getAllByRole('menuitem')[0]);
	await settled();
	expect(onpick).toHaveBeenCalledOnce();
	expect(h.stack.slice(0, h.index + 1)).toEqual([{}, { setupPage: true }]);
});
