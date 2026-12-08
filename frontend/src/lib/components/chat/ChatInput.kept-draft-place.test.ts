import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import ChatInput from './ChatInput.svelte';
import { activeSession } from '$lib/stores/active-session';
import { api } from '$lib/api/client';
import { appData } from '$lib/stores/app-data.svelte';
import { auth } from '$lib/stores/auth.svelte';
import { composerPreferences } from '$lib/stores/composer-preferences';
import { notifications, notify } from '$lib/stores/notifications';
import '$lib/test-stubs/composer-dom';

// A kept New Chat draft comes back in the place it was typed for, before this
// worker's catalog has judged that place. Its first send waits for the catalog
// and the ordinary reconciliation: a local copy gone here must not go out as a
// stale project ID ("Project not found"), and a removed project never sends.
const posts: string[] = [];
vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
		const url = String(input);
		if ((init?.method ?? 'GET') === 'POST') posts.push(url);
		const data = url.includes('/auth/status')
			? { authenticated: true, has_any_credential: true, onboarding_complete: true }
			: url.includes('/commands') ? { commands: [] } : [];
		return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
	}));
});
Object.defineProperties(Range.prototype, {
	getClientRects: { configurable: true, value: () => [] },
	getBoundingClientRect: { configurable: true, value: () => new DOMRect() }
});

const TEXT = 'for the shared repo ';
// Typed text with a staged attachment chip.
const DRAFT = JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: [
	{ type: 'text', text: TEXT },
	{ type: 'fileChip', attrs: { path: 'notes.txt', fullPath: '/uploads/notes.txt', filename: 'notes.txt', type: 'file' } }
] }] });
const WORKER_B = { id: 'worker-b', name: 'Worker B' };
type CatalogRow = { project_v2_id: string; local_project_id: string | null; remote_only: boolean; origin: string };
const ON_B: CatalogRow = { project_v2_id: 'repo', local_project_id: null, remote_only: true, origin: 'https://example.com/repo' };
const REMOVED = "This draft's project is no longer available. Choose a project, or continue without one, then send again.";
const REMOVED_ATTACH = "This draft's project is no longer available. Choose a project, then attach the file again.";
const UNCHECKED = "Projects didn't load, so this draft's project couldn't be checked. Choose its project again, then send.";

const catalog = { loaded: false, failed: false, incomplete: false };
let answer!: () => void;
let sends: MockInstance;
let sentTo: { project: string; projectV2Id: string | null; deviceIntent: unknown }[];
const notices = () => notifications.current.live.filter(n => n.surface === 'banner').map(n => n.message);
const dismissBanners = () => { for (const n of notifications.current.live) notify.dismissLive(n.id); };

/** Put a New Chat draft in `place`, then leave and reopen New Chat: the kept draft comes back in it. */
function keepDraftIn(place: { project: string; projectV2Id: string | null; deviceIntent: typeof WORKER_B | null }) {
	activeSession.newChat();
	Object.assign(activeSession.current, { sessionId: null, mode: 'code', profile: 'coding', worktreeIntent: 'local', error: null, worktreeError: null, ...place });
	activeSession.setDraft(DRAFT);
	activeSession.newChat();
	expect(activeSession.current).toMatchObject({ sessionId: null, ...place });
}

/** The catalog answers: this worker's own list and the cluster's. */
function catalogAnswers(projects: { id: string }[], clusterProjects: CatalogRow[], flags: { failed?: boolean; incomplete?: boolean } = {}) {
	Object.assign(appData.current, { projects, clusterProjects });
	Object.assign(catalog, { loaded: true, failed: !!flags.failed, incomplete: !!flags.incomplete });
	answer();
}

async function submit() {
	const view = render(ChatInput);
	const editor = view.container.querySelector<HTMLElement>('.tiptap')!;
	await waitFor(() => expect(editor.querySelector('[data-file-chip]')).toBeTruthy());
	await fireEvent.submit(view.container.querySelector('form')!);
	return { ...view, editor };
}

