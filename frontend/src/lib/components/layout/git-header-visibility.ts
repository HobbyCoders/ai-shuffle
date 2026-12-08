export interface HeaderGitActionsInput {
	/** The active view type ('session' when the conversation panel is open). */
	viewType: string | undefined;
	/** The session has an associated project. */
	hasProject: boolean;
	/**
	 * Raw GitHub CLI authentication verdict.
	 *
	 * IGNORED by `shouldShowHeaderGitActions` — local git works without GitHub.
	 * Kept on the input so existing callers keep type-checking, and consumed by
	 * `shouldShowGithubGitActions` (which prefers `githubAvailable` when the
	 * caller supplies the debounced store flag).
	 */
	githubAuthenticated?: boolean;
	/**
	 * The git store's hysteresis-guarded "GitHub features are usable" flag
	 * (`githubFeaturesAvailable`). Preferred over the raw poll verdict because a
	 * single failed `gh auth status` never flips it. Defaults to
	 * `githubAuthenticated` when omitted.
	 */
	githubAvailable?: boolean;
	/** The session's worktree directory is gone (already hides git controls). */
	worktreeDeleted: boolean;
	/** The session is owned by (placed on) another install. */
	isRemote: boolean;
	/**
	 * Session's own lane ('code' | 'chat' | 'voice').
	 * Chat-lane sessions have no repository; hide the git rail for them.
	 * Code and voice keep it on both shells — including the mobile shell, where
	 * Finish must remain reachable when a PR is open. Omitted values fail open.
	 */
	sessionMode?: string;
	/**
	 * The open chat is a subagent's own (a Task or Swarm child). It is for
	 * reading the transcript and messaging the subagent, so it has no Git
	 * rail; the server refuses owner Git actions for it too.
	 */
	isSubagent?: boolean;
	/**
	 * A new chat's project is not on the chosen worker yet and the first send
	 * sets it up (the banner above the composer says so). There is no checkout
	 * to report on until then.
	 */
	workerSetupPending?: boolean;
}

/** Session-scoped Git requests execute on the owning worker, local or remote. */
export function shouldShowHeaderGitActions(input: HeaderGitActionsInput): boolean {
	const { viewType, hasProject, worktreeDeleted, sessionMode } = input;

	if (viewType !== 'session') return false;
	if (input.isSubagent) return false;
	if (input.workerSetupPending) return false;
	if (!hasProject) return false;
	if (worktreeDeleted) return false;
	// Chat lane has no repository. Do NOT also require isMobile: that blanked
	// Finish/Commit/Push on mobile *code* sessions (the conversation view is
	// still viewType 'session' on every lane).
	if (sessionMode === 'chat') return false;

	return true;
}

export interface GitPanelTriggerInput {
	/** The git store's status does not say "not a repository". */
	isGitRepo: boolean;
	/** The session is on a worktree or branch checkout (known from the tab, or the store's mode). */
	worktreeMode: boolean;
	/** The git store's load error, if any. */
	error: string | null | undefined;
}

/**
 * Whether GitHeaderActions renders its panel button rather than the
 * "Git unavailable · Retry" or Init Repo buttons.
 *
 * A worktree or branch session keeps the panel button even while status reads
 * "not a repository". That reading can be a placeholder carried over from the
 * previous session, or an unreadable checkout that recovers on the next poll
 * (#1615).
 */
export function shouldShowGitPanelTrigger(input: GitPanelTriggerInput): boolean {
	return !input.error && (input.isGitRepo || input.worktreeMode);
}

export interface GitWriteGateInput {
	/** The git store's status-read error ("Git unavailable · Retry"). */
	error: string | null | undefined;
	/** A coherent load has landed for the current checkout. */
	hydrated: boolean;
	/** The checkout is absent or being set up on its owner. */
	checkoutState: unknown;
	/** The owner refused the checkout for good. */
	checkoutRefusal: unknown;
}

/**
 * Whether Git writes on the current checkout are off for its state alone: a
 * status read failed, the checkout is absent, being set up or refused, or no
 * coherent load has landed for it yet. The header's actions and the changed
 * files panel's per-file writes (stage, unstage, discard) share this rule.
 */
export function gitWritesBlocked(input: GitWriteGateInput): boolean {
	return !!input.error || !input.hydrated || !!input.checkoutState || !!input.checkoutRefusal;
}

/**
 * Whether the account for THIS checkout's forge is signed in. pr-state names
 * the forge (`provider`); a GitLab sign-in must not enable Create PR on a
 * GitHub branch, nor the reverse. Before pr-state has answered, either
 * account counts, so the actions do not flicker off on every project switch.
 */
export function forgeSignedIn(
	provider: string | null | undefined,
	accounts: { github: boolean; gitlab: boolean }
): boolean {
	if (provider === 'gitlab') return accounts.gitlab;
	if (provider === 'github') return accounts.github;
	return accounts.github || accounts.gitlab;
}

/**
 * Resolve whether the header's GITHUB-backed actions (Create PR / Finish /
 * Ship It) should render. Requires everything the local gate requires, plus
 * usable GitHub access.
 */
export function shouldShowGithubGitActions(input: HeaderGitActionsInput): boolean {
	if (!shouldShowHeaderGitActions(input)) return false;
	return input.githubAvailable ?? input.githubAuthenticated ?? false;
}
