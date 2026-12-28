/** The desktop shell in every width: the way back to the chats, and what the page menu can do.
 *  The side panel, its menu and the update button are real; the card and the backend are not. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';

const posts = vi.hoisted(() => [] as unknown[]);
vi.hoisted(() => {
	vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
	vi.stubGlobal('matchMedia', (media: string) => ({ media, matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
		const url = String(input);
		if (init?.method === 'POST' && url.includes('/application-updates')) posts.push(JSON.parse(String(init.body)));
		const data = url.includes('/auth/status') ? { authenticated: true, has_any_credential: true, onboarding_complete: true, is_admin: true }
			: url.includes('/application-updates/workers') ? { allow_updates: true, update_all_workers: false, workers: [] }
			: url.includes('/application-updates') ? { results: [{ device_name: 'This worker', accepted: true, reason: 'Request queued' }] }
			: url.includes('/pr-watches') ? { watches: [] }
			: [];
		return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
	}));
});
vi.mock('./MainPanel.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

import AppLayout from './AppLayout.svelte';
import { layout } from '$lib/stores/layout.svelte';

const nothing = () => {};
async function open(width: number, page: 'notes' | 'docs' | 'settings' | null = null) {
	window.innerWidth = width;
	layout.setSidebarOverlay(false);
	layout.setSidebarCollapsed(false);
	if (page) layout.openFeaturePage(page);
	else layout.openChat(null);
	render(AppLayout, { props: { isAdmin: true, onNewSession: nothing, onSettledOpenSession: nothing, onOpenSession: nothing, onOpenFeature: nothing, onOpenSpotlight: nothing } });
	await tick();
}
const control = () => screen.getByRole('group', { name: 'Side panel hidden' });
const back = () => within(control()).queryByRole('button', { name: /^Back to chats/ });

beforeEach(() => { localStorage.clear(); posts.length = 0; });
afterEach(cleanup);

describe('the way back to the chats in a narrow window', () => {
	it.each([[700, 'notes'], [700, 'docs'], [390, 'notes'], [800, 'docs']] as const)('at %i px %s has it, beside the button that shows the panel', async (width, page) => {
		await open(width, page);
		expect(within(control()).getByRole('button', { name: /^Show sidebar/ })).toBeTruthy();
		await fireEvent.click(back()!);
		await waitFor(() => expect(layout.current.activeView?.type).toBe('session'));
		expect(back()).toBeNull();
	});

	it('leaves it to Settings, which has its own', async () => {
		await open(700, 'settings');
		expect(within(control()).getByRole('button', { name: /^Show sidebar/ })).toBeTruthy();
		expect(back()).toBeNull();
	});

	it('keeps the list button of a page whose list the panel holds', async () => {
		await open(1280, 'notes');
		layout.setSidebarCollapsed(true);
		await tick();
		expect(back()).toBeTruthy();
		expect(within(control()).getByRole('button', { name: 'Show the Notes list' })).toBeTruthy();
	});
});

describe('Check for updates in the page menu', () => {
	const check = async () => {
		await waitFor(() => expect(screen.getByRole('button', { name: /Check for updates/ })).toBeTruthy());
		await fireEvent.click(screen.getByRole('button', { name: /Check for updates/ }));
		await waitFor(() => expect(posts).toEqual([{ action: 'check' }]));
	};
	it.each([[1280, false], [1280, true], [800, true], [700, true]])('checks at %i px, panel hidden: %s', async (width, hidden) => {
		await open(width);
		layout.setSidebarCollapsed(hidden);
		await tick();
		const menu = hidden ? within(control()).getByRole('button', { name: 'Open menu' }) : document.querySelector<HTMLElement>('[data-ask-bar] .menu-button')!;
		await fireEvent.click(menu);
		await check();
	});

	it('still checks once a shown panel is hidden again', async () => {
		await open(700);
		layout.setSidebarCollapsed(false);
		await new Promise((done) => setTimeout(done, 20));
		layout.setSidebarCollapsed(true);
		await tick();
		await fireEvent.click(within(control()).getByRole('button', { name: 'Open menu' }));
		await check();
	});
});