beforeEach(async () => {
	posts.length = 0;
	sessionStorage.clear();
	Object.assign(catalog, { loaded: false, failed: false, incomplete: false });
	Object.assign(appData.current, { projects: [{ id: 'local-clone' }], clusterProjects: [] });
	vi.spyOn(appData, 'projectCatalogLoaded', 'get').mockImplementation(() => catalog.loaded);
	vi.spyOn(appData, 'projectCatalogFailed', 'get').mockImplementation(() => catalog.failed);
	vi.spyOn(appData, 'clusterCatalogIncomplete', 'get').mockImplementation(() => catalog.incomplete);
	vi.spyOn(appData, 'whenProjectCatalogLoaded').mockImplementation(() => new Promise<void>(resolve => { answer = resolve; }));
	sentTo = [];
	sends = vi.spyOn(activeSession, 'sendMessage').mockImplementation(async () => {
		const { project, projectV2Id, deviceIntent } = activeSession.current;
		sentTo.push({ project, projectV2Id, deviceIntent });
		return true;
	});
	await auth.checkAuth();
	posts.length = 0;
});
afterEach(() => {
	cleanup();
	activeSession.setDraft('');
	Object.assign(activeSession.current, { deviceIntent: null, project: '', projectV2Id: null });
	vi.restoreAllMocks();
});

