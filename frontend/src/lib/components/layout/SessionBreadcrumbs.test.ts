import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { writable } from 'svelte/store';
import type { Session } from '$lib/api/sessions';

vi.mock('$lib/stores/app-data.svelte', () => ({ appData: { current: { sessions: [] } }, sessions: writable<Session[]>([]) }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: Object.assign(writable({}), { switchSession: vi.fn() }) }));
vi.mock('$lib/api/client', async importOriginal => {
	const { isRouteMissing } = await importOriginal<typeof import('$lib/api/client')>();
	return { api: { get: vi.fn(), getShared: vi.fn(), patch: vi.fn(), delete: vi.fn() }, forkSession: vi.fn(), isRouteMissing };
});
// A known non-admin: the title menu's chat identity is settled without loading the assistant.
vi.mock('$lib/stores/auth.svelte', () => ({ auth: writable({ status: { is_admin: false } }) }));
import { sessions } from '$lib/stores/app-data.svelte';
import { api } from '$lib/api/client';
import SessionBreadcrumbs from './SessionBreadcrumbs.svelte';
import { activeSession } from '$lib/stores/active-session';
import { layout } from '$lib/stores/layout.svelte';
import { openSessionLink } from '$lib/services/session-navigation';
vi.mock('$lib/services/session-navigation', async (importOriginal) => {
	const original = await importOriginal<typeof import('$lib/services/session-navigation')>();
	return { ...original, openSessionLink: vi.fn(original.openSessionLink) };
});

const row = (id: string, fields: Partial<Session> = {}) => ({ id, title: id, hidden: false, parent_session_id: null, ...fields } as Session);
const live = (id: string, fields: Partial<Session> = {}) => ({ session_meta: row(id, fields) });
const lightUrl = (id: string) => `/sessions/${encodeURIComponent(id)}/live?include_messages=false&owner_fields=true`;
beforeEach(() => {
	vi.clearAllMocks();
	vi.mocked(api.get).mockReset();
	vi.mocked(api.getShared).mockReset();
	vi.stubEnv('VITE_PERF_SLIM_SESSION_READ', '1');
	history.replaceState(null, '', '/');
	layout.setSidebarOverlay(false);
	(sessions as unknown as ReturnType<typeof writable<Session[]>>).set([]);
});
afterEach(() => { cleanup(); vi.unstubAllEnvs(); history.replaceState(null, '', '/'); });

it('shows project, parent and current transcript in order using persisted identity', async () => {
	// Keep the old response available so this ratchet fails on the route, not a mock error.
	vi.mocked(api.get).mockResolvedValueOnce(row('child', { hidden: true, parent_session_id: 'parent / chat' }))
		.mockResolvedValueOnce(row('parent / chat', { title: 'Plan the release' }));
	vi.mocked(api.getShared).mockResolvedValueOnce(live('child', { hidden: true, parent_session_id: 'parent / chat' }))
		.mockResolvedValueOnce(live('parent / chat', { title: 'Plan the release' }));
	render(SessionBreadcrumbs, { projectLabel: 'AI Shuffle', title: 'Review Android', sessionId: 'child' });
	const link = await screen.findByRole('link', { name: 'Open parent chat: Plan the release' });
	expect(link.getAttribute('href')).toBe('/?session=parent%20%2F%20chat');
	await fireEvent.click(link);
	expect(openSessionLink).toHaveBeenCalledWith(expect.any(MouseEvent), 'parent / chat');
	expect(screen.getByRole('navigation').textContent).toMatch(/AI Shuffle.*Plan the release.*Review Android/s);
	expect(document.querySelector('[aria-current="page"]')?.textContent).toContain('Review Android');
	expect(api.getShared).toHaveBeenNthCalledWith(1, lightUrl('child'));
	expect(api.getShared).toHaveBeenNthCalledWith(2, lightUrl('parent / chat'));
	expect(api.get).not.toHaveBeenCalled();
});

