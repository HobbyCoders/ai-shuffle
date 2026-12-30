import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Writable } from 'svelte/store';

vi.mock('$lib/components/layout/Sidebar.svelte', async () => ({
	default: (await import('./test-fixtures/SidebarStub.svelte')).default
}));
vi.mock('$lib/components/layout/MainPanel.svelte', async () => ({
	default: (await import('./test-fixtures/MainPanelStub.svelte')).default
}));
vi.mock('$lib/components/layout/SessionBreadcrumbs.svelte', async () => ({
	default: (await import('./test-fixtures/BreadcrumbsStub.svelte')).default
}));
vi.mock('$lib/components/layout/SessionTitleMenu.svelte', async () => ({
	default: (await import('./test-fixtures/TitleMenuStub.svelte')).default
}));
vi.mock('$lib/api/installs', () => ({
	listInstalls: vi.fn().mockResolvedValue({ installs: [
		{ id: 'pc', device_name: 'DesktopWorker', base_url: 'https://pc.test', platform: null, version: null, capabilities: {}, last_seen: null, online: true, is_self: true }
	], self_instance_id: 'pc' })
}));
vi.mock('$lib/stores/layout.svelte', async () => {
	const { writable } = await import('svelte/store');
	return {
		activeView: writable({ type: 'session' }),
		layout: { setSidebarOverlay: vi.fn(), openFeaturePage: vi.fn() },
		viewOwnsPanel: (type?: string | null) => !!type && type !== 'session' && type !== 'board'
	};
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return {
		activeSession: writable({ sessionId: 's-1', title: 'Fix login', messages: [{}], project: null }),
		streamingSessions: writable(new Map())
	};
});
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { appData: { current: { sessions: [] } }, projects: writable([]), profiles: writable([]), sessions: writable([]), sessionListStatus: writable('loading') };
});
// Going home changes the screen at once; the history walk behind it is tested in lib/navigation.
vi.mock('$lib/services/session-navigation', async () => {
	const { phoneHome } = await import('$lib/navigation/phone-home.svelte');
	return {
		goHome: vi.fn(() => { phoneHome.open = true; }),
		pushNewChatHistory: vi.fn(() => { phoneHome.open = false; }),
		stepBack: vi.fn()
	};
});

import { platform } from '$lib/stores/platform.svelte';
import { phoneHome } from '$lib/navigation/phone-home.svelte';
import { goHome, stepBack } from '$lib/services/session-navigation';
import { notify } from '$lib/stores/notifications';
import * as appData from '$lib/stores/app-data.svelte';
import * as layoutStore from '$lib/stores/layout.svelte';
import MobileAppLayout from './MobileAppLayout.svelte';

const activeView = layoutStore.activeView as unknown as Writable<{ type: string }>;

function renderShell() {
	const props = {
		isAdmin: true,
		onNewSession: vi.fn(),
		onSettledOpenSession: vi.fn(),
		onOpenSession: vi.fn(() => { phoneHome.open = false; }),
		onOpenFeature: vi.fn(),
		onOpenSpotlight: vi.fn()
	};
	const { container, unmount } = render(MobileAppLayout, { props });
	const layer = (name: string) => container.querySelector<HTMLElement>(`.${name}-layer`)!;
	return { props, unmount, container, home: layer('home'), page: layer('page') };
}

beforeEach(() => {
	platform.set('mobile');
	phoneHome.open = true;
	activeView.set({ type: 'session' });
	vi.mocked(goHome).mockClear();
	vi.mocked(stepBack).mockClear();
});
afterEach(() => {
	cleanup();
	phoneHome.open = false;
	platform.set('desktop');
});

describe('the phone shell', () => {
	it('shows home or the page, never both, and takes focus along', async () => {
		const { home, page } = renderShell();
		expect([home.inert, page.inert]).toEqual([false, true]);
		screen.getByText('Fix login', { selector: '.title' }).parentElement!.focus();
		await fireEvent.click(screen.getByText('Fix login', { selector: '.title' }));
		expect([home.inert, page.inert]).toEqual([true, false]);
		const back = screen.getByRole('button', { name: 'Back to chats' });
		await waitFor(() => expect(document.activeElement).toBe(back));
		await fireEvent.click(back);
		expect([home.inert, page.inert]).toEqual([false, true]);
		await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'All quiet' })));
	});

	it('starts a new chat from "Ask anything" with the field ready to type in', async () => {
		const { props } = renderShell();
		await fireEvent.click(screen.getByRole('button', { name: 'Ask anything' }));
		expect(props.onNewSession).toHaveBeenCalledOnce();
		expect(phoneHome.open).toBe(false);
		await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Message' })));
	});

	it('has menu and search at the thumb on home, Back and menu on a page, and neither in a chat', async () => {
		const { props, page } = renderShell();
		await fireEvent.click(screen.getByRole('button', { name: 'Search' }));
		expect(props.onOpenSpotlight).toHaveBeenCalledOnce();
		await fireEvent.click(screen.getByRole('button', { name: 'Open menu' }));
		await fireEvent.click(await screen.findByRole('button', { name: 'Projects' }));
		expect(props.onOpenFeature).toHaveBeenCalledWith('project');
		phoneHome.open = false;
		await tick();
		expect(page.querySelector('[data-thumb-bar]')).toBeNull();
		activeView.set({ type: 'project' });
		await tick();
		expect(page.querySelector('[data-thumb-bar="page"] [aria-label="Open menu"]')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Back' }));
		expect(stepBack).toHaveBeenCalledOnce();
	});

	it('offers Undo in the bar while the notice lasts', async () => {
		renderShell();
		const undo = vi.fn();
		notify.banner('Removed notes.txt.', { persist: false, action: { label: 'Undo', onClick: undo } });
		await tick();
		expect(screen.queryByRole('button', { name: 'Ask anything' })).toBeNull();
		await fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
		expect(undo).toHaveBeenCalledOnce();
		expect(screen.getByRole('button', { name: 'Ask anything' })).toBeTruthy();
	});
});