describe('first send from a kept draft whose place the catalog has not judged', () => {
	it('waits for the catalog, then sends to the remote owner by the shared ID only', async () => {
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: WORKER_B });
		const { editor } = await submit();
		await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Loading projects…'));
		expect(sends).not.toHaveBeenCalled();
		expect(posts).toEqual([]);
		expect(editor.textContent).toContain(TEXT);

		catalogAnswers([], [ON_B]); // The local copy is gone here; worker B still has the project.
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toEqual({ project: '', projectV2Id: 'repo', deviceIntent: WORKER_B });
	});

	it.each([
		['removed', () => catalogAnswers([], []), REMOVED, { project: '', projectV2Id: null }],
		['not checkable', () => catalogAnswers([], [], { failed: true }), UNCHECKED, { project: 'local-clone', projectV2Id: 'repo' }],
	])('sends nothing when the project is %s and keeps the text and attachment', async (_case, answerWith, notice, place) => {
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		const { editor } = await submit();
		await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Loading projects…'));
		answerWith();
		await waitFor(() => expect(notices()).toContain(notice));
		expect(sends).not.toHaveBeenCalled();
		expect(posts).toEqual([]);
		expect(editor.textContent).toContain(TEXT);
		expect(editor.querySelector('[data-file-chip]')).toBeTruthy();
		expect(activeSession.current).toMatchObject(place);
	});

	/** Send once into a removed project: refused, the draft now needs a pick. */
	async function refusedOnce() {
		dismissBanners();
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		const view = await submit();
		await waitFor(() => expect(screen.getByRole('status')).toBeTruthy());
		catalogAnswers([{ id: 'other' }], []);
		await waitFor(() => expect(notices()).toContain(REMOVED));
		return view;
	}
	async function refusedAgain(container: HTMLElement) {
		dismissBanners();
		await fireEvent.submit(container.querySelector('form')!);
		await waitFor(() => expect(notices()).toContain(REMOVED));
		expect(sends).not.toHaveBeenCalled();
	}

	it('never sends a draft whose project was gone without a project; a worker pick does not answer, a project pick does', async () => {
		const { container } = await refusedOnce();
		await refusedAgain(container);

		activeSession.setDeviceIntent(WORKER_B); // Where to run is not which project.
		await refusedAgain(container);

		activeSession.setProject('other', null, { user: true });
		await fireEvent.submit(container.querySelector('form')!);
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toMatchObject({ project: 'other' });
	});

	it('sends without a project only after the banner\'s explicit choice', async () => {
		const { container } = await refusedOnce();
		const banner = notifications.current.live.find(n => n.message === REMOVED)!;
		expect(banner.action?.label).toBe('Continue without a project');
		banner.action!.onClick();
		await fireEvent.submit(container.querySelector('form')!);
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toMatchObject({ project: '', projectV2Id: null });
	});

	it('ignores the banner\'s choice once another chat is open', async () => {
		await refusedOnce();
		const banner = notifications.current.live.find(n => n.message === REMOVED)!;
		cleanup();
		activeSession.switchSession('other-chat');
		const clear = vi.spyOn(activeSession, 'clearProject');
		banner.action!.onClick();
		expect(clear).not.toHaveBeenCalled();
		activeSession.newChat();
		expect(activeSession.keptDraftPlace).toBe('needsPick');
	});

	it('honours the banner\'s choice only for its own refusal, in a composer that shows it', async () => {
		await refusedOnce();
		const banner = notifications.current.live.find(n => n.message === REMOVED)!;
		const clear = vi.spyOn(activeSession, 'clearProject');
		cleanup(); // A panel without the composer, still on this New Chat.
		banner.action!.onClick();
		expect(clear).not.toHaveBeenCalled();
		// Another project picked, then back to New Chat with the old banner still up.
		activeSession.setProject('other', null, { user: true });
		activeSession.switchSession('other-chat');
		activeSession.newChat();
		render(ChatInput);
		banner.action!.onClick();
		expect(clear).not.toHaveBeenCalled();
		expect(activeSession.current).toMatchObject({ project: 'other' });
	});

	it('drops the refusal when the editor is emptied, so a new message is not refused', async () => {
		const { container, editor } = await refusedOnce();
		const tiptap = (editor as HTMLElement & { editor: { commands: { selectAll(): boolean; deleteSelection(): boolean; insertContent(text: string): boolean } } }).editor;
		tiptap.commands.selectAll();
		tiptap.commands.deleteSelection();
		// The emptied editor saves an empty document, not ''.
		await waitFor(() => expect(activeSession.keptDraftPlace).toBeNull());
		expect(sessionStorage.getItem('__aihub_draft_new')).toContain('"type":"doc"');
		tiptap.commands.insertContent('a different message');
		dismissBanners();
		await fireEvent.submit(container.querySelector('form')!);
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(notices()).not.toContain(REMOVED);
	});

	it('keeps the refusal with the draft after leaving New Chat and coming back', async () => {
		await refusedOnce();
		cleanup();
		activeSession.switchSession('other-chat');
		activeSession.newChat();
		dismissBanners();
		const { container, editor } = await submit();
		await waitFor(() => expect(notices()).toContain(REMOVED));
		expect(editor.textContent).toContain(TEXT);
		await refusedAgain(container);
		expect(posts.filter(url => url.includes('/sessions'))).toEqual([]);
	});

	it('asks again on the next send while the catalog still cannot judge the place', async () => {
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		const { container } = await submit();
		await waitFor(() => expect(screen.getByRole('status')).toBeTruthy());
		catalogAnswers([], [], { failed: true });
		await waitFor(() => expect(notices()).toContain(UNCHECKED));
		const before = notices().filter(m => m === UNCHECKED).length;
		await fireEvent.submit(container.querySelector('form')!);
		await waitFor(() => expect(notices().filter(m => m === UNCHECKED).length).toBe(before + 1));
		expect(sends).not.toHaveBeenCalled();
	});

	it('sends a kept place the catalog still lists, unchanged', async () => {
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		await submit();
		await waitFor(() => expect(screen.getByRole('status')).toBeTruthy());
		catalogAnswers([{ id: 'local-clone' }], [{ ...ON_B, local_project_id: 'local-clone', remote_only: false }]);
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toEqual({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
	});

	it.each([
		['aimed at worker B keeps its shared ID', WORKER_B, { project: '', projectV2Id: 'repo', deviceIntent: WORKER_B }],
		['aimed here is gone', null, null],
	])('on a partial catalog, a gone local copy %s', async (_case, deviceIntent, expected) => {
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent });
		await submit();
		await waitFor(() => expect(screen.getByRole('status')).toBeTruthy());
		catalogAnswers([], [], { incomplete: true }); // Worker B answered too slowly.
		if (expected) {
			await waitFor(() => expect(sends).toHaveBeenCalledOnce());
			expect(sentTo[0]).toEqual(expected);
		} else {
			await waitFor(() => expect(notices()).toContain(REMOVED));
			expect(sends).not.toHaveBeenCalled();
		}
	});

	it('sends nothing when the view moves on during the hold', async () => {
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: WORKER_B });
		await submit();
		await waitFor(() => expect(screen.getByRole('status')).toBeTruthy());
		activeSession.newChat(); // A navigation while the catalog loads.
		catalogAnswers([], [ON_B]);
		await new Promise(resolve => setTimeout(resolve, 20));
		expect(sends).not.toHaveBeenCalled();
		expect(posts).toEqual([]);
	});
});

