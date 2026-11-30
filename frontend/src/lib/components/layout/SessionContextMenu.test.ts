import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';

const mocks = vi.hoisted(() => {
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
		workerInstalls: store(null as Array<Record<string, unknown>> | null),
		refreshWorkerPresence: vi.fn(),
	};
});

vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: {
		deleteSession: mocks.deleteSession,
		renameSession: mocks.renameSession,
		loadSessions: mocks.loadSessions,
	},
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
	getErrorMessage: (_e: unknown, fallback: string) => fallback,
}));

vi.mock('$lib/api/sessions', () => ({ exportSession: mocks.exportSession }));

vi.mock('$lib/stores/notifications', () => ({ notify: mocks.toastPush }));

import { tick } from 'svelte';
import { get } from 'svelte/store';
import SessionContextMenu from './SessionContextMenu.svelte';
import { openDropdown, openHeaderDropdown } from '$lib/stores/header-dropdowns';

function row(overrides: Record<string, unknown> = {}) {
	return {
		id: 'session-b',
		title: 'Sidebar chat',
		turn_count: 0,
		is_remote: false,
		...overrides,
	};
}

function renderMenu(overrides: Record<string, unknown> = {}) {
	const onClose = vi.fn();
	const result = render(SessionContextMenu, {
		props: { session: row(overrides) as never, x: 120, y: 240, onClose },
	});
	return { onClose, ...result };
}

let writeText: ReturnType<typeof vi.fn>;

beforeEach(() => {
	vi.clearAllMocks();
	openHeaderDropdown.set(null);
	mocks.activeSession.set({ sessionId: null, title: '' });
	mocks.deleteSession.mockResolvedValue(undefined);
	mocks.renameSession.mockResolvedValue(undefined);
	mocks.loadSessions.mockResolvedValue(undefined);
	mocks.forkSession.mockResolvedValue({ session_id: 'forked-session' });
	mocks.workerInstalls.set(null);
	mocks.refreshWorkerPresence.mockResolvedValue(undefined);
	writeText = vi.fn().mockResolvedValue(undefined);
	Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
});

afterEach(() => {
	cleanup();
	openHeaderDropdown.set(null);
	Reflect.deleteProperty(navigator, 'clipboard');
});

