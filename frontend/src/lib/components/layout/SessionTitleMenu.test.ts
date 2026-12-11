import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { mocks } from './session-menu-test-mocks';

vi.mock('$lib/stores/auth.svelte', () => ({ auth: mocks.auth }));

vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: {
		deleteSession: mocks.deleteSession,
		renameSession: mocks.renameSession,
		loadSessions: mocks.loadSessions,
	},
	sessions: mocks.sessions,
}));

vi.mock('$lib/api/client', () => ({
	forkSession: mocks.forkSession,
	getErrorMessage: (e: unknown, fallback: string) =>
		e && typeof e === 'object' && 'detail' in e ? String((e as { detail: unknown }).detail) : fallback,
}));

const agentApi = vi.hoisted(() => ({
	agent: null as Record<string, unknown> | null,
	retire: vi.fn(async () => true),
}));
// The real module (its error class and the action calls the card store uses),
// with only the agent calls this test drives replaced.
vi.mock('$lib/api/owner-agent', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/owner-agent')>()),
	getOwnerAgent: async () => agentApi.agent,
	startOwnerAgent: async () => agentApi.agent,
	retireOwnerAgent: agentApi.retire,
}));

import { tick } from 'svelte';
import SessionTitleMenu from './SessionTitleMenu.svelte';
import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
import { ownerAgent } from '$lib/stores/agent.svelte';

const flush = () => new Promise((r) => setTimeout(r, 0));

function renderMenu(props: { title?: string; sessionId?: string | null; variant?: 'crumb' | 'sheet'; projectLabel?: string } = {}) {
	return render(SessionTitleMenu, {
		props: {
			title: props.title ?? 'Design review',
			sessionId: props.sessionId === undefined ? 'session-a' : props.sessionId,
			variant: props.variant,
			projectLabel: props.projectLabel,
		},
	});
}

async function openMenu(name = 'Design review') {
	await fireEvent.click(screen.getByRole('button', { name }));
}

beforeEach(() => {
	vi.clearAllMocks();
	openHeaderDropdown.set(null);
	mocks.auth.set({ status: { is_admin: true } });
	mocks.activeSession.set({ sessionId: null, title: '' });
	mocks.deleteSession.mockResolvedValue(undefined);
	mocks.renameSession.mockResolvedValue(undefined);
	mocks.loadSessions.mockResolvedValue(undefined);
	mocks.forkSession.mockResolvedValue({ session_id: 'forked-session' });
	mocks.sessions.set([]);
	mocks.workerInstalls.set(null);
	mocks.refreshWorkerPresence.mockResolvedValue(undefined);
});

const INSTALLS = [
	{ id: 'dev-self', device_name: 'Home server', is_self: true, online: true, approved: true },
	{ id: 'dev-workstation', device_name: 'Workstation', is_self: false, online: true, approved: true },
	{ id: 'dev-laptop', device_name: 'Laptop', is_self: false, online: false, approved: true },
];

afterEach(() => {
	openHeaderDropdown.set(null);
	cleanup();
	agentApi.agent = null;
	ownerAgent.reset();
});