describe('a file attached to a kept draft before its first send', () => {
	async function attach() {
		const view = await submitless();
		const input = view.container.querySelector('input[type="file"]') as HTMLInputElement;
		Object.defineProperty(input, 'files', { configurable: true, value: [new File(['x'], 'a.txt', { type: 'text/plain' })] });
		await fireEvent.change(input);
		return view;
	}
	async function submitless() {
		const view = render(ChatInput);
		await waitFor(() => expect(view.container.querySelector('.tiptap [data-file-chip]')).toBeTruthy());
		return view;
	}

	it('waits for the catalog and never uploads to a removed project', async () => {
		const upload = vi.spyOn(api, 'uploadFile');
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		const { container } = await attach();
		await new Promise(resolve => setTimeout(resolve, 20));
		expect(upload).not.toHaveBeenCalled();
		catalogAnswers([], []);
		await waitFor(() => expect(container.textContent).toContain(REMOVED_ATTACH));
		expect(upload).not.toHaveBeenCalled();
		expect(posts).toEqual([]);
		expect(activeSession.keptDraftPlace).toBe('needsPick');
	});

	it('uploads nothing when the view moves on during the hold, even to another New Chat', async () => {
		const upload = vi.spyOn(api, 'uploadFile').mockResolvedValue({ path: 'a.txt', filename: 'a.txt', full_path: '/w/a.txt', size: 1 } as never);
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		await attach();
		activeSession.newChat(); // Unbound like the first, but a different compose.
		catalogAnswers([{ id: 'local-clone' }], [{ ...ON_B, local_project_id: 'local-clone', remote_only: false }]);
		await new Promise(resolve => setTimeout(resolve, 20));
		expect(upload).not.toHaveBeenCalled();
	});

	it('uploads to a kept place the catalog still lists', async () => {
		const upload = vi.spyOn(api, 'uploadFile').mockResolvedValue({ path: 'a.txt', filename: 'a.txt', full_path: '/w/a.txt', size: 1 } as never);
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: null });
		await attach();
		catalogAnswers([{ id: 'local-clone' }], [{ ...ON_B, local_project_id: 'local-clone', remote_only: false }]);
		await waitFor(() => expect(upload).toHaveBeenCalledOnce());
		expect(upload.mock.calls[0][0]).toBe('/projects/local-clone/upload');
		expect(activeSession.keptDraftPlace).toBeNull();
	});
});