describe('SessionContextMenu', () => {
	it('offers the title menu actions at the cursor, focused on the first', async () => {
		renderMenu();
		await tick();

		const menu = screen.getByRole('menu', { name: 'Session actions' });
		const names = Array.from(menu.querySelectorAll('[role="menuitem"]')).map((b) => b.textContent?.trim());
		expect(names).toEqual(['Rename session', 'Fork session', 'Copy session ID', 'Delete']);
		expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: 'Rename session' }));
		const point = document.querySelector('.point') as HTMLElement;
		expect([point.style.left, point.style.top]).toEqual(['120px', '240px']);
		// It takes the one-open-menu slot, and checks for workers that came online.
		expect(get(openHeaderDropdown)).toBe('session-row-menu');
		expect(mocks.refreshWorkerPresence).toHaveBeenCalledOnce();
	});

	it('copies this row’s id and closes', async () => {
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Copy session ID' }));

		expect(writeText).toHaveBeenCalledExactlyOnceWith('session-b');
		expect(onClose).toHaveBeenCalledOnce();
		await vi.waitFor(() => expect(mocks.toastPush).toHaveBeenCalledWith('Session ID copied', { severity: 'success' }));
	});

	it('shows the exports once the chat has turns', () => {
		renderMenu({ turn_count: 3 });
		expect(screen.getByRole('menuitem', { name: 'Export for sharing (.md)' })).toBeTruthy();
		expect(screen.getByRole('menuitem', { name: 'Download private backup (.jsonl)' })).toBeTruthy();
	});

	it('renames in place: the rows give way to the title field', async () => {
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename session' }));

		expect(screen.queryByRole('menu')).toBeNull();
		const input = screen.getByLabelText('Rename session') as HTMLInputElement;
		expect(input.value).toBe('Sidebar chat');
		await fireEvent.input(input, { target: { value: 'Renamed from the list' } });
		await fireEvent.keyDown(input, { key: 'Enter' });

		expect(onClose).toHaveBeenCalled();
		expect(mocks.renameSession).toHaveBeenCalledExactlyOnceWith('session-b', 'Renamed from the list');
		await vi.waitFor(() => expect(mocks.setTitle).toHaveBeenCalledWith('session-b', 'Renamed from the list'));
	});

	it('the title field stays open once it has moved to the body', async () => {
		// Chrome blurs a focused field that is moved; jsdom does not. Act like
		// Chrome so a field focused before its move closes here as it does there.
		const append = document.body.appendChild.bind(document.body);
		const spy = vi.spyOn(document.body, 'appendChild').mockImplementation(<T extends Node>(node: T): T => {
			const focused = document.activeElement;
			const blurs = focused instanceof HTMLElement && node.contains(focused);
			append(node);
			if (blurs) focused.dispatchEvent(new FocusEvent('blur'));
			return node;
		});
		try {
			const { onClose } = renderMenu();
			await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename session' }));
			await tick();
			await Promise.resolve();

			const input = screen.getByLabelText('Rename session');
			expect(document.activeElement).toBe(input);
			expect(onClose).not.toHaveBeenCalled();
			expect(mocks.renameSession).not.toHaveBeenCalled();
		} finally {
			spy.mockRestore();
		}
	});

	it('Escape in the title field drops the rename', async () => {
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename session' }));
		const input = screen.getByLabelText('Rename session') as HTMLInputElement;
		await fireEvent.input(input, { target: { value: 'Never saved' } });
		await fireEvent.keyDown(input, { key: 'Escape' });

		expect(onClose).toHaveBeenCalled();
		expect(mocks.renameSession).not.toHaveBeenCalled();
	});

	it('forks this row and opens the fork', async () => {
		const opened: string[] = [];
		const onOpen = (event: Event) => opened.push((event as CustomEvent<{ sessionId: string }>).detail.sessionId);
		window.addEventListener('open-session', onOpen);
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork session' }));

		expect(onClose).toHaveBeenCalledOnce();
		expect(mocks.forkSession).toHaveBeenCalledExactlyOnceWith('session-b');
		await vi.waitFor(() => expect(opened).toEqual(['forked-session']));
		window.removeEventListener('open-session', onOpen);
	});

	it('forks to another worker from the swapped list', async () => {
		mocks.workerInstalls.set([
			{ id: 'dev-self', device_name: 'Home server', is_self: true, online: true, approved: true },
			{ id: 'dev-workstation', device_name: 'Workstation', is_self: false, online: true, approved: true },
		]);
		renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork to another worker…' }));
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Workstation' }));

		expect(mocks.forkSession).toHaveBeenCalledExactlyOnceWith('session-b', undefined, 'dev-workstation');
	});

	it('deletes only after the confirm, and the open chat goes back to a fresh composer', async () => {
		mocks.activeSession.set({ sessionId: 'session-b', title: 'Sidebar chat' });
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }));

		expect(screen.queryByRole('menu')).toBeNull();
		expect(mocks.deleteSession).not.toHaveBeenCalled();
		expect(onClose).not.toHaveBeenCalled();
		// A press inside the dialog must not count as "outside the menu".
		await fireEvent.pointerDown(document.body);
		expect(onClose).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));

		expect(onClose).toHaveBeenCalledOnce();
		expect(mocks.deleteSession).toHaveBeenCalledExactlyOnceWith('session-b');
		await vi.waitFor(() => expect(mocks.newChat).toHaveBeenCalledOnce());
	});

	it('closes without deleting when the confirm is cancelled, focus back on the row', async () => {
		const rowButton = mountRowButton();
		const { onClose, unmount } = renderMenu();
		// As the sidebar does: closing drops the menu.
		onClose.mockImplementation(() => unmount());
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }));
		await fireEvent.click(screen.getByText('Cancel'));
		await tick();

		expect(onClose).toHaveBeenCalledOnce();
		expect(mocks.deleteSession).not.toHaveBeenCalled();
		expect(document.activeElement).toBe(rowButton);
	});

	it('keeps a typed title when the user clicks elsewhere', async () => {
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename session' }));
		const input = screen.getByLabelText('Rename session') as HTMLInputElement;
		await fireEvent.input(input, { target: { value: 'Saved on the way out' } });
		await fireEvent.pointerDown(document.body);

		expect(onClose).toHaveBeenCalled();
		expect(mocks.renameSession).toHaveBeenCalledExactlyOnceWith('session-b', 'Saved on the way out');
	});

	it.each([
		['Escape', () => fireEvent.keyDown(window, { key: 'Escape' })],
		['a press outside', () => fireEvent.pointerDown(document.body)],
		['a scroll outside', () => fireEvent.scroll(document.body)],
		['another header menu opening', async () => { openDropdown('session-title'); await tick(); }],
	] as const)('closes on %s', async (_name, act) => {
		const { onClose } = renderMenu();
		await tick();
		await act();
		expect(onClose).toHaveBeenCalled();
	});

	it('stays open for a press inside it', async () => {
		const { onClose } = renderMenu();
		await fireEvent.pointerDown(screen.getByRole('menuitem', { name: 'Fork session' }));
		expect(onClose).not.toHaveBeenCalled();
	});

	it('hands focus back to its row on Escape', async () => {
		const rowButton = mountRowButton();
		renderMenu();
		await tick();

		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(document.activeElement).toBe(rowButton);
	});
});

/** The sidebar row the menu belongs to, removed after each test. */
function mountRowButton(): HTMLElement {
	const host = document.createElement('div');
	host.dataset.sessionCard = 'session-b';
	const rowButton = document.createElement('div');
	rowButton.className = 'scard';
	rowButton.tabIndex = 0;
	host.appendChild(rowButton);
	document.body.appendChild(host);
	rowHosts.push(host);
	return rowButton;
}
const rowHosts: HTMLElement[] = [];
afterEach(() => {
	for (const host of rowHosts.splice(0)) host.remove();
});
