import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { flushSync, tick } from 'svelte';
import type { Writable } from 'svelte/store';
import { platform } from '$lib/stores/platform.svelte';

// The drawer hosts the real Sidebar in the app; here a stub exposes each of its
// navigation callbacks as a button, and the stores are plain writables.
vi.mock('$lib/components/layout/Sidebar.svelte', async () => ({
	default: (await import('./test-fixtures/SidebarStub.svelte')).default
}));
vi.mock('$lib/components/layout/SessionBreadcrumbs.svelte', async () => ({
	default: (await import('./test-fixtures/BreadcrumbsStub.svelte')).default
}));
vi.mock('$lib/components/layout/SessionTitleMenu.svelte', async () => ({
	default: (await import('./test-fixtures/TitleMenuStub.svelte')).default
}));
vi.mock('./ConnectedWorkerBar.svelte', async () => ({
	default: (await import('./test-fixtures/WorkerChipStub.svelte')).default
}));
vi.mock('$lib/stores/layout.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { activeView: writable(null) };
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: writable({ sessionId: null, title: '', messages: [], project: null }) };
});
vi.mock('$lib/stores/notifications', async () => {
	const { writable } = await import('svelte/store');
	return { unreadCount: writable(0) };
});
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { projects: writable([]) };
});

vi.mock('$lib/stores/hotkeyPreferences.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { hotkeyPreferences: writable({ globalSttEnabled: false }) };
});
vi.mock('$lib/services/globalStt', async () => {
	const { writable } = await import('svelte/store');
	return { globalSttState: writable({ isRecording: false }), triggerToggle: vi.fn() };
});
import { hotkeyPreferences } from '$lib/stores/hotkeyPreferences.svelte';
import { triggerToggle } from '$lib/services/globalStt';
import AppTopBar from './AppTopBar.svelte';
import { appHistory, followOverlays, resetAppHistoryForTests, type HistoryState } from '$lib/navigation/app-history.svelte';
import * as layoutStore from '$lib/stores/layout.svelte';
import * as sessionStore from '$lib/stores/active-session';
import * as notificationStore from '$lib/stores/notifications';
import * as appData from '$lib/stores/app-data.svelte';
import { needsYou } from '$lib/stores/needs-you.svelte';
import { openBroadcastDialog, closeBroadcastDialog } from '$lib/stores/broadcast-dialog.svelte';

const activeView = layoutStore.activeView as unknown as Writable<{ type: string } | null>;
const activeSession = sessionStore.activeSession as unknown as Writable<Record<string, unknown>>;
const unreadCount = notificationStore.unreadCount as unknown as Writable<number>;
const projects = appData.projects as unknown as Writable<{ id: string; name: string }[]>;
const hotkeys = hotkeyPreferences as unknown as Writable<{ globalSttEnabled: boolean }>;

function renderBar(extra: Record<string, unknown> = {}) {
	const props = {
		onNewSession: vi.fn(),
		onSettledOpenSession: vi.fn(),
		onOpenSession: vi.fn(),
		onOpenFeature: vi.fn(),
		...extra
	};
	return { props, ...render(AppTopBar, { props }) };
}

const menuButton = () => screen.getByRole('button', { name: /^Open menu/ });
/** The drawer stays mounted after first use; closed means absent or inert. */
const drawerClosed = () => {
	const drawer = document.getElementById('mobile-nav-drawer');
	return !drawer || drawer.getAttribute('aria-hidden') === 'true';
};

beforeEach(() => {
	resetAppHistoryForTests();
	activeView.set(null);
	activeSession.set({ sessionId: null, title: '', messages: [], project: null });
	unreadCount.set(0);
	projects.set([]);
	hotkeys.set({ globalSttEnabled: false });
	needsYou.ids = [];
	vi.mocked(triggerToggle).mockClear();
});

afterEach(() => cleanup());