describe("SessionTitleMenu on the always-on agent's conversation (#2261)", () => {
	async function asAgentChat() {
		agentApi.agent = {
			id: 'agent-1', name: 'Agent', conversation_session_id: 'session-a',
			home_device_id: 'dev-self', status: 'idle', waiting_count: 0,
		};
		await ownerAgent.refresh();
		mocks.workerInstalls.set(INSTALLS);
		mocks.sessions.set([{ id: 'session-a', instance_id: 'dev-self', is_remote: false }]);
		mocks.activeSession.set({ sessionId: 'session-a', title: 'Agent', messages: [{ role: 'user', content: 'hi' }] });
	}
	const kept = ['Fork chat', 'Fork to another worker…', 'Copy session ID', 'Download private backup', 'Export for sharing',
		'Retire agent…'];
	const labels = (els: Element[]) =>
		els.map((el) => kept.find((k) => el.textContent?.trim().startsWith(k)) ?? el.textContent?.trim());

	it('desktop menu: no Rename and no Delete; fork, copy and exports stay, and Retire agent is offered', async () => {
		await asAgentChat();
		renderMenu({ title: 'Agent' });
		await openMenu('Agent');
		expect(labels(screen.getAllByRole('menuitem'))).toEqual(kept);
	});

	it('phone sheet: no Rename and no Delete; fork, copy and exports stay, and Retire agent is offered', async () => {
		await asAgentChat();
		renderMenu({ title: 'Agent', variant: 'sheet' });
		await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
		const group = screen.getByRole('group', { name: 'Chat actions' });
		expect(labels([...group.querySelectorAll('button')])).toEqual(kept);
	});

	it('Retire agent asks first, in plain words, then retires and frees the chat', async () => {
		await asAgentChat();
		renderMenu({ title: 'Agent' });
		await openMenu('Agent');
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Retire agent…' }));
		const dialog = await screen.findByRole('dialog', { name: 'Retire agent' });
		expect(dialog.textContent).toContain('Your agent stops, and its duties stop running.');
		expect(dialog.textContent).toContain('ordinary chat you can rename, settle or delete');
		expect(dialog.textContent).toContain('"Runs on" menu');
		expect(agentApi.retire).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'Retire agent' }));
		await flush();
		expect(agentApi.retire).toHaveBeenCalledOnce();
		expect(ownerAgent.current).toBeNull();
		// Now an ordinary chat: Rename and Delete are back, Retire is gone.
		await openMenu('Agent');
		expect(screen.getByRole('menuitem', { name: 'Rename chat' })).toBeTruthy();
		expect(screen.getByRole('menuitem', { name: 'Delete' })).toBeTruthy();
		expect(screen.queryByRole('menuitem', { name: 'Retire agent…' })).toBeNull();
	});

	it('cancelling the confirmation retires nothing; the sheet offers the same row', async () => {
		await asAgentChat();
		renderMenu({ title: 'Agent', variant: 'sheet' });
		await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Retire agent…' }));
		await screen.findByRole('dialog', { name: 'Retire agent' });
		await fireEvent.click(screen.getByText('Cancel', { selector: 'button' }));
		expect(agentApi.retire).not.toHaveBeenCalled();
		expect(ownerAgent.current).not.toBeNull();
	});

	it('an ordinary chat still offers Rename and Delete', async () => {
		await asAgentChat();
		renderMenu({ title: 'Other', sessionId: 'session-b' });
		await openMenu('Other');
		expect(screen.getByRole('menuitem', { name: 'Rename chat' })).toBeTruthy();
		expect(screen.getByRole('menuitem', { name: 'Delete' })).toBeTruthy();
	});
});

