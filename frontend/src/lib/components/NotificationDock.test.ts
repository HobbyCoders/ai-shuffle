/**
 * #1823: every notification draws in the one shared dock, under the page
 * header and centred on the chat column, and the dock never sits in a desktop
 * drag region. Geometry in a real browser: tests/verify-notification-dock.mjs.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { writable } from 'svelte/store';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api, getErrorMessage: (e: Error) => e.message, isApiError: () => false }));
const authState = vi.hoisted(() => ({ status: null as Record<string, unknown> | null, subs: new Set<(v: unknown) => void>() }));
vi.mock('$lib/stores/auth.svelte', () => {
	const auth = {
		get current() { return { status: authState.status }; },
		subscribe(fn: (v: unknown) => void) { authState.subs.add(fn); fn({ status: authState.status }); return () => authState.subs.delete(fn); },
	};
	const isAdmin = { subscribe(fn: (v: unknown) => void) { fn(true); return () => {}; } };
	return { auth, isAdmin };
});
vi.mock('$lib/api/computerUse', () => ({ getComputerUseStatus: vi.fn(), setComputerUseEnabled: vi.fn(), stopComputerUse: vi.fn() }));
vi.mock('$lib/api/claude-cli', () => ({ dismissClaudeReloginNotice: vi.fn(async () => {}) }));
vi.mock('$lib/settings/navigation.svelte', () => ({ openSettings: vi.fn() }));
const voice = vi.hoisted(() => ({ active: null as any, layout: null as any, sessions: null as any, call: null as any }));
vi.mock('$lib/stores/active-session', () => ({ activeSession: voice.active }));
vi.mock('$lib/stores/layout.svelte', () => ({ layout: voice.layout }));
vi.mock('$lib/stores/app-data.svelte', () => ({ sessions: voice.sessions }));
vi.mock('$lib/services/voiceCall', () => ({
	voiceCallState: voice.call, toggleMic: vi.fn(), toggleAgent: vi.fn(), hangup: vi.fn(), reconcileVoiceCall: vi.fn(),
	isCallSurfaceActive: (s: { sessionId?: string; status?: string }, id: string) => !!id && s.sessionId === id && s.status === 'live',
}));
const install = vi.hoisted(() => ({ installable: null as any }));
vi.mock('$lib/stores/pwa.svelte', () => ({ pwa: { promptInstall: vi.fn(async () => false) }, isInstallable: install.installable }));
vi.mock('$lib/stores/install-prompt-preference.svelte', () => ({ installPromptPreference: { isSuppressed: () => false, snooze: vi.fn(), neverShow: vi.fn() } }));
voice.active = writable({ sessionId: 'other' });
voice.layout = writable({ activeView: { type: 'session' } });
voice.sessions = writable([{ id: 'owner', title: 'Fix voice tools' }]);
voice.call = writable({ sessionId: 'owner', status: 'live', micMuted: false, agentMuted: false });
install.installable = writable(true);

const { default: NotificationDock } = await import('./NotificationDock.svelte');
const { default: BannerHost } = await import('./BannerHost.svelte');
const { default: SlotHarness } = await import('$lib/test-stubs/NotificationSlotHarness.svelte');
const { notificationDock, DOCK_ORDER } = await import('$lib/stores/notification-dock.svelte');
const { notify, notifications } = await import('$lib/stores/notifications');
const { computerUse } = await import('$lib/stores/computerUse.svelte');

const setAuth = (status: Record<string, unknown> | null) => {
	authState.status = status;
	for (const fn of authState.subs) fn({ status });
};
const inDock = (el: Element) => !!el.closest('[data-testid="notification-dock"]');

beforeEach(() => {
	api.get.mockReset(); api.post.mockReset();
	setAuth({ authenticated: true, is_admin: true, preview_access: false });
});
afterEach(() => {
	cleanup();
	for (const n of notifications.current.live) notify.dismissLive(n.id);
	vi.useRealTimers();
});

describe('notification dock', () => {
	it('tells a banner it was closed only when the owner closes it', async () => {
		const closed = vi.fn();
		render(NotificationDock);
		// Pressing its button is not closing it.
		notify.banner('Update ready', { duration_ms: 0, onDismiss: () => closed('pressed'), action: { label: 'Update', onClick: vi.fn() } });
		await fireEvent.click(await screen.findByRole('button', { name: 'Update' }));
		// Neither is being pushed off by newer banners.
		notify.banner('Pushed off', { duration_ms: 0, onDismiss: () => closed('pushed') });
		for (let i = 0; i < 3; i++) notify.banner(`Newer ${i}`, { duration_ms: 0 });
		await screen.findByText('Newer 2');
		expect(screen.queryByText('Pushed off')).toBeNull();
		expect(closed).not.toHaveBeenCalled();

		notify.banner('Close me', { duration_ms: 0, onDismiss: () => closed('closed') });
		const card = (await screen.findByText('Close me')).closest('.dock-entry')!;
		await fireEvent.click(card.querySelector('button[aria-label="Dismiss"]')!);
		expect(closed.mock.calls).toEqual([['closed']]);
		expect(screen.queryByText('Close me')).toBeNull();
	});
});

describe('every migrated notification renders through the dock', () => {
	beforeEach(() => { render(NotificationDock, { span: 900 }); });

	it('the restart notice when work is still running', async () => {
		const worker = { device_id: 'local', device_name: 'Current worker', online: true, supported: true, allow_updates: true, phase: 'ready', version: 'abc123' };
		api.get.mockResolvedValue({ allow_updates: true, update_all_workers: false, workers: [worker] });
		api.post.mockResolvedValue({ results: [{ device_id: 'local', device_name: 'Current worker', accepted: false, reason: 'Busy',
			busy: [{ session_id: 's1', title: 'Fix login', tasks: ['Run tests'] }] }] });
		render((await import('./layout/sidebar/DesktopUpdateButton.svelte')).default);
		await fireEvent.click(await screen.findByRole('button', { name: 'Update and restart' }));
		const notice = await screen.findByRole('dialog', { name: 'Work is still running' });
		expect(inDock(notice)).toBe(true);
		expect(inDock(screen.getByRole('button', { name: 'Update and restart' }))).toBe(false);
	});
});
