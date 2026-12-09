/**
 * The store and API mocks both session menus' tests share: the header's
 * SessionTitleMenu and the sidebar's SessionContextMenu. Import it before the
 * component, so its vi.mock calls are registered before the component's
 * modules load.
 */
import { vi } from 'vitest';

// A plain value, not vi.hoisted (which cannot be exported): the vi.mock
// factories below run only when the component imports these modules, after
// this file has evaluated.
export const mocks = (() => {
	function store<T>(initial: T) {
		let value = initial;
		const subscribers = new Set<(next: T) => void>();
		return {
			get current() { return value; },
			subscribe(run: (next: T) => void) {
				run(value);
				subscribers.add(run);
				return () => subscribers.delete(run);
			},
			set(next: T) {
				value = next;
				for (const run of subscribers) run(value);
			},
		};
	}

	return {
		activeSession: store<{ sessionId: string | null; title: string; messages?: unknown[] }>({ sessionId: null, title: '' }),
		exportSession: vi.fn(),
		deleteSession: vi.fn(),
		renameSession: vi.fn(),
		loadSessions: vi.fn(),
		forkSession: vi.fn(),
		newChat: vi.fn(),
		setTitle: vi.fn(),
		toastPush: vi.fn(),
		auth: store({ status: { is_admin: true } as { is_admin: boolean } | null }),
		sessions: store([] as Array<Record<string, unknown>>),
		workerInstalls: store(null as Array<Record<string, unknown>> | null),
		refreshWorkerPresence: vi.fn(),
	};
})();

vi.mock('$lib/stores/auth.svelte', () => ({ auth: mocks.auth }));

vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: {
		deleteSession: mocks.deleteSession,
		renameSession: mocks.renameSession,
		loadSessions: mocks.loadSessions,
	},
	sessions: mocks.sessions,
}));

vi.mock('$lib/stores/worker-presence', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/stores/worker-presence')>()),
	workerInstalls: mocks.workerInstalls,
	refreshWorkerPresence: mocks.refreshWorkerPresence,
}));

vi.mock('$lib/stores/active-session', () => ({
	activeSession: Object.assign(mocks.activeSession, {
		newChat: mocks.newChat,
		setTitle: mocks.setTitle,
	}),
}));

vi.mock('$lib/api/client', () => ({
	forkSession: mocks.forkSession,
	getErrorMessage: (e: unknown, fallback: string) =>
		e && typeof e === 'object' && 'detail' in e ? String((e as { detail: unknown }).detail) : fallback,
}));

vi.mock('$lib/api/sessions', () => ({ exportSession: mocks.exportSession }));

vi.mock('$lib/stores/notifications', () => ({ notify: mocks.toastPush }));