describe('AppTopBar title', () => {
	it('falls back to the app name with no view and maps feature views to page titles', async () => {
		renderBar();
		expect(screen.getByText('AI Shuffle')).toBeTruthy();
		activeView.set({ type: 'settings' });
		await tick();
		expect(screen.getByText('Settings')).toBeTruthy();
		activeView.set({ type: 'board' });
		await tick();
		expect(screen.getByText('Chats')).toBeTruthy();
		activeView.set({ type: 'profile' });
		await tick();
		expect(screen.getByText('Agents')).toBeTruthy();
		for (const [type, title] of Object.entries({ 'file-browser': 'Files', notes: 'Notes', automations: 'Automations', project: 'Projects', prs: 'Pull requests', stats: 'Stats', docs: 'Docs', terminal: 'Terminal' })) {
			activeView.set({ type });
			await tick();
			expect(screen.getByText(title)).toBeTruthy();
		}
		// MCP servers moved into Settings (#1684).
		activeView.set({ type: 'mcp' });
		await tick();
		expect(screen.getByText('Settings')).toBeTruthy();
		activeView.set({ type: 'unknown-view' });
		await tick();
		expect(screen.getByText('AI Shuffle')).toBeTruthy();
	});
});

describe('AppTopBar New chat', () => {
	const newChat = () => screen.queryByRole('button', { name: 'New chat' });
	const chat = { sessionId: 's-1', title: 'Fix login', messages: [{ role: 'user', content: 'hi' }], project: null };

	it('is on every chat, and on nothing else', async () => {
		const { props } = renderBar();
		expect(newChat()).toBeNull();
		activeView.set({ type: 'session' });
		await tick();
		// An empty new chat needs no New chat.
		expect(newChat()).toBeNull();
		activeSession.set(chat);
		await tick();
		await fireEvent.click(newChat()!);
		expect(props.onNewSession).toHaveBeenCalledOnce();
		activeView.set({ type: 'notes' });
		await tick();
		expect(newChat()).toBeNull();
	});

	it('opens a new chat when the open one is settled, and Undo reopens it only while that new chat is empty', async () => {
		const { props } = renderBar();
		activeView.set({ type: 'session' });
		const settle = async () => {
			activeSession.set(chat);
			await tick();
			await fireEvent.click(screen.getByRole('button', { name: 'Stub settle and undo' }));
		};
		props.onNewSession.mockImplementation(() => activeSession.set({ sessionId: null, title: '', messages: [], project: null }));
		await settle();
		await waitFor(() => expect(props.onOpenSession).toHaveBeenCalledExactlyOnceWith('s-1'));
		props.onNewSession.mockImplementation(() => activeSession.set({ ...chat, sessionId: 's-2' }));
		await settle();
		await new Promise((r) => setTimeout(r, 5));
		expect(props.onOpenSession).toHaveBeenCalledOnce();
	});
});

describe('AppTopBar waiting chats', () => {
	it("keeps New chat's place empty in a new chat, so the pill never slides under the thumb", async () => {
		const { container } = renderBar();
		const after = () => [...container.querySelector('.tb-waiting')!.parentElement!.children].at(-1)!;
		activeView.set({ type: 'session' });
		activeSession.set({ sessionId: 's-1', title: 'Fix login', messages: [{}], project: null });
		needsYou.ids = ['s-8', 's-9'];
		await tick();
		expect(after().getAttribute('aria-label')).toBe('New chat');
		activeSession.set({ sessionId: null, title: '', messages: [], project: null });
		await tick();
		expect(after().className).toContain('tb-slot');
		expect(after().getAttribute('aria-hidden')).toBe('true');
		needsYou.ids = [];
		await tick();
		expect(container.querySelector('.tb-slot')).toBeNull();
	});

	it('names what waits on the menu, and opens the one chat waiting elsewhere', async () => {
		const { props, container } = renderBar();
		expect(container.querySelector('.tb-badge, .tb-dot')).toBeNull();
		unreadCount.set(2);
		await tick();
		expect(screen.getByRole('button', { name: 'Open menu (2 unread notifications)' }).querySelector('.tb-dot')).toBeTruthy();
		needsYou.ids = ['s-9'];
		await tick();
		const menu = screen.getByRole('button', { name: 'Open menu (1 chat needs you, 2 unread notifications)' });
		expect(menu.querySelector('.tb-badge')?.textContent).toBe('1');
		expect(menu.querySelector('.tb-dot')).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: '1 chat needs you' }));
		expect(props.onOpenSession).toHaveBeenCalledWith('s-9');
		expect(drawerClosed()).toBe(true);
	});

	it('leaves the open chat out, and opens the drawer when several wait', async () => {
		const { props } = renderBar();
		activeView.set({ type: 'session' });
		activeSession.set({ sessionId: 's-1', title: 'Fix login', messages: [], project: null });
		needsYou.ids = ['s-1'];
		await tick();
		expect(screen.queryByRole('button', { name: /needs? you$/ })).toBeNull();
		needsYou.ids = ['s-1', 's-8', 's-9'];
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: '2 chats need you' }));
		expect(drawerClosed()).toBe(false);
		expect(props.onOpenSession).not.toHaveBeenCalled();
	});
});