it.each(['/', '/mobile/', '/assets/mobile-ui/'])('keeps a mobile parent fallback in the phone UI when hosted at %s and selects the parent on click', async pathname => {
	history.replaceState(null, '', pathname);
	const parentId = 'parent / chat &+=?#雪';
	(sessions as unknown as ReturnType<typeof writable<Session[]>>).set([
		row('child', { hidden: true, parent_session_id: parentId }), row(parentId, { title: 'Parent chat' })
	]);
	render(SessionBreadcrumbs, { title: 'Worker', sessionId: 'child', mobile: true });
	const link = screen.getByRole('link', { name: 'Open parent chat: Parent chat' });
	const target = new URL(link.getAttribute('href')!, window.location.origin);
	expect(target.origin).toBe(window.location.origin);
	expect(target.pathname).toBe('/mobile/');
	expect(target.searchParams.get('session')).toBe(parentId);
	const event = new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 });
	await fireEvent(link, event);
	expect(event.defaultPrevented).toBe(true);
	expect(activeSession.switchSession).toHaveBeenCalledExactlyOnceWith(parentId, undefined, null, null, null);
	expect(layout.current.activeView).toEqual({ type: 'session', sessionId: parentId });
});

it('uses sidebar metadata without fetching either session and follows renamed titles', async () => {
	const store = sessions as unknown as ReturnType<typeof writable<Session[]>>;
	store.set([row('child', { hidden: true, parent_session_id: 'parent' }), row('parent')]);
	render(SessionBreadcrumbs, { title: 'Worker', sessionId: 'child', mobile: true });
	expect(screen.getByRole('link', { name: 'Open parent chat: parent' })).toBeTruthy();
	store.set([row('child', { hidden: true, parent_session_id: 'parent' }), row('parent', { title: 'Renamed' })]);
	expect(await screen.findByRole('link', { name: 'Open parent chat: Renamed' })).toBeTruthy();
	expect(api.get).not.toHaveBeenCalled();
	expect(api.getShared).not.toHaveBeenCalled();
});

it('leaves ordinary forks and unbound chats without a subagent parent', async () => {
	const store = sessions as unknown as ReturnType<typeof writable<Session[]>>;
	store.set([row('fork', { hidden: false, parent_session_id: 'original' })]);
	const view = render(SessionBreadcrumbs, { title: 'Fork', sessionId: 'fork' });
	expect(screen.queryByRole('link')).toBeNull();
	await view.rerender({ sessionId: null, title: 'New Chat' });
	expect(screen.queryByRole('link')).toBeNull();
	expect(api.get).not.toHaveBeenCalled();
	expect(api.getShared).not.toHaveBeenCalled();
});

it.each([400, 401, 403, 404, 429, 500])('keeps the title usable without a full-history retry on an access/server or unknown 404 failure (%s)', async status => {
	vi.mocked(api.getShared).mockRejectedValueOnce({ status });
	render(SessionBreadcrumbs, { sessionId: 'child', title: 'Hidden worker' });
	await waitFor(() => expect(api.getShared).toHaveBeenCalledTimes(1));
	expect(screen.getByRole('button', { name: /Hidden worker/ })).toBeTruthy();
	expect(screen.queryByRole('link')).toBeNull();
	expect(api.get).not.toHaveBeenCalled();
});

it('preserves remote-owned hidden ancestry and accepts a parent with no title', async () => {
	vi.mocked(api.getShared).mockResolvedValueOnce(live('remote-child', { hidden: true, parent_session_id: 'remote-parent', is_remote: true, device_name: 'Office PC' }))
		.mockResolvedValueOnce(live('remote-parent', { title: null, is_remote: true, device_name: 'Office PC' }));
	render(SessionBreadcrumbs, { sessionId: 'remote-child', title: 'Remote worker', mobile: true });
	expect(await screen.findByRole('link', { name: 'Open parent chat: Untitled chat' })).toBeTruthy();
	expect(screen.getByRole('navigation').textContent).toContain('Parent chat');
	expect(api.getShared).toHaveBeenCalledTimes(2);
	expect(api.get).not.toHaveBeenCalled();
});
