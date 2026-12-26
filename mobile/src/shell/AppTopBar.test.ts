import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Writable } from 'svelte/store';

vi.mock('$lib/components/layout/SessionBreadcrumbs.svelte', async () => ({
	default: (await import('./test-fixtures/BreadcrumbsStub.svelte')).default
}));
vi.mock('$lib/components/layout/SessionTitleMenu.svelte', async () => ({
	default: (await import('./test-fixtures/TitleMenuStub.svelte')).default
}));
vi.mock('$lib/stores/layout.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { activeView: writable(null) };
});
vi.mock('$lib/stores/active-session', async () => {
	const { writable } = await import('svelte/store');
	return { activeSession: writable({ sessionId: null, title: '', messages: [], project: null }) };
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
import AppTopBar from './AppTopBar.svelte';
import * as layoutStore from '$lib/stores/layout.svelte';
import * as sessionStore from '$lib/stores/active-session';
import { needsYou } from '$lib/stores/needs-you.svelte';

const activeView = layoutStore.activeView as unknown as Writable<{ type: string } | null>;
const activeSession = sessionStore.activeSession as unknown as Writable<Record<string, unknown>>;
const empty = { sessionId: null, title: '', messages: [], project: null };
const chat = { sessionId: 's-1', title: 'Fix login', messages: [{ role: 'user', content: 'hi' }], project: null };

function renderBar(notable: string | null = null) {
	const props = {
		onNewChat: vi.fn(),
		onHome: vi.fn(),
		worker: { label: 'Connected to Home server', notable, labelId: 'worker', onOpen: vi.fn() }
	};
	return { props, ...render(AppTopBar, { props }) };
}

beforeEach(() => {
	activeView.set({ type: 'session' });
	activeSession.set(empty);
	needsYou.ids = [];
});
afterEach(() => cleanup());

describe('AppTopBar on a page', () => {
	it('names the page in large type, with no Back of its own: that is at the thumb', async () => {
		renderBar();
		for (const [type, title] of Object.entries({
			settings: 'Settings', profile: 'Agents', 'file-browser': 'Files', notes: 'Notes', automations: 'Automations', project: 'Projects',
			prs: 'Pull requests', stats: 'Stats', docs: 'Docs', terminal: 'Terminal', mcp: 'Settings', 'unknown-view': 'AI Shuffle'
		})) {
			activeView.set({ type });
			await tick();
			expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(title);
			expect(screen.queryByRole('button', { name: /Back to chats|New chat/ })).toBeNull();
		}
	});
});

describe('AppTopBar in a chat', () => {
	it('goes back to the chats, and says how many others wait there', async () => {
		const { props } = renderBar();
		activeSession.set(chat);
		// The open chat itself is not counted.
		needsYou.ids = ['s-1'];
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Back to chats' }));
		expect(props.onHome).toHaveBeenCalledOnce();
		needsYou.ids = ['s-1', 's-9'];
		await tick();
		expect(screen.getByRole('button', { name: 'Back to chats (1 chat needs you)' }).textContent?.trim()).toBe('1');
		needsYou.ids = ['s-1', 's-8', 's-9'];
		await tick();
		expect(screen.getByRole('button', { name: 'Back to chats (2 chats need you)' })).toBeTruthy();
	});

	it('offers New chat, but not on an empty new chat', async () => {
		const { props } = renderBar();
		expect(screen.queryByRole('button', { name: 'New chat' })).toBeNull();
		activeSession.set(chat);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
		expect(props.onNewChat).toHaveBeenCalledOnce();
	});

	it('goes home when the open chat is settled from its actions', async () => {
		const { props } = renderBar();
		activeSession.set(chat);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Stub settle' }));
		expect(props.onHome).toHaveBeenCalledOnce();
	});

	it('shows the worker only when there is something to say about it', async () => {
		activeSession.set(chat);
		const { container } = renderBar();
		expect(container.querySelector('.tb-sub')).toBeNull();
		cleanup();
		const { container: away, props } = renderBar('Home server is offline');
		expect(away.querySelector('.tb-sub')?.textContent).toBe('Home server is offline');
		activeSession.set(empty);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Home server is offline' }));
		expect(props.worker.onOpen).toHaveBeenCalledOnce();
	});
});
