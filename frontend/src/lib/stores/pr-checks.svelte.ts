import { getPullRequestInbox, type InboxPullRequest } from '$lib/api/github';

/**
 * Whether an open pull request's checks run, failed or passed. The only read
 * that says so is the pull request inbox, which asks GitHub about every
 * project's repository at once, so all chats share one answer, and it is read
 * again only while a pull request is on screen: every minute while checks run,
 * otherwise every five.
 */
const RUNNING_MS = 60_000;
const SETTLED_MS = 300_000;
const keyOf = (repo: string, number: number) => `${repo.toLowerCase()}#${number}`;

class PrChecksStore {
	private rows = $state.raw<Record<string, InboxPullRequest>>({});
	private askedAt = 0;
	private asking: Promise<void> | null = null;

	/** Null when it is not known: not read yet, not on GitHub, or not listed. */
	find(repo: string | null | undefined, number: number | null | undefined): InboxPullRequest | null {
		return (repo && number && this.rows[keyOf(repo, number)]) || null;
	}

	private load(): Promise<void> {
		return this.asking ??= getPullRequestInbox('open').then(({ items }) => {
			this.rows = Object.fromEntries(items.map((item) => [keyOf(item.repo, item.number), item]));
		}, () => { /* An old or offline worker: the pull request just reads "open". */ }).finally(() => {
			this.askedAt = Date.now();
			this.asking = null;
		});
	}

	/** Keep one pull request's state fresh while it is on screen. Returns the stop. */
	watch(repo: string, number: number): () => void {
		let timer: ReturnType<typeof setTimeout>;
		const step = async () => {
			const row = this.find(repo, number);
			const every = row?.checks === 'pending' ? RUNNING_MS : SETTLED_MS;
			// Not listed yet: a pull request just opened from this chat.
			const due = !document.hidden && Date.now() - this.askedAt >= (row ? every : RUNNING_MS);
			if (due) await this.load();
			if (!stopped) timer = setTimeout(step, 15_000);
		};
		let stopped = false;
		timer = setTimeout(step, 0);
		return () => { stopped = true; clearTimeout(timer); };
	}
}

export const prChecks = new PrChecksStore();
