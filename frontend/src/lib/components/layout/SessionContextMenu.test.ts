import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { mocks } from './session-menu-test-mocks';

vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: {
		current: { sessions: [] },
		deleteSession: mocks.deleteSession,
		renameSession: mocks.renameSession,
		loadSessions: mocks.loadSessions,
	},
}));

vi.mock('$lib/api/client', () => ({
	forkSession: mocks.forkSession,
	getErrorMessage: (e: unknown, fallback: string) => (e instanceof Error && e.message) || fallback,
}));

import { tick } from 'svelte';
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
	it('renames in place: the rows give way to the title field', async () => {
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename chat' }));

		expect(screen.queryByRole('menu')).toBeNull();
		const input = screen.getByLabelText('Rename chat') as HTMLInputElement;
		expect(input.value).toBe('Sidebar chat');
		await fireEvent.input(input, { target: { value: 'Renamed from the list' } });
		await fireEvent.keyDown(input, { key: 'Enter' });

		expect(onClose).toHaveBeenCalled();
		expect(mocks.renameSession).toHaveBeenCalledExactlyOnceWith('session-b', 'Renamed from the list');
		await vi.waitFor(() => expect(mocks.setTitle).toHaveBeenCalledWith('session-b', 'Renamed from the list'));
	});

	it('a refused rename says why and leaves the title alone', async () => {
		mocks.renameSession.mockRejectedValueOnce(new Error('Workstation is offline'));
		renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename chat' }));
		const input = screen.getByLabelText('Rename chat');
		await fireEvent.input(input, { target: { value: 'Not saved' } });
		await fireEvent.keyDown(input, { key: 'Enter' });

		await vi.waitFor(() => expect(mocks.toastPush).toHaveBeenCalledWith('Workstation is offline', { severity: 'error' }));
		expect(mocks.setTitle).not.toHaveBeenCalled();
	});

	it('Escape in the title field drops the rename', async () => {
		const { onClose } = renderMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename chat' }));
		const input = screen.getByLabelText('Rename chat') as HTMLInputElement;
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
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork chat' }));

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
		await fireEvent.pointerDown(screen.getByRole('menuitem', { name: 'Fork chat' }));
		expect(onClose).not.toHaveBeenCalled();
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