describe('AppTopBar drawer', () => {
	it('mounts the sidebar, drawer still closed, when the palette opens "Message all active chats"', async () => {
		// The dialog lives in the sidebar; before the drawer's first use there is none.
		renderBar();
		expect(screen.queryByTestId('sidebar')).toBeNull();
		openBroadcastDialog();
		flushSync();
		await tick();
		expect(screen.getByTestId('sidebar')).toBeTruthy();
		expect(drawerClosed()).toBe(true);
		closeBroadcastDialog();
	});

	it('closes from the overlay (tap and Enter) and from Escape', async () => {
		renderBar();
		await fireEvent.click(menuButton());
		const overlays = screen.getAllByRole('button', { name: 'Close menu' });
		const overlay = overlays.find((el) => el.classList.contains('drawer-overlay'))!;
		await fireEvent.click(overlay);
		expect(drawerClosed()).toBe(true);

		await fireEvent.click(menuButton());
		const overlay2 = screen.getAllByRole('button', { name: 'Close menu' }).find((el) => el.classList.contains('drawer-overlay'))!;
		await fireEvent.keyDown(overlay2, { key: 'Enter' });
		expect(drawerClosed()).toBe(true);

		await fireEvent.click(menuButton());
		await fireEvent.keyDown(window, { key: 'Escape' });
		await waitFor(() => expect(drawerClosed()).toBe(true));
	});

	it('a double tap on the X does not press what the drawer covered', async () => {
		platform.set('mobile');
		renderBar();
		await fireEvent.click(menuButton());
		const x = screen.getAllByRole('button', { name: 'Close menu' }).find((el) => el.classList.contains('drawer-close'))!;
		const touch = (el: HTMLElement) => {
			const press = new MouseEvent('pointerdown', { bubbles: true });
			Object.defineProperty(press, 'pointerType', { value: 'touch' });
			el.dispatchEvent(press);
		};
		touch(x);
		await fireEvent.click(x);
		expect(drawerClosed()).toBe(true);
		touch(menuButton());
		menuButton().dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, detail: 1 }));
		await tick();
		expect(drawerClosed()).toBe(true);
	});

	it('stays open when something in the sidebar claims the Escape', async () => {
		renderBar();
		await fireEvent.click(menuButton());
		// The Sidebar listens on window as well, and attaches after this bar.
		const claim = (e: KeyboardEvent) => e.preventDefault();
		window.addEventListener('keydown', claim);
		await fireEvent.keyDown(window, { key: 'Escape' });
		await new Promise((r) => setTimeout(r, 5));
		window.removeEventListener('keydown', claim);
		expect(drawerClosed()).toBe(false);
	});

	it('closes the drawer before running each navigation action with its arguments', async () => {
		const { props } = renderBar();
		const cases: [string, () => void][] = [
			['Stub new session', () => expect(props.onNewSession).toHaveBeenCalledTimes(1)],
			['Stub settled session', () => expect(props.onSettledOpenSession).toHaveBeenCalledTimes(1)],
			['Stub open session', () => expect(props.onOpenSession).toHaveBeenCalledWith('s-2')],
			['Stub open settings', () => expect(props.onOpenFeature).toHaveBeenCalledWith('settings')]
		];
		for (const [label, check] of cases) {
			await fireEvent.click(menuButton());
			await fireEvent.click(screen.getByRole('button', { name: label }));
			expect(drawerClosed()).toBe(true);
			check();
		}
	});

	it('stays open under search, and closes once a result is picked', async () => {
		const onOpenSpotlight = vi.fn();
		renderBar({ onOpenSpotlight });
		await fireEvent.click(menuButton());
		await fireEvent.click(screen.getByRole('button', { name: 'Stub spotlight' }));
		expect(drawerClosed()).toBe(false);
		onOpenSpotlight.mock.calls[0][0]();
		await tick();
		expect(drawerClosed()).toBe(true);
	});

	it('closes when a notification opens a session through the shared open-session event', async () => {
		renderBar();
		await fireEvent.click(menuButton());
		await fireEvent.click(screen.getByRole('button', { name: 'Stub notification' }));
		expect(drawerClosed()).toBe(true);
	});
});