describe('the swipe home', () => {
	let clock = 0;
	function touch(target: Element, type: string, x: number, y = 100) {
		const t = { identifier: 1, clientX: x, clientY: y, target } as unknown as Touch;
		const event = new Event(type, { bubbles: true, cancelable: true }) as TouchEvent;
		Object.defineProperty(event, 'touches', { value: type === 'touchend' ? [] : [t] });
		Object.defineProperty(event, 'timeStamp', { value: (clock += 40) });
		target.dispatchEvent(event);
	}
	function drag(target: Element, from: number, to: number) {
		touch(target, 'touchstart', from);
		for (let i = 1; i <= 6; i++) touch(target, 'touchmove', from + ((to - from) * i) / 6);
	}

	beforeEach(() => {
		Object.defineProperty(window, 'innerWidth', { configurable: true, value: 400 });
		phoneHome.open = false;
	});

	it('takes the page along with the finger, and goes home once far enough', async () => {
		const { page } = renderShell();
		const at = screen.getByTestId('transcript');
		drag(at, 20, 260);
		await tick();
		expect(page.style.transform).toBe('translateX(240px)');
		expect(goHome).not.toHaveBeenCalled();
		touch(at, 'touchend', 260);
		await tick();
		expect(goHome).toHaveBeenCalledOnce();
		expect(page.style.transform).toBe('');
	});

	it('stays for a short drag, a left swipe, a scroll, or a touch in a field', async () => {
		renderShell();
		const at = screen.getByTestId('transcript');
		for (const [target, from, to] of [[at, 20, 60], [at, 300, 40], [screen.getByRole('textbox', { name: 'Message' }), 20, 300]] as const) {
			drag(target, from, to);
			touch(target, 'touchend', to);
		}
		touch(at, 'touchstart', 100, 100);
		touch(at, 'touchmove', 110, 300);
		touch(at, 'touchmove', 390, 300);
		touch(at, 'touchend', 390, 300);
		await tick();
		expect(goHome).not.toHaveBeenCalled();
	});
});

describe('the phone shell in the Android app', () => {
	type TestWindow = Window & { shuffleShell?: unknown };
	const postMessage = vi.fn();
	afterEach(() => {
		delete window.__SHUFFLE_MOBILE__;
		delete (window as TestWindow).shuffleShell;
	});

	it('tells the app to hide its own worker bar for as long as the shell is there, and names the worker to a chat', async () => {
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities: ['worker-switch'] } };
		(window as TestWindow).shuffleShell = { postMessage };
		const posted = () => postMessage.mock.calls.map(([raw]) => JSON.parse(raw));
		const { unmount } = renderShell();
		// The menu names it even when there is only one: the way to add another. Home does not repeat it.
		await fireEvent.click(screen.getByRole('button', { name: 'Open menu' }));
		const menu = screen.getByRole('dialog', { name: 'Places' });
		const named = await within(menu).findByRole('button', { name: 'Connected to DesktopWorker. Switch worker' });
		expect(named.textContent?.trim()).toBe('DesktopWorker');
		expect(screen.getAllByRole('button', { name: /Switch worker/, hidden: true })).toEqual([named]);
		await fireEvent.click(within(menu).getByRole('button', { name: 'Close menu' }));
		phoneHome.open = false;
		await tick();
		const described = screen.getByRole('button', { name: 'Chat actions' }).getAttribute('aria-describedby')!;
		expect(document.getElementById(described)?.textContent).toBe('Connected to DesktopWorker');
		await fireEvent.click(screen.getByRole('button', { name: 'Connected to DesktopWorker', hidden: false }));
		expect(await screen.findByRole('dialog', { name: 'Workers' })).toBeTruthy();
		activeView.set({ type: 'notes' });
		await tick();
		expect(posted()).toEqual([{ type: 'worker-bar', shown: true }]);
		unmount();
		expect(posted().at(-1)).toEqual({ type: 'worker-bar', shown: false });
	});

	it('says the page is ready once, when home has its list and not before', async () => {
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://pc.test', token: 'shc_test', native: { platform: 'android', bridge: 1, capabilities: ['worker-list'] } };
		(window as TestWindow).shuffleShell = { postMessage };
		const ready = () => postMessage.mock.calls.filter(([raw]) => JSON.parse(raw).type === 'ui-ready').length;
		const { sessionListStatus } = appData as unknown as { sessionListStatus: Writable<string> };
		renderShell();
		await new Promise((resolve) => setTimeout(resolve, 80));
		expect(ready()).toBe(0);
		sessionListStatus.set('ready');
		await waitFor(() => expect(ready()).toBe(1));
		sessionListStatus.set('loading');
		await tick();
		sessionListStatus.set('ready');
		await new Promise((resolve) => setTimeout(resolve, 80));
		expect(ready()).toBe(1);
	});
});
