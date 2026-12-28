/**
 * A new chat's page on a desktop: branch and worktree only for a git project,
 * and Cmd/Ctrl+P (AppPage's shortcut, through `openProjectPicker`) opens the
 * project picker on "More", with the caret back in the words afterwards.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { tick } from 'svelte';

const m = vi.hoisted(() => ({
	setWorktreeIntent: vi.fn(),
	clearProject: vi.fn(),
	setProject: vi.fn(),
	listInstalls: vi.fn()
}));

const stores = vi.hoisted(() => ({}) as Record<string, import('svelte/store').Writable<unknown>>);

vi.mock('$lib/stores/active-session', async () => {
	const { get, writable } = await import('svelte/store');
	stores.session = writable({ sessionId: null });
	return {
		activeSession: {
			subscribe: stores.session.subscribe,
			get current() { return get(stores.session); },
			setWorktreeIntent: (intent: string) => {
				m.setWorktreeIntent(intent);
				stores.session.update((s) => ({ ...(s as object), worktreeIntent: intent }));
			},
			clearProject: m.clearProject,
			setProject: m.setProject,
			setDeviceIntent: vi.fn(),
			setCheckout: vi.fn(),
			clearWorktreeError: vi.fn(),
			setWorkspaceProjectIds: vi.fn()
		}
	};
});
vi.mock('$lib/stores/app-data.svelte', async () => {
	const { writable } = await import('svelte/store');
	stores.projects = writable([]);
	return {
		projects: stores.projects,
		clusterProjects: writable([]),
		projectCatalogReady: writable(true),
		profiles: writable([]),
		profilesLoaded: writable(true),
		sessions: Object.assign(writable([]), { current: [] }),
		appData: { loadClusterProjects: vi.fn(), current: { projects: [], clusterProjects: [] } }
	};
});
vi.mock('$lib/stores/auth.svelte', async () => {
	const { writable } = await import('svelte/store');
	stores.github = writable(true);
	// The shared view kit pulls in Settings access, which reads isAdmin.
	return { githubAuthenticated: stores.github, sourceControlAuthenticated: stores.github, isAdmin: writable(true) };
});
vi.mock('$lib/stores/git.svelte', async () => {
	const { writable } = await import('svelte/store');
	stores.git = writable({});
	const git = {
		subscribe: stores.git.subscribe,
		loadWorktrees: vi.fn(async () => {}),
		loadBranches: vi.fn(async () => {}),
		refreshStatus: vi.fn(),
		refreshDiffStats: vi.fn(),
		forgetWorktree: vi.fn()
	};
	return {
		git,
		worktrees: writable([]),
		branches: writable([]),
		currentBranch: writable(null),
		gitStatus: writable({ current_branch: 'main' }),
		gitMode: writable('local')
	};
});
vi.mock('$lib/api/installs', () => ({
	listInstalls: m.listInstalls,
	getClusterGitState: vi.fn().mockResolvedValue(null)
}));

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });

import NewChatStart from './NewChatStart.svelte';
import { openProjectPicker } from '$lib/services/project-picker';
import { resetWorkerPresence } from '$lib/stores/worker-presence';
import TiptapEditor from '$lib/components/chat/TiptapEditor.svelte';
import type { Editor } from '$lib/components/chat/tiptap/editorConfig';

const install = (id: string, name: string, extra: Record<string, unknown> = {}) => ({
	id, device_name: name, base_url: `http://${id}`, platform: 'linux', version: '1', capabilities: {},
	last_seen: null, online: true, approved: true, ...extra
});

function session(over: Record<string, unknown> = {}) {
	stores.session.set({
		sessionId: null, project: 'p1', projectV2Id: null, worktreeIntent: 'worktree', worktreeId: null,
		worktreeBranch: null, selectedWorktreeBranch: null, worktreeBaseBranch: null, deviceIntent: null,
		workspaceProjectIds: [], worktreeError: null, isStreaming: false, ...over
	});
}

/** The page as ChatInput mounts it on a desktop: "More" is the picker's anchor. */
function mountPage() {
	const page = document.createElement('div');
	page.className = 'chat-input-wrapper';
	page.innerHTML = '<button type="button" data-project-control>More</button><div></div>';
	document.body.append(page);
	return render(NewChatStart, { target: page.lastElementChild as HTMLElement, props: { sheetOpen: false, onOpenSheet: vi.fn(), onOpenSetting: vi.fn() } });
}

