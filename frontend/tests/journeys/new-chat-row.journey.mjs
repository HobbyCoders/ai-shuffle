// Journey: the new-session row under the composer holds still while a person
// uses it (product review 2026-12-02, journey 2).
//
// Cases:
//   worktree-toggle-holds-still (desktop)
//                   new chat in a git project: press Worktree off and on again.
//                   The Worktree control stays under the pointer: the branch
//                   word before it changes (or goes) inside a reserved track,
//                   so nothing after it moves (it jumped about 196 px).
//   branch-word-settles-once (desktop)
//                   switch to another project and back with Cmd/Ctrl+P: each
//                   time the branch word shows one fixed-width
//                   placeholder until the repository's default branch is known,
//                   then its final label. It used to read "New branch from the
//                   default branch", then the branch of whatever repository the
//                   git store held before, then the real one.
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, expect, openNewChat, settleServiceWorker, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';

const hero = (page) => page.getByRole('region', { name: 'New chat' });
const worktreeSwitch = (page) => hero(page).getByRole('button', { name: /^Runs in (a worktree|the main checkout)/ });

/** The Worktree control's left edge inside the row's own scroll content (the phone row scrolls sideways). */
async function switchLeft(page) {
	return worktreeSwitch(page).evaluate((button) => {
		const row = button.closest('.ns-context');
		return Math.round((button.getBoundingClientRect().left - row.getBoundingClientRect().left + row.scrollLeft) * 10) / 10;
	});
}

/** Press Worktree and wait for it to flip; returns its left edge once the row has painted twice. */
async function toggle(page, log) {
	const before = await worktreeSwitch(page).getAttribute('aria-pressed');
	await worktreeSwitch(page).click();
	await page.waitForFunction((was) => {
		const b = [...document.querySelectorAll('.ns-context button[aria-pressed]')].find((n) => /^Runs in /.test(n.getAttribute('aria-label') ?? ''));
		return b && b.getAttribute('aria-pressed') !== was;
	}, before, { timeout: 5000 });
	await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
	const left = await switchLeft(page);
	log(`worktree ${before === 'true' ? 'off' : 'on'}: left ${left}`);
	return left;
}

await runJourney({
	name: 'new-chat-row',
	cases: [
		{
			name: 'worktree-toggle-holds-still',
			// The phone keeps Worktree in Chat controls, not in this row.
			viewports: ['desktop'],
			async setup(ctx) {
				await settleServiceWorker(ctx.page, ctx.status);
				await openNewChat(ctx, { project: PROJECT });
				await worktreeSwitch(ctx.page).waitFor({ timeout: 30_000 });
				// The branch word and git status settle first; this case is about the press.
				await ctx.page.waitForTimeout(1500);
			},
			async act({ page, mark, log }) {
				const start = await switchLeft(page);
				log(`worktree start: left ${start}`);
				await mark('press Worktree');
				const first = await toggle(page, log);
				expect(Math.abs(first - start) <= 1, `the Worktree control stays put when pressed (moved ${first - start}px)`);
				await mark('press Worktree again');
				const second = await toggle(page, log);
				expect(Math.abs(second - start) <= 1, `the Worktree control stays put when pressed back (moved ${second - start}px)`);
			}
		},
		{
			name: 'branch-word-settles-once',
			viewports: ['desktop'],
			async setup(ctx) {
				await settleServiceWorker(ctx.page, ctx.status);
				await openNewChat(ctx, { project: PROJECT });
				await worktreeSwitch(ctx.page).waitFor({ timeout: 30_000 });
				if ((await worktreeSwitch(ctx.page).getAttribute('aria-pressed')) !== 'true') await toggle(ctx.page, () => {});
				await ctx.page.waitForTimeout(1500);
			},
			async act({ page, mark, log, variant }) {
				// Every label and width the worktree branch word shows from the send on.
				await page.evaluate(() => {
					const seen = (window.__branchWords = []);
					const sample = () => {
						const word = document.querySelector('[data-branch-word], button[aria-label^="Worktree branch:"]');
						const entry = word ? {
							text: word.querySelector('.sentence-tok-label, .branch-name')?.textContent?.trim() ?? '',
							pending: word.hasAttribute('data-pending'),
							width: Math.round(word.getBoundingClientRect().width)
						} : null;
						const key = JSON.stringify(entry);
						if (key !== seen.at(-1)?.key && seen.length < 60) seen.push({ key, ...entry });
						window.__branchWordsFrame = requestAnimationFrame(sample);
					};
					sample();
				});
				const token = `tok-${uniq()}`;
				await mark('send the first message in a worktree');
				await typeAndSend(page, `row ${token} ${fakeAiTag(variant)}`.trim());
				await waitTurnSettled(page, { text: `You said: “row ${token}` });
				const words = await page.evaluate(() => {
					cancelAnimationFrame(window.__branchWordsFrame);
					return window.__branchWords.filter((w) => w.key !== 'null').map(({ key, ...w }) => w);
				});
				log(`branch words ${JSON.stringify(words)}`);
				// The new-session word before the send, then the chat's word: one final label after it.
				const sent = words.slice(words.findIndex((w) => !/^New branch from /.test(w.text)));
				expect(sent.length > 0, 'the chat shows its worktree branch');
				const labels = [...new Set(sent.filter((w) => !w.pending).map((w) => w.text))];
				expect(labels.length === 1, `after the send the branch word shows one final label, not ${JSON.stringify(labels)}`);
				const widths = [...new Set(sent.filter((w) => w.pending).map((w) => w.width))];
				expect(widths.length <= 1, `the placeholder keeps one width (${JSON.stringify(widths)})`);
			}
		}
	],
	allow: [
		{
			kind: 'failed_requests',
			status: 403,
			url: /\/preferences(\/|$)/,
			reason: 'the preview cookie may not write preferences (devloop safety rule)'
		},
		{
			kind: 'failed_requests',
			status: 401,
			url: /\/api\/v1\/projects\/[^/]+\/github\/pulls(\?|$)/,
			reason: 'the dev instance has no GitHub sign-in'
		}
	]
});
