import { describe, it, expect } from 'vitest';
import {
	forgeSignedIn,
	shouldShowHeaderGitActions,
	shouldShowGithubGitActions,
	shouldShowGitPanelTrigger,
	type HeaderGitActionsInput
} from './git-header-visibility';

/** A live, authenticated local chat session — git actions should show. */
function base(overrides: Partial<HeaderGitActionsInput> = {}): HeaderGitActionsInput {
	return {
		viewType: 'session',
		hasProject: true,
		githubAuthenticated: true,
		worktreeDeleted: false,
		isRemote: false,
		...overrides
	};
}

describe('forgeSignedIn', () => {
	it("needs the checkout's own forge account", () => {
		const gitlabOnly = { github: false, gitlab: true };
		expect(forgeSignedIn('github', gitlabOnly)).toBe(false);
		expect(forgeSignedIn('gitlab', gitlabOnly)).toBe(true);
		const githubOnly = { github: true, gitlab: false };
		expect(forgeSignedIn('gitlab', githubOnly)).toBe(false);
		expect(forgeSignedIn('github', githubOnly)).toBe(true);
	});
});

describe('shouldShowHeaderGitActions', () => {
	it('shows owner-routed Git actions for a remote session', () => {
		expect(shouldShowHeaderGitActions(base({ isRemote: true }))).toBe(true);
	});

	it('hides while the chosen worker is still waiting for this project', () => {
		expect(shouldShowHeaderGitActions(base({ workerSetupPending: true }))).toBe(false);
		expect(shouldShowGithubGitActions(base({ workerSetupPending: true }))).toBe(false);
	});

	it('hides when not a session view', () => {
		expect(shouldShowHeaderGitActions(base({ viewType: 'board' }))).toBe(false);
		expect(shouldShowHeaderGitActions(base({ viewType: undefined }))).toBe(false);
	});

	it('KEEPS local git actions when GitHub CLI auth blips (G10c)', () => {
		// Local git needs no GitHub auth. `githubAuthenticated` comes from a 120 s
		// /auth/status poll whose `gh auth status` transiently fails under load —
		// gating on it hid the whole git UI for up to two minutes.
		expect(shouldShowHeaderGitActions(base({ githubAuthenticated: false }))).toBe(true);
	});

	it('hides when the worktree directory is gone', () => {
		expect(shouldShowHeaderGitActions(base({ worktreeDeleted: true }))).toBe(false);
	});

	it('hides git actions for a chat-lane session (no repository)', () => {
		expect(shouldShowHeaderGitActions(base({ sessionMode: 'chat' }))).toBe(false);
	});

	it('hides the Git rail in a subagent chat, local or remote, and keeps it in a main chat', () => {
		expect(shouldShowHeaderGitActions(base({ isSubagent: true }))).toBe(false);
		expect(shouldShowHeaderGitActions(base({ isSubagent: true, isRemote: true }))).toBe(false);
		expect(shouldShowGithubGitActions(base({ isSubagent: true, githubAvailable: true }))).toBe(false);
		expect(shouldShowHeaderGitActions(base({ isSubagent: false }))).toBe(true);
	});
});

describe('shouldShowGithubGitActions', () => {
	it('hides GitHub-backed actions when GitHub is unavailable', () => {
		expect(shouldShowGithubGitActions(base({ githubAvailable: false }))).toBe(false);
	});

	it('prefers the debounced availability flag over the raw auth poll', () => {
		// A single failed `gh auth status` leaves githubAvailable true (hysteresis
		// in the git store), and the GitHub actions must stay put.
		expect(
			shouldShowGithubGitActions(base({ githubAuthenticated: false, githubAvailable: true }))
		).toBe(true);
	});
});

// #1615: a worktree session must keep the panel through every "not a repo" reading.
describe('shouldShowGitPanelTrigger', () => {
	it('keeps the panel for a worktree session whose status reads "not a repository"', () => {
		expect(shouldShowGitPanelTrigger({ isGitRepo: false, worktreeMode: true, error: null })).toBe(true);
	});

	it('leaves a plain non-repository project to Init Repo', () => {
		expect(shouldShowGitPanelTrigger({ isGitRepo: false, worktreeMode: false, error: null })).toBe(false);
	});

	it('leaves a load error to the Retry button', () => {
		expect(shouldShowGitPanelTrigger({ isGitRepo: true, worktreeMode: true, error: 'boom' })).toBe(false);
		expect(shouldShowGitPanelTrigger({ isGitRepo: true, worktreeMode: false, error: undefined })).toBe(true);
	});
});