describe('a reload whose typed draft was saved in a project', () => {
	let preferencesAnswer!: () => void;
	let booting: Promise<void>;
	/** Reload: the saved compose and its draft are in the tab, and preferences do not answer until told to. */
	function reload() {
		dismissBanners();
		sessionStorage.setItem('ai-shuffle-active-session', JSON.stringify({ sessionId: null, mode: 'code', profile: 'coding', project: 'local-clone', projectV2Id: 'repo' }));
		sessionStorage.setItem('__aihub_draft_new', DRAFT);
		vi.spyOn(composerPreferences, 'hydrate').mockImplementation(() => new Promise<void>(resolve => { preferencesAnswer = resolve; }));
		Object.assign(activeSession.current, { sessionId: null, mode: 'chat', project: '', projectV2Id: null, profile: 'coding', worktreeIntent: 'local', deviceIntent: null });
		booting = activeSession.init();
	}
	afterEach(async () => {
		preferencesAnswer?.();
		await booting.catch(() => {});
		activeSession.destroy();
	});

	const KEPT = [{ ...ON_B, local_project_id: 'local-clone', remote_only: false }];
	const tabSlot = () => JSON.parse(sessionStorage.getItem('ai-shuffle-active-session') ?? '{}');

	it('keeps the saved project through a model change while preferences load, and Send checks it', async () => {
		reload();
		// Back in its place before anything awaited, and unchecked.
		expect(activeSession.current).toMatchObject({ project: 'local-clone', projectV2Id: 'repo', mode: 'code' });
		expect(activeSession.keptDraftPlace).toBe('unjudged');
		activeSession.setModelOverride('another-model');
		await waitFor(() => expect(tabSlot().modelOverride).toBe('another-model'));
		expect(tabSlot()).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });
		await submit();
		await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Loading projects…'));
		expect(sends).not.toHaveBeenCalled();
		expect(posts).toEqual([]);
		catalogAnswers([{ id: 'local-clone' }], KEPT);
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });
		preferencesAnswer();
		await booting;
		expect(activeSession.current).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });
	});

	it('settles Send through the bounded catalog check while preferences never answer', async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true });
		try {
			reload();
			let booted = false;
			void booting.then(() => { booted = true; });
			await submit();
			await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Loading projects…'));
			await vi.advanceTimersByTimeAsync(10_000); // Neither preferences nor the catalog answered.
			expect(booted).toBe(false);
			await waitFor(() => expect(notices()).toContain(UNCHECKED));
			expect(screen.queryByRole('status')?.textContent ?? '').not.toBe('Loading projects…');
			expect(sends).not.toHaveBeenCalled();
			expect(activeSession.current).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });
		} finally {
			vi.useRealTimers();
		}
	});

	it('ends the wait when a project is picked by hand, and sends there', async () => {
		reload();
		await submit();
		await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Loading projects…'));
		activeSession.setProject('picked-during-wait', null, { user: true });
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toMatchObject({ project: 'picked-during-wait' });
	});

	it('ends the wait at once when another chat opens, and sends nothing', async () => {
		reload();
		await submit();
		await waitFor(() => expect(screen.getByRole('status').textContent).toBe('Loading projects…'));
		activeSession.switchSession('other-chat');
		await waitFor(() => expect(screen.queryByRole('status')?.textContent ?? '').not.toBe('Loading projects…'));
		catalogAnswers([{ id: 'local-clone' }], KEPT);
		await new Promise(resolve => setTimeout(resolve, 20));
		expect(sends).not.toHaveBeenCalled();
	});

	it('sends at once to a project picked by hand while boot loads', async () => {
		reload();
		activeSession.setProject('other', null, { user: true });
		await submit();
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(sentTo[0]).toMatchObject({ project: 'other' });
		preferencesAnswer();
		await booting;
		expect(activeSession.current).toMatchObject({ project: 'other' });
	});
});

describe('places that need no extra hold', () => {
	it('sends a place picked by hand at once', async () => {
		activeSession.newChat();
		Object.assign(activeSession.current, { profile: 'coding', worktreeIntent: 'local', deviceIntent: null });
		activeSession.setProject('local-clone', 'repo', { user: true });
		activeSession.setDraft(DRAFT);
		await submit();
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(appData.whenProjectCatalogLoaded).not.toHaveBeenCalled();
		expect(sentTo[0]).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });
	});

	it('sends a projectless kept draft at once', async () => {
		activeSession.newChat();
		Object.assign(activeSession.current, { profile: 'coding', mode: 'chat', project: '', projectV2Id: null, deviceIntent: null });
		activeSession.setDraft(DRAFT);
		activeSession.newChat();
		await submit();
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(appData.whenProjectCatalogLoaded).not.toHaveBeenCalled();
	});

	it('checks a kept draft against a catalog that has already answered without waiting', async () => {
		catalog.loaded = true;
		Object.assign(appData.current, { projects: [], clusterProjects: [ON_B] });
		keepDraftIn({ project: 'local-clone', projectV2Id: 'repo', deviceIntent: WORKER_B });
		await submit();
		await waitFor(() => expect(sends).toHaveBeenCalledOnce());
		expect(appData.whenProjectCatalogLoaded).not.toHaveBeenCalled();
		expect(sentTo[0]).toEqual({ project: '', projectV2Id: 'repo', deviceIntent: WORKER_B });
	});
});