beforeEach(() => {
	resetWorkerPresence();
	m.listInstalls.mockResolvedValue({ installs: [install('self', 'office-pc', { is_self: true }), install('pc', 'laptop', { online: false })], self_instance_id: 'self' });
	stores.projects.set([{ id: 'p1', name: 'ai-shuffle', path: '/workspace/ai-shuffle' }]);
	stores.github.set(true);
	stores.git.set({ hydrated: false });
	session();
});
afterEach(() => {
	cleanup();
	document.body.replaceChildren();
	vi.clearAllMocks();
	resetWorkerPresence();
});

describe('NewChatStart on a desktop', () => {
	it('drops branch and worktree for a folder that is not a git repository', async () => {
		session({ worktreeIntent: 'local' });
		stores.git.set({ hydrated: true, projectId: 'p1', sessionId: null, worktreeId: null, status: { is_git_repo: false } });
		mountPage();
		await tick();
		expect(screen.queryByRole('group', { name: 'Branch and worktree' })).toBeNull();
	});

	describe('the branch and the worktree', () => {
		let words: HTMLElement;
		beforeEach(() => {
			vi.stubGlobal('matchMedia', () => ({ matches: true }));
			stores.git.set({ hydrated: true, projectId: 'p1', sessionId: null, worktreeId: null, status: { is_git_repo: true, current_branch: 'main' } });
			words = document.createElement('div');
			words.dataset.composerEditor = '';
			words.tabIndex = 0;
			document.body.append(words);
		});
		afterEach(() => { vi.stubGlobal('matchMedia', undefined); });

		it('a press gives the caret back to the words, so Enter sends', async () => {
			session({ worktreeIntent: 'local' });
			mountPage();
			await tick();
			words.focus();
			const fork = screen.getByRole('checkbox', { name: /^Use .*worktree$/ });
			// A press takes no focus of its own here.
			expect(await fireEvent.mouseDown(fork)).toBe(false);
			fork.focus();
			await fireEvent.click(fork, { detail: 1 });
			await tick();
			expect(m.setWorktreeIntent).toHaveBeenCalledWith('worktree');
			expect(document.activeElement).toBe(words);
		});

		it('the keyboard stays on the checkbox it used', async () => {
			mountPage();
			await tick();
			const fork = screen.getByRole('checkbox', { name: /^Use .*worktree$/ });
			fork.focus();
			await fireEvent.click(fork, { detail: 0 });
			await tick();
			expect(document.activeElement).toBe(fork);
		});

		it('so does a branch picked from the list', async () => {
			mountPage();
			await tick();
			await fireEvent.click(screen.getByRole('button', { name: /^Worktree branch/ }), { detail: 1 });
			const auto = await screen.findByRole('button', { name: /^Auto/ });
			auto.focus();
			await fireEvent.click(auto, { detail: 1 });
			await tick();
			expect(document.activeElement).toBe(words);
		});
	});

	describe('Cmd/Ctrl+P', () => {
		// The real message box: a TipTap editor, as ChatInput mounts it.
		let composer: Editor;
		let editor: HTMLElement;
		let unmountComposer: () => void;
		async function mountComposer(content?: object) {
			const view = render(TiptapEditor, { props: {} });
			await tick();
			composer = view.component.getEditor()!;
			if (content) composer.commands.setContent(content);
			editor = composer.view.dom as HTMLElement;
			unmountComposer = view.unmount;
		}
		const p = (...content: object[]) => ({ type: 'paragraph', ...(content.length ? { content } : {}) });
		const t = (text: string) => ({ type: 'text', text });
		const doc = (...content: object[]) => ({ type: 'doc', content });
		/** Focus the message box with the caret at a document position. */
		function caretAt(pos: number) {
			composer.commands.setTextSelection(pos);
			composer.view.focus();
		}
		const caret = () => ({ from: composer.state.selection.from, to: composer.state.selection.to });
		const searchBox = () => screen.getByRole('textbox', { name: 'Search projects' });
		/** Typing goes where the caret is: "X" after it. */
		function type(text: string) {
			composer.commands.insertContent(text);
			return composer.getJSON();
		}
		async function noProjectScreen() {
			session({ project: '', projectV2Id: null });
			mountPage();
			await tick();
		}
		async function openThenEscape() {
			expect(openProjectPicker()).toBe(true);
			await tick();
			expect(document.activeElement).toBe(searchBox());
			await fireEvent.keyDown(searchBox(), { key: 'Escape' });
			expect(screen.queryByRole('textbox', { name: 'Search projects' })).toBeNull();
		}
		beforeEach(async () => { await mountComposer(); });

		it('declines with no new chat on screen, so the browser keeps the key', () => {
			expect(openProjectPicker()).toBe(false);
		});

		it('declines once the chat is a saved session', async () => {
			session({ sessionId: 'chat-1' });
			mountPage();
			await tick();
			expect(openProjectPicker()).toBe(false);
			expect(screen.queryByRole('dialog')).toBeNull();
		});

		it('opens the picker on "No project" from the editor, and Escape returns there', async () => {
			await noProjectScreen();
			composer.view.focus();
			expect(openProjectPicker()).toBe(true);
			await tick();
			expect(document.activeElement).toBe(searchBox());
			await fireEvent.keyDown(searchBox(), { key: 'Escape' });
			expect(screen.queryByRole('textbox', { name: 'Search projects' })).toBeNull();
			expect(document.activeElement).toBe(editor);
		});

		it('picks with Enter and keeps the cursor in the editor', async () => {
			await noProjectScreen();
			composer.view.focus();
			openProjectPicker();
			await tick();
			await fireEvent.keyDown(searchBox(), { key: 'Enter' });
			await tick();
			expect(m.setProject).toHaveBeenCalledWith('p1', null, { user: true });
			expect(document.activeElement).toBe(editor);
		});

		describe('puts the caret back where it was', () => {
			it('at the start of the second paragraph, after Escape and after a pick', async () => {
				composer.commands.setContent(doc(p(t('ab')), p(t('cd'))));
				await noProjectScreen();
				// <p>ab</p><p>|cd</p>: position 5.
				caretAt(5);
				await openThenEscape();
				expect(document.activeElement).toBe(editor);
				expect(caret()).toEqual({ from: 5, to: 5 });
				expect(type('X')).toEqual(doc(p(t('ab')), p(t('Xcd'))));

				caretAt(6);
				openProjectPicker();
				await tick();
				await fireEvent.keyDown(searchBox(), { key: 'Enter' });
				await tick();
				expect(m.setProject).toHaveBeenCalledWith('p1', null, { user: true });
				expect(document.activeElement).toBe(editor);
				expect(type('Y')).toEqual(doc(p(t('ab')), p(t('XYcd'))));
			});

			it('keeps a selection, not just a caret', async () => {
				composer.commands.setContent(doc(p(t('abcd'))));
				await noProjectScreen();
				composer.commands.setTextSelection({ from: 2, to: 4 });
				composer.view.focus();
				await openThenEscape();
				expect(caret()).toEqual({ from: 2, to: 4 });
			});

			it('in the message box rebuilt while the picker was open (the project changed)', async () => {
				composer.commands.setContent(doc(p(t('ab')), p(t('cd'))));
				await noProjectScreen();
				caretAt(5);
				expect(openProjectPicker()).toBe(true);
				await tick();
				// The composer remounts with the same draft.
				unmountComposer();
				await mountComposer(doc(p(t('ab')), p(t('cd'))));
				await fireEvent.keyDown(searchBox(), { key: 'Escape' });
				expect(document.activeElement).toBe(editor);
				expect(type('X')).toEqual(doc(p(t('ab')), p(t('Xcd'))));
			});

			it('at the end of the message box when nothing had focus', async () => {
				composer.commands.setContent(doc(p(t('ab')), p(t('cd'))));
				await noProjectScreen();
				(document.activeElement as HTMLElement | null)?.blur();
				await openThenEscape();
				expect(document.activeElement).toBe(editor);
				expect(type('X')).toEqual(doc(p(t('ab')), p(t('cdX'))));
			});
		});

		it('switches a picked project from the same picker, "No project" clearing it', async () => {
			mountPage();
			composer.view.focus();
			expect(openProjectPicker()).toBe(true);
			await tick();
			const picker = screen.getByRole('dialog', { name: 'Switch project' });
			await fireEvent.click(within(picker).getByRole('button', { name: 'No project' }));
			expect(m.clearProject).toHaveBeenCalledWith({ user: true });
			await tick();
			expect(document.activeElement).toBe(editor);
		});
	});
});