describe('SessionTitleMenu', () => {
	it('carries both exports as menu items once the chat has messages, and closes on start', async () => {
		mocks.activeSession.set({ sessionId: 'session-a', title: 'Design review', messages: [{ role: 'user', content: 'hi' }] });
		renderMenu();

		await openMenu();
		const menu = screen.getByRole('menu', { name: 'Chat actions' });
		expect(menu.contains(screen.getByRole('menuitem', { name: 'Download private backup (.jsonl)' }))).toBe(true);
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Export for sharing (.md)' }));

		expect(mocks.exportSession).toHaveBeenCalledExactlyOnceWith('session-a', 'markdown', { shareSafe: true });
		expect(screen.queryByRole('menu')).toBeNull();
	});

	it('moves focus into the menu on open and back to the title on Escape', async () => {
		mocks.activeSession.set({ sessionId: 'session-a', title: 'Design review', messages: [{ role: 'user', content: 'hi' }] });
		renderMenu();

		const title = screen.getByRole('button', { name: 'Design review' });
		title.focus();
		await fireEvent.click(title);
		await tick();

		expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: 'Rename chat' }));
		await fireEvent.keyDown(window, { key: 'Escape' });

		expect(screen.queryByRole('menu')).toBeNull();
		expect(document.activeElement).toBe(title);
	});

	it('closes and returns to the title when Tab leaves the last or first item', async () => {
		renderMenu();
		const title = screen.getByRole('button', { name: 'Design review' });

		await openMenu();
		await tick();
		const del = screen.getByRole('menuitem', { name: 'Delete' });
		del.focus();
		await fireEvent.keyDown(del, { key: 'Tab' });
		expect(screen.queryByRole('menu')).toBeNull();
		expect(document.activeElement).toBe(title);

		await openMenu();
		await tick();
		const first = screen.getByRole('menuitem', { name: 'Rename chat' });
		expect(document.activeElement).toBe(first);
		// Tab between rows is left to the browser.
		await fireEvent.keyDown(first, { key: 'Tab' });
		expect(screen.queryByRole('menu')).not.toBeNull();
		await fireEvent.keyDown(first, { key: 'Tab', shiftKey: true });
		expect(screen.queryByRole('menu')).toBeNull();
		expect(document.activeElement).toBe(title);
	});

	it('renders a non-interactive title when unbound', () => {
		renderMenu({ sessionId: null, title: 'New Chat' });

		expect(screen.queryByRole('button', { name: 'New Chat' })).toBeNull();
		expect(screen.queryByRole('menuitem')).toBeNull();
		expect(screen.getByText('New Chat')).toBeTruthy();
	});

	it('renames in place from the menu', async () => {
		mocks.activeSession.set({ sessionId: 'session-a', title: 'Design review' });
		renderMenu();

		await openMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Rename chat' }));

		const input = screen.getByLabelText('Rename chat') as HTMLInputElement;
		expect(input.value).toBe('Design review');
		await fireEvent.input(input, { target: { value: 'Renamed chat' } });
		await fireEvent.keyDown(input, { key: 'Enter' });

		expect(mocks.renameSession).toHaveBeenCalledWith('session-a', 'Renamed chat');
		expect(mocks.setTitle).toHaveBeenCalledWith('session-a', 'Renamed chat');
	});

	it('forks the session and dispatches open-session', async () => {
		const opened: string[] = [];
		const onOpen = (event: Event) => {
			opened.push((event as CustomEvent<{ sessionId: string }>).detail.sessionId);
		};
		window.addEventListener('open-session', onOpen);
		renderMenu();

		await openMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork chat' }));

		expect(mocks.forkSession).toHaveBeenCalledWith('session-a');
		await vi.waitFor(() => expect(opened).toEqual(['forked-session']));
		expect(mocks.loadSessions).toHaveBeenCalledOnce();
		expect(mocks.toastPush).toHaveBeenCalledWith('Chat forked', { severity: 'success' });
		window.removeEventListener('open-session', onOpen);
	});

	describe('copy session ID', () => {
		let writeText: ReturnType<typeof vi.fn>;
		beforeEach(() => {
			writeText = vi.fn().mockResolvedValue(undefined);
			Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
		});
		afterEach(() => {
			Reflect.deleteProperty(navigator, 'clipboard');
		});

		it('copies the id from the menu, says so, and returns focus to the title', async () => {
			renderMenu();
			const title = screen.getByRole('button', { name: 'Design review' });

			await openMenu();
			await tick();
			const row = screen.getByRole('menuitem', { name: 'Copy session ID' });
			expect(row.querySelector('svg')).toBeTruthy();
			row.focus();
			await fireEvent.click(row);

			expect(writeText).toHaveBeenCalledExactlyOnceWith('session-a');
			await vi.waitFor(() => expect(mocks.toastPush).toHaveBeenCalledWith('Session ID copied', { severity: 'success' }));
			expect(screen.queryByRole('menu')).toBeNull();
			expect(document.activeElement).toBe(title);
		});
	});

	it("shows the server's reason when a fork fails", async () => {
		mocks.forkSession.mockRejectedValue({
			status: 503,
			detail: 'Home server is offline. Forking runs on the worker that runs this chat; try again once it is reachable.',
		});
		renderMenu();

		await openMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork chat' }));

		await vi.waitFor(() =>
			expect(mocks.toastPush).toHaveBeenCalledWith(
				'Home server is offline. Forking runs on the worker that runs this chat; try again once it is reachable.',
				{ severity: 'error' },
			),
		);
		expect(mocks.loadSessions).not.toHaveBeenCalled();
	});

	describe('fork to another worker', () => {
		it('lists the other workers, greys an offline one, and forks to the one picked', async () => {
			mocks.workerInstalls.set(INSTALLS);
			mocks.sessions.set([{ id: 'session-a', owner_device_id: 'dev-self', is_remote: false }]);
			mocks.forkSession.mockResolvedValue({ session_id: 'forked-session', branch: 'chore/fork-abc' });
			const opened: string[] = [];
			const onOpen = (event: Event) => opened.push((event as CustomEvent<{ sessionId: string }>).detail.sessionId);
			window.addEventListener('open-session', onOpen);
			renderMenu();

			await openMenu();
			await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork to another worker…' }));

			// The click swaps the menu to the worker list instead of closing it.
			expect(screen.queryByRole('menuitem', { name: 'Fork chat' })).toBeNull();
			expect(screen.queryByRole('menuitem', { name: /Home server/ })).toBeNull();
			const laptop = screen.getByRole('menuitem', { name: /Laptop/ }) as HTMLButtonElement;
			expect(laptop.disabled).toBe(true);
			expect(laptop.textContent).toContain('offline');

			await fireEvent.click(screen.getByRole('menuitem', { name: /Workstation/ }));
			expect(mocks.forkSession).toHaveBeenCalledWith('session-a', undefined, 'dev-workstation');
			await vi.waitFor(() => expect(opened).toEqual(['forked-session']));
			expect(mocks.toastPush).toHaveBeenCalledWith('Chat forked to Workstation', { severity: 'success' });
			window.removeEventListener('open-session', onOpen);
		});

		it('offers this worker for a chat another worker runs', async () => {
			mocks.workerInstalls.set(INSTALLS);
			mocks.sessions.set([{ id: 'session-a', owner_device_id: 'dev-workstation', is_remote: true }]);
			renderMenu();

			await openMenu();
			await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork to another worker…' }));
			expect(screen.getByRole('menuitem', { name: /Home server/ })).toBeTruthy();
			expect(screen.queryByRole('menuitem', { name: /Workstation/ })).toBeNull();
		});

		it('says so when the fork was made but could not move', async () => {
			mocks.workerInstalls.set(INSTALLS);
			mocks.forkSession.mockResolvedValue({
				session_id: 'forked-session',
				move_error: "This session's project isn't checked out on Workstation yet.",
			});
			renderMenu();

			await openMenu();
			await fireEvent.click(screen.getByRole('menuitem', { name: 'Fork to another worker…' }));
			await fireEvent.click(screen.getByRole('menuitem', { name: /Workstation/ }));
			await vi.waitFor(() =>
				expect(mocks.toastPush).toHaveBeenCalledWith(
					"Chat forked, but it could not move to Workstation: This session's project isn't checked out on Workstation yet.",
					{ severity: 'warning' },
				),
			);
		});
	});

	it('deletes after ConfirmDialog confirm and resets the open chat', async () => {
		mocks.activeSession.set({ sessionId: 'session-a', title: 'Design review' });
		renderMenu();

		await openMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }));

		expect(screen.getByRole('dialog')).toBeTruthy();
		expect(screen.getByRole('heading', { name: 'Delete session' })).toBeTruthy();
		expect(mocks.deleteSession).not.toHaveBeenCalled();

		await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));

		expect(mocks.deleteSession).toHaveBeenCalledWith('session-a');
		await vi.waitFor(() => expect(mocks.newChat).toHaveBeenCalledOnce());
	});

	it('does not delete when ConfirmDialog is cancelled', async () => {
		renderMenu();

		await openMenu();
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Delete' }));
		expect(screen.getByRole('dialog')).toBeTruthy();

		await fireEvent.click(screen.getAllByRole('button', { name: 'Cancel' })[0]);

		expect(mocks.deleteSession).not.toHaveBeenCalled();
		expect(screen.queryByRole('dialog')).toBeNull();
	});

	describe('sheet variant (phone one-bar)', () => {
		const longTitle = 'Investigate why the Android worker bar flickers when the drawer opens on DeX';

		it('opens a sheet with the project, the whole title and the actions', async () => {
			renderMenu({ variant: 'sheet', title: longTitle, projectLabel: 'AI Shuffle' });
			await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
			const sheet = screen.getByRole('dialog', { name: 'Chat actions' });
			expect(sheet.parentElement?.parentElement).toBe(document.body);
			expect(sheet.textContent).toContain('AI Shuffle');
			expect(sheet.textContent).toContain(longTitle);
			for (const name of ['Rename chat', 'Fork chat', 'Delete']) {
				expect(screen.getByRole('button', { name }).querySelector('svg')).toBeTruthy();
			}
			// No transcript loaded for this chat: nothing to export yet.
			expect(screen.queryByRole('button', { name: 'Export for sharing (.md)' })).toBeNull();
			expect(screen.getByRole('button', { name: 'Chat actions' }).getAttribute('aria-expanded')).toBe('true');
			await fireEvent.click(screen.getByRole('button', { name: 'Close chat actions' }));
			expect(screen.queryByRole('dialog')).toBeNull();
		});

		it('closes on Escape and from the scrim', async () => {
			renderMenu({ variant: 'sheet' });
			await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
			await fireEvent.keyDown(window, { key: 'Escape' });
			expect(screen.queryByRole('dialog')).toBeNull();
			await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
			await fireEvent.click(document.querySelector('.stm-scrim')!);
			expect(screen.queryByRole('dialog')).toBeNull();
		});

		it('forks and deletes from the sheet', async () => {
			mocks.activeSession.set({ sessionId: 'session-a', title: 'Design review' });
			renderMenu({ variant: 'sheet' });
			await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
			await fireEvent.click(screen.getByRole('button', { name: 'Fork chat' }));
			expect(mocks.forkSession).toHaveBeenCalledWith('session-a');
			await fireEvent.click(screen.getByRole('button', { name: 'Chat actions' }));
			await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
			expect(screen.getByRole('heading', { name: 'Delete session' })).toBeTruthy();
			await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
			expect(mocks.deleteSession).toHaveBeenCalledWith('session-a');
		});
	});
	describe('every bound chat', () => {
		for (const variant of ['crumb', 'sheet'] as const) {
			const actionable = () =>
				variant === 'crumb'
					? screen.queryByRole('button', { name: 'Design review' })
					: screen.queryByRole('button', { name: 'Chat actions' });

			it(`${variant}: offers its actions at once, whoever is signed in`, async () => {
				mocks.auth.set({ status: null });
				renderMenu({ variant });
				await flush();
				expect(actionable()).toBeTruthy();
			});
		}
	});
});
