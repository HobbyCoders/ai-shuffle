// Journey: the new-session row under the composer holds still while a person
// uses it (product review 2026-12-02, journey 2).
//
// Cases:
//   worktree-toggle-holds-still (desktop)
//                   new chat in a git project: press Worktree off and on again.
//                   The Worktree control stays under the pointer: it comes
//                   before the branch word, so the word appearing or going
//                   after it moves nothing (it jumped about 196 px).
//   branch-word-settles-once, branch-word-settles-once-attachment (desktop)
//                   first send in Auto worktree mode (a text message, then an
//                   attachment-only one, with the worktree create held): from
//                   the send on, the branch word shows one fixed-width
//                   placeholder, then its final label. It used to read "Auto
//                   from the default branch", then a provisional name, then
//                   the real one.
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, composer, expect, openNewChat, sendButton, settleServiceWorker, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';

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

/**
 * The worktree branch word: the new-chat row's, the chat bar's while the
 * worktree is being created, then the open chat's locked checkout chip.
 */
const BRANCH_WORD = '[data-branch-word], button[aria-label^="Worktree branch:"], .checkout-lock';

/**
 * Hold the first send's worktree create for a moment, page-side (the built
 * app's service worker makes the requests page.route would see), so the row
 * swap and the provisional branch name happen while the create is pending.
 */
async function holdWorktreeCreate(page, ms) {
	await page.addInitScript((delay) => {
		const original = window.fetch.bind(window);
		window.fetch = async (input, init) => {
			const url = typeof input === 'string' ? input : input.url;
			const method = (init?.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
			if (method === 'POST' && /\/api\/v1\/sessions\/with-worktree(\?|$)/.test(new URL(url, location.href).pathname)) {
				await new Promise((done) => setTimeout(done, delay));
			}
			return original(input, init);
		};
	}, ms);
}

/**
 * The worktree branch word from the first send on: one fixed-width
 * placeholder, then its final label. `send` is 'text' or 'attachment' (an
 * attachment-only message names its branch in the same turn it starts the
 * create, and the new-chat row gives way to the chat's bar in that update).
 */
function branchWordCase(name, send) {
	return {
		name,
		viewports: ['desktop'],
		async setup(ctx) {
			await holdWorktreeCreate(ctx.page, 1500);
			await settleServiceWorker(ctx.page, ctx.status);
			await openNewChat(ctx, { project: PROJECT });
			await worktreeSwitch(ctx.page).waitFor({ timeout: 30_000 });
			if ((await worktreeSwitch(ctx.page).getAttribute('aria-pressed')) !== 'true') await toggle(ctx.page, () => {});
			await ctx.page.waitForTimeout(1500);
		},
		async act({ page, mark, log, variant }) {
			// Every label and width the worktree branch word shows from the send on.
			await page.evaluate((BRANCH_WORD) => {
				const seen = (window.__branchWords = []);
				const sample = () => {
					const word = document.querySelector(BRANCH_WORD);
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
			}, BRANCH_WORD);
			// Letters only: the branch is named from the words before the first
			// one holding a digit, so this word keeps each run's branch distinct
			// (a taken name would come back 409 and be renamed).
			const token = `tok${uniq().replace(/\d/g, (d) => 'ghijklmnop'[d])}`;
			if (send === 'attachment') {
				await mark('send only an attachment in a worktree');
				await page.locator('input[type="file"]').first().setInputFiles({ name: `${token}.txt`, mimeType: 'text/plain', buffer: Buffer.from('row\n') });
				await composer(page).locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
				await sendButton(page).click();
				await waitTurnSettled(page);
			} else {
				await mark('send the first message in a worktree');
				await typeAndSend(page, `row ${token} ${fakeAiTag(variant)}`.trim());
				await waitTurnSettled(page, { text: `You said: “row ${token}` });
			}
			await page.waitForFunction((BRANCH_WORD) => {
				const word = document.querySelector(BRANCH_WORD);
				return word && !word.hasAttribute('data-pending');
			}, BRANCH_WORD, { timeout: 30_000 }).catch(() => log('the branch word never settled; judging what was seen'));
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
			// The create is held 1.5 s, so the placeholder must be seen, at one width.
			expect(widths.length === 1, `the placeholder shows while the worktree is created, at one width (${JSON.stringify(widths)})`);
		}
	};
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
		branchWordCase('branch-word-settles-once', 'text'),
		branchWordCase('branch-word-settles-once-attachment', 'attachment')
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
