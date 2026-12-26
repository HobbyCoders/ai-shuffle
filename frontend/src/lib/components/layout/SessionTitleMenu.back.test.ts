/**
 * The phone's title sheet and Android Back: the Delete question and the rename
 * field are steps of their own, so Back leaves them and keeps what is under them.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { page } from '$app/state';
import { mocks } from './session-menu-test-mocks';

type Entry = Record<string, unknown>;
const h = vi.hoisted(() => ({ stack: [] as Record<string, unknown>[], index: 0 }));

vi.mock('$app/navigation', async () => {
	const { page } = await import('$app/state');
	return {
		pushState: async (_url: string, state: Entry) => {
			h.stack = [...h.stack.slice(0, h.index + 1), state];
			h.index = h.stack.length - 1;
			page.state = state as App.PageState;
		},
		replaceState: async (_url: string, state: Entry) => {
			h.stack[h.index] = state;
			page.state = state as App.PageState;
		}
	};
});
vi.mock('$lib/stores/auth.svelte', () => ({ auth: mocks.auth }));
vi.mock('$lib/stores/app-data.svelte', () => ({
	appData: { deleteSession: mocks.deleteSession, renameSession: mocks.renameSession, loadSessions: mocks.loadSessions, setSessionActive: mocks.setSessionActive },
	sessions: mocks.sessions,
}));
vi.mock('$lib/api/client', () => ({ forkSession: mocks.forkSession, getErrorMessage: (_: unknown, fallback: string) => fallback }));

import SessionTitleMenu from './SessionTitleMenu.svelte';
import { appHistory, followOverlays, resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { openHeaderDropdown } from '$lib/stores/header-dropdowns';

const land = (index: number) => {
	h.index = Math.max(0, index);
	page.state = h.stack[h.index] as App.PageState;
};
/** The reader's Back, as AppPage's follower hears it. */
function browserBack() {
	land(h.index - 1);
	followOverlays(page.state as Entry);
}
async function settled() {
	await new Promise((r) => setTimeout(r, 0));
	await appHistory.settled();
}
const question = () => screen.queryByRole('dialog', { name: 'Delete chat' });
async function askToDelete() {
	await fireEvent.click(screen.getByRole('button', { name: /^Chat actions: / }));
	await settled();
	await fireEvent.click(screen.getByRole('button', { name: 'More' }));
	await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
	await waitFor(() => expect(question()).not.toBeNull());
	await settled();
}

beforeEach(() => {
	vi.clearAllMocks();
	resetAppHistoryForTests();
	platform.set('mobile');
	h.stack = [{ chatSession: 'chat-a' }, { chatSession: 'chat-b' }];
	land(1);
	openHeaderDropdown.set(null);
	mocks.auth.set({ status: { is_admin: true } });
	mocks.activeSession.set({ sessionId: 'chat-b', title: 'Chat B' });
	mocks.sessions.set([]);
	mocks.workerInstalls.set(null);
	mocks.refreshWorkerPresence.mockResolvedValue(undefined);
	mocks.deleteSession.mockResolvedValue(undefined);
	vi.spyOn(history, 'back').mockImplementation(() => void setTimeout(() => land(h.index - 1), 0));
	vi.spyOn(history, 'go').mockImplementation((by = 0) => void setTimeout(() => land(h.index + by), 0));
});
afterEach(async () => {
	cleanup();
	// A sheet that goes away open pops its entry a little later: here, not in the next test.
	await settled();
	platform.set('desktop');
	openHeaderDropdown.set(null);
	vi.restoreAllMocks();
});

describe('the title sheet’s Delete question and Back', () => {
	it('Back cancels the question and stays on the chat', async () => {
		render(SessionTitleMenu, { props: { title: 'Chat B', sessionId: 'chat-b', variant: 'sheet' } });
		await askToDelete();
		expect(h.stack[h.index].chatSession).toBe('chat-b');
		browserBack();
		await waitFor(() => expect(question()).toBeNull());
		await settled();
		expect(h.stack[h.index]).toEqual({ chatSession: 'chat-b' });
		expect(mocks.deleteSession).not.toHaveBeenCalled();
	});

	it('Cancel gives its Back step back', async () => {
		render(SessionTitleMenu, { props: { title: 'Chat B', sessionId: 'chat-b', variant: 'sheet' } });
		await askToDelete();
		await fireEvent.click(screen.getByText('Cancel', { selector: 'button' }));
		await settled();
		expect(h.index).toBe(1);
	});

	it('goes when another chat opens under it, instead of naming that one', async () => {
		const view = render(SessionTitleMenu, { props: { title: 'Chat B', sessionId: 'chat-b', variant: 'sheet' } });
		await askToDelete();
		await view.rerender({ title: 'Chat A', sessionId: 'chat-a' });
		await waitFor(() => expect(question()).toBeNull());
		expect(mocks.deleteSession).not.toHaveBeenCalled();
	});
});

describe('the title sheet’s More and Back', () => {
	it('Back closes More first, then the sheet', async () => {
		render(SessionTitleMenu, { props: { title: 'Chat B', sessionId: 'chat-b', variant: 'sheet' } });
		await fireEvent.click(screen.getByRole('button', { name: /^Chat actions: / }));
		await settled();
		await fireEvent.click(screen.getByRole('button', { name: 'More' }));
		browserBack();
		await waitFor(() => expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull());
		await settled();
		expect(screen.getByRole('button', { name: 'More' }).getAttribute('aria-expanded')).toBe('false');
		browserBack();
		await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Chat actions' })).toBeNull());
		await settled();
		expect(h.stack[h.index]).toEqual({ chatSession: 'chat-b' });
	});
});

describe('the title sheet’s rename field and Back', () => {
	it('Back leaves the field and keeps the sheet, then closes the sheet', async () => {
		render(SessionTitleMenu, { props: { title: 'Chat B', sessionId: 'chat-b', variant: 'sheet' } });
		await fireEvent.click(screen.getByRole('button', { name: /^Chat actions: / }));
		await settled();
		await fireEvent.click(screen.getByRole('button', { name: /^Rename/ }));
		await waitFor(() => expect(screen.queryByRole('textbox')).not.toBeNull());
		await settled();
		browserBack();
		await waitFor(() => expect(screen.queryByRole('textbox')).toBeNull());
		await settled();
		expect(screen.queryByRole('button', { name: /^Rename/ })).not.toBeNull();
		expect(mocks.renameSession).not.toHaveBeenCalled();
		browserBack();
		await waitFor(() => expect(screen.queryByRole('button', { name: /^Rename/ })).toBeNull());
		await settled();
		expect(h.stack[h.index]).toEqual({ chatSession: 'chat-b' });
	});
});
