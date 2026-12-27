/**
 * Android Back closes what is on top first. A note on the New chat page opens
 * the panel and a setting's list in one tap: the list is the top one.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/svelte';
import { page } from '$app/state';
import PanelAndSheet from './test-fixtures/PanelAndSheet.svelte';

const h = vi.hoisted(() => ({ pushed: [] as Record<string, unknown>[] }));
vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	const enter = async (_url: string, state: Record<string, unknown>) => { h.pushed.push(state); page.state = state as App.PageState; };
	return { pushState: enter, replaceState: enter, goto: vi.fn(), afterNavigate: vi.fn(), beforeNavigate: vi.fn() };
});

import { appHistory, followOverlays, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import { activeSession } from '$lib/stores/active-session';
import { platform } from '$lib/stores/platform.svelte';

vi.hoisted(() => vi.stubGlobal('fetch', vi.fn(async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } }))));

beforeEach(() => {
	resetAppHistoryForTests();
	h.pushed.length = 0;
	page.state = {};
	platform.set('mobile');
	activeSession.newChat();
});
afterEach(() => { cleanup(); document.querySelectorAll('.mcp-portal').forEach((node) => node.remove()); });

const panel = () => document.querySelector('.composer-panel');
const sheetOpen = () => document.querySelector('.mcp')?.getAttribute('aria-hidden') !== 'true';

it.each(['agent', 'worker'] as const)('Back closes the %s list a note opened, then the panel', async (setting) => {
	const view = render(PanelAndSheet, { props: { newChat: true, open: false } });
	const note = document.createElement('button');
	note.onclick = () => void view.component.openSetting(setting);
	document.body.append(note);
	await fireEvent.click(note);
	note.remove();
	await waitFor(() => expect(h.pushed).toHaveLength(2));
	await appHistory.settled();
	expect(h.pushed.map((state) => Object.keys(state).sort())).toEqual([['composerPanel'], ['composerPanel', 'mobileControls']]);
	expect(sheetOpen()).toBe(true);
	page.state = h.pushed[0] as App.PageState;
	followOverlays(page.state as Record<string, unknown>);
	await waitFor(() => expect(sheetOpen()).toBe(false));
	expect(panel()).not.toBeNull();
	page.state = {};
	followOverlays({});
	await waitFor(() => expect(panel()).toBeNull());
});
