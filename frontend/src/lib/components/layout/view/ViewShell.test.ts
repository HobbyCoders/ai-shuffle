import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import { page } from '$app/state';
import { layout } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { pageRoom } from '$lib/stores/view-panel.svelte';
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
afterEach(() => { cleanup(); pageRoom.width = 0; platform.set('desktop'); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function resize(width: number) {
	vi.stubGlobal('innerWidth', width);
	layout.setSidebarOverlay(width <= 1080);
	window.dispatchEvent(new Event('resize'));
	await tick();
}

describe('ViewShell', () => {
	it('keeps the list beside the detail in the card, and takes turns when the card is narrow', async () => {
		vi.stubGlobal('innerWidth', 1280);
		pageRoom.width = 900;
		const view = render(ViewHarness);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Open detail' }));
		expect(view.container.querySelector('.view-shell > .inline-panel:not([hidden])')).toBeTruthy();
		expect(view.container.querySelector('.view-main-slot:not([hidden])')).toBeTruthy();
		// The side panel opens in the same window: the card is what counts.
		pageRoom.width = 600;
		await tick();
		expect(view.container.querySelector('.inline-panel[hidden]')).toBeTruthy();
		expect(view.container.querySelector('[data-pane="detail"]')).toBeTruthy();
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
	it('gives the page to the list until an item opens, and to the list again on Back', async () => {
		vi.stubGlobal('innerWidth', 1440);
		pageRoom.width = 1000;
		mocks.push.mockImplementation((_url, state) => { page.state = state; });
		const view = render(ViewHarness);
		await tick();
		const mode = () => view.container.querySelector<HTMLElement>('.view-shell')?.dataset.mode;
		expect(mode()).toBe('index');
		await fireEvent.click(screen.getByRole('button', { name: 'Open detail' }));
		expect(mode()).toBe('split');
		await tick();
		// Browser Back closes the item on a wide window as well.
		page.state = {};
		await tick();
		expect(mode()).toBe('index');
	});
	it('drops history ownership popped while wide before re-entering stacked', async () => {
		vi.stubGlobal('innerWidth', 1440);
		mocks.push.mockImplementation((_url, state) => { page.state = state; });
		// A list that is always there takes no Back step while it is beside the detail.
		const view = render(ViewHarness, { beside: true });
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
});
