import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import { page } from '$app/state';
import { layout } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { viewPanel } from '$lib/stores/view-panel.svelte';
import ViewHarness from './test-fixtures/ViewHarness.svelte';
import { resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import { readFileSync } from 'node:fs';
const desktopStyles = readFileSync('src/app.css', 'utf8');

const mocks = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock('$app/navigation', () => ({ pushState: mocks.push, goto: vi.fn() }));
beforeEach(() => {
	resetAppHistoryForTests();
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	layout.setSidebarOverlay(false); platform.set('desktop'); page.state = {}; mocks.push.mockReset();
});
afterEach(() => { cleanup(); platform.set('desktop'); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function resize(width: number) {
	vi.stubGlobal('innerWidth', width);
	layout.setSidebarOverlay(width <= 1080);
	window.dispatchEvent(new Event('resize'));
	await tick();
}

describe('ViewShell', () => {
	it('releases its claim off screen and reclaims only when active', async () => {
		const view = render(ViewHarness);
		await tick();
		expect(viewPanel.panel).not.toBeNull();
		await view.rerender({ active: false });
		expect(viewPanel.panel).toBeNull();
		await view.rerender({ active: true });
		expect(viewPanel.panel).not.toBeNull();
		view.unmount();
		expect(viewPanel.panel).toBeNull();
		expect(viewPanel.hostMounted).toBe(false);
	});
	it('pushes the phone detail and follows browser Back without a duplicate history step', async () => {
		platform.set('mobile');
		const back = vi.spyOn(history, 'back').mockImplementation(() => {});
		render(ViewHarness);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Open detail' }));
		expect(mocks.push).toHaveBeenCalledOnce();
		const state = mocks.push.mock.calls[0][1];
		page.state = state;
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Back to panel' }));
		expect(back).toHaveBeenCalledOnce();
		page.state = {};
		await tick();
		expect(screen.getByRole('button', { name: 'Open detail' })).toBeTruthy();
		expect(back).toHaveBeenCalledOnce();
	});
	it('drops history ownership popped while wide before re-entering stacked', async () => {
		vi.stubGlobal('innerWidth', 1440);
		mocks.push.mockImplementation((_url, state) => { page.state = state; });
		const view = render(ViewHarness);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Open detail' }));
		await resize(390);
		await resize(1440);
		page.state = {};
		await tick();
		// Browser Back while wide must not discard the selected desktop detail.
		expect(view.container.querySelector('.view-main-slot[hidden]')).toBeNull();
		await resize(390);
		expect(mocks.push).toHaveBeenCalledTimes(2);
		expect(view.container.querySelector('[data-pane="detail"]')).toBeTruthy();
	});
	it('keeps a newer token claim when an older page releases', () => {
		const older = Symbol(), newer = Symbol();
		const snippet = (() => {}) as unknown as NonNullable<typeof viewPanel.panel>;
		viewPanel.claim(older, snippet); viewPanel.claim(newer, snippet); viewPanel.release(older);
		expect(viewPanel.panel).toBe(snippet);
		viewPanel.release(newer); expect(viewPanel.panel).toBeNull();
	});
});