describe('AppTopBar drawer lifecycle', () => {
	it('pushes a history entry on open, closes on Back, and pops its own entry when closed in the app', async () => {
		const nav = await import('$app/navigation');
		const { page } = await import('$app/state');
		const push = vi.spyOn(nav, 'pushState').mockImplementation(async (_url, state) => {
			page.state = state as Record<string, unknown>;
		});
		const back = vi.spyOn(history, 'back').mockImplementation(() => {
			page.state = {};
		});
		try {
			renderBar();
			await fireEvent.click(menuButton());
			await appHistory.settled();
			expect(push).toHaveBeenCalledTimes(1);
			expect(page.state.mobileDrawer).toBe(true);

			// System Back: the router drops our entry and the page replays it, as AppPage does.
			page.state = {};
			followOverlays(page.state as HistoryState);
			await tick();
			expect(drawerClosed()).toBe(true);
			expect(back).not.toHaveBeenCalled();

			// Closed from inside the app: our entry is popped exactly once.
			await fireEvent.click(menuButton());
			await appHistory.settled();
			await fireEvent.keyDown(window, { key: 'Escape' });
			await waitFor(() => expect(drawerClosed()).toBe(true));
			await appHistory.settled();
			expect(back).toHaveBeenCalledTimes(1);
			expect(drawerClosed()).toBe(true);
		} finally {
			push.mockRestore();
			back.mockRestore();
			page.state = {};
		}
	});
});

describe('AppTopBar drawer swipe', () => {
	// Event time in ms; each swipe step advances it by `stepMs`.
	let clock = 0;
	let stepMs = 16;
	function touch(target: Element, type: string, x: number, y = 100) {
		const t = { identifier: 1, clientX: x, clientY: y, target } as unknown as Touch;
		const list = type === 'touchend' ? [] : [t];
		const event = new Event(type, { bubbles: true, cancelable: true }) as TouchEvent;
		Object.defineProperty(event, 'touches', { value: list });
		Object.defineProperty(event, 'changedTouches', { value: [t] });
		Object.defineProperty(event, 'timeStamp', { value: (clock += stepMs) });
		target.dispatchEvent(event);
		return event;
	}

	function swipe(target: Element, from: number, to: number) {
		touch(target, 'touchstart', from);
		const steps = 6;
		for (let i = 1; i <= steps; i++) touch(target, 'touchmove', from + ((to - from) * i) / steps);
		touch(target, 'touchend', to);
	}

	beforeEach(() => {
		Object.defineProperty(window, 'innerWidth', { configurable: true, value: 400 });
		stepMs = 16;
	});

	it('opens on a long right swipe across the main screen', async () => {
		renderBar();
		const main = document.createElement('div');
		document.body.append(main);
		swipe(main, 20, 260);
		await tick();
		expect(drawerClosed()).toBe(false);
		main.remove();
	});

	it('does not open from a text field', async () => {
		renderBar();
		const field = document.createElement('textarea');
		document.body.append(field);
		swipe(field, 20, 300);
		await tick();
		expect(drawerClosed()).toBe(true);
		field.remove();
	});

	it('closes on a left swipe inside the drawer, but not from a session row', async () => {
		renderBar();
		await fireEvent.click(menuButton());
		await tick();
		const drawer = document.getElementById('mobile-nav-drawer')!;
		const row = document.createElement('div');
		row.setAttribute('data-session-card', '');
		drawer.querySelector('[data-testid="sidebar"]')!.append(row);
		swipe(row, 300, 40);
		await tick();
		expect(drawerClosed()).toBe(false);

		swipe(screen.getByTestId('sidebar'), 300, 40);
		await tick();
		expect(drawerClosed()).toBe(true);
	});
});
