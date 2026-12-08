/**
 * The Commit chain (message → branch → commit → push → PR) and the PR create
 * shared with Create PR. MainPanel resolves the plan and catches failures.
 *
 * A PR the checkout knows only from before it went away (`lastKnownPr`) stops
 * a same-branch PR step. The plan checks it once, at submit. It is checked
 * again at the PR step and again before the create request, because the
 * checkout can come back while the commit or the generation is still pending.
 */
import { generateCommitMessage, generatePRDescription } from '$lib/api/git';
import { createPullRequest } from '$lib/api/github';
import { git, type GitActionTarget } from '$lib/stores/git.svelte';
import { gitOperations } from '$lib/stores/gitOperations.svelte';
import { notify } from '$lib/stores/notifications';
import {
	branchNameFromMessage,
	pendingPrNotice,
	type CommitNextStep,
	type CreatePROptions
} from '$lib/stores/derived/git-action-options';

/** Thrown before the create request when the PR became only last known. */
export class PendingPrSkip extends Error {}

/** Why no PR may be opened from `target` right now, or null. */
export function pendingPrSkipFor(target: GitActionTarget): string | null {
	const pr = git.lastKnownPrFor(target);
	return pr ? pendingPrNotice(pr) : null;
}

/**
 * Generate a title/description (unless given) and open a PR from the target's
 * branch into its default branch. The caller pushes first. With
 * `guardPending`, a PR that became only last known during generation stops it
 * with {@link PendingPrSkip} before the request is sent.
 */
export async function createPrForTarget(
	opts: CreatePROptions,
	target: GitActionTarget,
	guardPending = false
): Promise<{ url: string; number: number }> {
	if (target.workerTarget) throw new Error('Create a session on the selected worker before opening a pull request');
	const { projectId, worktreeId, sessionId } = target;
	const base = opts.base ?? target.base ?? 'main';
	const head = target.head;
	if (!head) throw new Error('No current branch to open a pull request from');
	let title = opts.title?.trim();
	let body = opts.body;
	if (!title) {
		const gen = await generatePRDescription(projectId, { base_branch: base, model: opts.generationModel }, worktreeId, sessionId);
		title = gen.title;
		body = body ?? gen.body;
	}
	const skip = guardPending ? pendingPrSkipFor(target) : null;
	if (skip) throw new PendingPrSkip(skip);
	const pr = await createPullRequest(projectId, { title, body: body ?? '', head, base, draft: opts.draft ?? false, session_id: sessionId });
	return { url: pr.url, number: pr.number };
}

export interface CommitRun {
	target: GitActionTarget;
	plan: { nextStep: CommitNextStep; newBranch: string | null; prSkipped: string | null };
	userMessage?: string;
	includeUnstaged: boolean;
	generationModel?: string;
	/** Whether the chat the commit was started from is still the active one. */
	isTargetActive: () => boolean;
	openPr: (url: string) => void;
}

/** Run the planned chain in the progress popover. Throws on a failed step. */
export async function runCommitChain(run: CommitRun): Promise<void> {
	const { target, plan, userMessage, includeUnstaged, generationModel } = run;
	const nextStep = plan.nextStep;
	const steps: { id: string; label: string }[] = [];
	if (!userMessage) steps.push({ id: 'message', label: 'Generate commit message' });
	if (plan.newBranch !== null) steps.push({ id: 'branch', label: 'Create branch' });
	steps.push({ id: 'commit', label: 'Commit changes' });
	if (nextStep === 'push' || nextStep === 'pr') steps.push({ id: 'push', label: 'Push to remote' });
	if (nextStep === 'pr' || plan.prSkipped) steps.push({ id: 'pr', label: 'Open pull request' });

	gitOperations.begin('Commit', steps);
	let message = userMessage;
	if (!message) {
		gitOperations.setStep('message', 'running');
		const gen = await generateCommitMessage(target.projectId, { include_unstaged: includeUnstaged, model: generationModel }, target.worktreeId, target.sessionId ?? target.workerTarget);
		message = gen.message;
		gitOperations.setStep('message', 'done');
	}

	let commitTarget = target;
	let newBranch: string | undefined;
	if (plan.newBranch !== null) {
		newBranch = plan.newBranch || branchNameFromMessage(message ?? '');
		gitOperations.setStep('branch', 'running', { detail: newBranch });
		commitTarget = { ...target, head: newBranch };
	}

	gitOperations.setStep('commit', 'running');
	await git.commitChanges(message, includeUnstaged, target, newBranch);
	if (newBranch) gitOperations.setStep('branch', 'done', { detail: newBranch });
	gitOperations.setStep('commit', 'done');

	if (nextStep === 'push' || nextStep === 'pr') {
		gitOperations.setStep('push', 'running');
		await git.pushCommits(newBranch, true, false, commitTarget);
		gitOperations.setStep('push', 'done');
	}

	let skipped = plan.prSkipped;
	let prInfo: { url: string; number: number } | null = null;
	if (nextStep === 'pr') {
		// A new branch has no PR yet, so only a same-branch step is checked.
		const sameBranch = plan.newBranch === null;
		skipped = sameBranch ? pendingPrSkipFor(commitTarget) : null;
		if (!skipped) {
			gitOperations.setStep('pr', 'running');
			try {
				prInfo = await createPrForTarget({ generationModel }, commitTarget, sameBranch);
			} catch (e) {
				if (!(e instanceof PendingPrSkip)) throw e;
				skipped = e.message;
			}
		}
		if (prInfo) {
			gitOperations.setStep('pr', 'done', { detail: `#${prInfo.number}` });
			if (run.isTargetActive()) git.refreshPrState(true).catch(() => {});
		}
	}

	if (skipped) {
		// Stays until Dismiss: the PR the user chose was not opened.
		gitOperations.setStep('pr', 'skipped', { detail: skipped });
		gitOperations.succeed(null, { pin: true });
		notify(`Committed and pushed. ${skipped}`, { severity: 'warning' });
		return;
	}
	gitOperations.succeed();
	if (prInfo) {
		const url = prInfo.url;
		notify(`Opened pull request #${prInfo.number}`, { severity: 'success', action: { label: 'View PR', onClick: () => run.openPr(url) } });
	} else {
		notify('Committed changes', { severity: 'success' });
	}
}
