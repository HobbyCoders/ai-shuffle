import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { describe, expect, it, vi } from 'vitest';
import type { BrowserWorkspaceState } from '$lib/browser-panel/workspace';
import BrowserPhoneMenu from './BrowserPhoneMenu.svelte';

const tab = { id: 'a', title: 'Alpha', url: 'https://a.test', current: true };
const workspace = (over: Partial<BrowserWorkspaceState> = {}): BrowserWorkspaceState => ({
	runtime_id: 'r', revision: 1, available: true, target_id: 't', active_tab_id: 'a', tabs: [tab, { ...tab, id: 'b', title: 'Beta', current: false }],
	viewport: { mode: 'fixed', width: 1280, height: 800 }, control: { owner: 'human', viewer_id: 'v', pending_viewer_id: null }, busy: false, ...over
});
function menu(props: Record<string, unknown> = {}) {
	const on = { onCommand: vi.fn(), onForward: vi.fn(), onCopy: vi.fn(), onDesign: vi.fn(), onClose: vi.fn() };
	render(BrowserPhoneMenu, { open: true, workspace: workspace(), viewerId: 'v', connected: true, starting: false, canNavigate: true,
		pageReady: true, inspectMode: false, designCount: 0, externalHref: 'https://a.test/', ...on, ...props });
	return on;
}
const button = (name: string | RegExp) => screen.getByRole('button', { name }) as HTMLButtonElement;

describe('BrowserPhoneMenu', () => {
	it('switches, closes and returns control through the workspace commands', async () => {
		const on = menu();
		expect(screen.getByText('You control the page')).toBeTruthy();
		await fireEvent.click(button(/^Tabs/));
		await fireEvent.click(button('Close Beta'));
		expect(on.onCommand).toHaveBeenLastCalledWith('tabs', { action: 'close', tab_id: 'b' });
		expect(on.onClose).not.toHaveBeenCalled();
		await fireEvent.click(button('Select Beta'));
		expect(on.onCommand).toHaveBeenLastCalledWith('tabs', { action: 'select', tab_id: 'b' });
		expect(on.onClose).toHaveBeenCalledTimes(1);
	});

	it('leads with Return control while you hold the page, and with marking it up otherwise', async () => {
		const on = menu();
		expect(button('Return control').classList.contains('phone-menu-lead')).toBe(true);
		await fireEvent.click(button('Return control'));
		expect(on.onCommand).toHaveBeenLastCalledWith('release', {});
		cleanup();
		menu({ workspace: workspace({ control: { owner: 'agent', viewer_id: null, pending_viewer_id: null } }) });
		expect(screen.queryByRole('button', { name: 'Return control' })).toBeNull();
		expect(button('Mark up the page').classList.contains('phone-menu-lead')).toBe(true);
	});

	it('shows at most four choices before More', async () => {
		menu();
		const names = () => [...screen.getByRole('group', { name: 'Browser' }).querySelectorAll('button, a')].map((el) => el.textContent?.trim());
		expect(names()).toEqual(['Return control', 'Mark up the page', 'Tabs2', 'Open in your browser', 'More']);
		await fireEvent.click(button('More'));
		expect(names().slice(4)).toEqual(['New tab', 'Go forward', 'Copy selected text', 'Size and microphone', 'Less']);
	});

	it('is read-only for tabs while another device controls the page', async () => {
		menu({ viewerId: 'other' });
		expect(screen.getByText('Another device controls the page')).toBeTruthy();
		await fireEvent.click(button(/^Tabs/));
		for (const name of ['Select Beta', 'Close Beta']) expect(button(name).disabled).toBe(true);
		expect(screen.queryByRole('button', { name: 'New tab' })).toBeNull();
		expect(screen.queryByRole('button', { name: /^Return control/ })).toBeNull();
	});

	it('opens size and microphone as a page of the same sheet', async () => {
		menu();
		await fireEvent.click(button('More'));
		await fireEvent.click(button('Size and microphone'));
		expect(screen.getByRole('dialog', { name: 'Size and microphone' })).toBeTruthy();
		expect(screen.getByRole('spinbutton', { name: 'Viewport width' })).toBeTruthy();
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(screen.getByRole('dialog', { name: 'Browser' })).toBeTruthy());
	});
});
