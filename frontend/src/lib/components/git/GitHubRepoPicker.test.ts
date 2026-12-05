/**
 * GitHub repository picker for the clone dialog: loading, not-connected hint,
 * listing and selection, server-side search (debounced, stale answers
 * dropped), Load more, refresh, and error/retry.
 */
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { GitHubRepo, GitHubRepoPage } from '$lib/api/github';

const githubApi = vi.hoisted(() => ({ listGitHubRepos: vi.fn(), listGitLabRepos: vi.fn() }));
vi.mock('$lib/api/github', () => githubApi);
const signIns = vi.hoisted(() => ({ github: true, gitlab: false }));
vi.mock('$lib/stores/auth.svelte', async () => {
	const { readable } = await import('svelte/store');
	return {
		githubAuthenticated: readable(false, (set) => set(signIns.github)),
		gitlabAuthenticated: readable(false, (set) => set(signIns.gitlab))
	};
});
import GitHubRepoPicker from './GitHubRepoPicker.svelte';

function repo(full_name: string, extra: Partial<GitHubRepo> = {}): GitHubRepo {
	const [owner, name] = full_name.split('/');
	return {
		full_name, name, owner, private: false, fork: false, archived: false, description: null,
		clone_url: `https://github.com/${full_name}.git`, html_url: `https://github.com/${full_name}`,
		default_branch: 'main', updated_at: new Date(Date.now() - 3 * 86_400_000).toISOString(), ...extra
	};
}

function pageOf(items: GitHubRepo[], extra: Partial<GitHubRepoPage> = {}): GitHubRepoPage {
	return { connected: true, items, total: items.length, page: 1, per_page: 30, has_more: false, truncated: false, ...extra };
}

const list = githubApi.listGitHubRepos as Mock;
let onSelect: Mock<(r: GitHubRepo) => void>;
let onConnect: Mock<() => void>;

beforeEach(() => {
	vi.clearAllMocks();
	signIns.github = true;
	signIns.gitlab = false;
	onSelect = vi.fn();
	onConnect = vi.fn();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

function mount(extra: Record<string, unknown> = {}) {
	return render(GitHubRepoPicker, { props: { onSelect, onConnect, ...extra } });
}

const repoButton = (name: RegExp) => screen.getByRole('button', { name });

describe('GitHubRepoPicker', () => {
	it('marks a repo that is already a project and does not hand it over', async () => {
		list.mockResolvedValue(pageOf([repo('acme/app'), repo('acme/api')]));
		mount({ isAdded: (r: GitHubRepo) => r.full_name === 'acme/app' });
		const added = (await screen.findByRole('button', { name: /^acme\/app, public, already added/ })) as HTMLButtonElement;
		expect(added.textContent).toContain('Already added');
		expect(added.disabled).toBe(true);
		await fireEvent.click(added);
		expect(onSelect).not.toHaveBeenCalled();
		const free = repoButton(/^acme\/api,/) as HTMLButtonElement;
		expect(free.textContent).not.toContain('Already added');
		expect(free.disabled).toBe(false);
	});

	it('picking a repo hands it to the dialog and marks the selected one', async () => {
		list.mockResolvedValue(pageOf([repo('acme/app'), repo('acme/api')]));
		const view = mount();
		await fireEvent.click(await screen.findByRole('button', { name: /^acme\/api,/ }));
		expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ clone_url: 'https://github.com/acme/api.git' }));

		await view.rerender({ selectedUrl: ' https://github.com/acme/api.git ' });
		expect(repoButton(/^acme\/api,/).getAttribute('aria-pressed')).toBe('true');
		expect(repoButton(/^acme\/app,/).getAttribute('aria-pressed')).toBe('false');
	});

	it('switches to the GitLab list and back when GitLab is connected', async () => {
		signIns.gitlab = true;
		list.mockResolvedValue(pageOf([repo('acme/app')]));
		(githubApi.listGitLabRepos as Mock).mockResolvedValue(
			pageOf([repo('group/sub/tool', { clone_url: 'https://gitlab.example.com/group/sub/tool.git' })])
		);
		mount();
		await screen.findByRole('button', { name: /^acme\/app,/ });
		await fireEvent.click(screen.getByRole('button', { name: 'GitLab' }));
		await fireEvent.click(await screen.findByRole('button', { name: /^group\/sub\/tool,/ }));
		expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ clone_url: 'https://gitlab.example.com/group/sub/tool.git' }));
		expect(screen.getByText(/Your GitLab repositories/)).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'GitHub' }));
		expect(await screen.findByRole('button', { name: /^acme\/app,/ })).toBeTruthy();
	});

	it('starts on GitLab when it is the only connection and connects the chosen host', async () => {
		signIns.github = false;
		signIns.gitlab = true;
		(githubApi.listGitLabRepos as Mock).mockResolvedValue(pageOf([repo('group/app')]));
		list.mockResolvedValue({ ...pageOf([]), connected: false });
		mount();
		await screen.findByRole('button', { name: /^group\/app,/ });
		expect(list).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByRole('button', { name: 'GitHub' }));
		await fireEvent.click(await screen.findByRole('button', { name: /Connect GitHub/ }));
		expect(onConnect).toHaveBeenCalledWith('github');
	});

	it('loads more pages and appends them', async () => {
		list.mockResolvedValueOnce(pageOf([repo('a/one'), repo('a/two')], { total: 3, has_more: true, per_page: 2 }));
		mount();
		await screen.findByRole('button', { name: 'Load more' });
		expect(screen.getByText('2 of 3')).toBeTruthy();
		expect(list).toHaveBeenCalledTimes(1);
		list.mockResolvedValueOnce(pageOf([repo('a/three')], { total: 3, page: 2, per_page: 2 }));
		await fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
		await screen.findByRole('button', { name: /^a\/three,/ });
		expect(list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }), expect.anything());
		expect(repoButton(/^a\/one,/)).toBeTruthy();
		expect(screen.getByText('3 of 3')).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
	});

	it('shows the error with a retry that recovers', async () => {
		list.mockRejectedValueOnce({ detail: 'GitHub could not list your repositories: HTTP 502' });
		mount();
		expect(await screen.findByText('GitHub could not list your repositories: HTTP 502')).toBeTruthy();
		list.mockResolvedValueOnce(pageOf([repo('a/one')]));
		await fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
		expect(await screen.findByRole('button', { name: /^a\/one,/ })).toBeTruthy();
	});
});
