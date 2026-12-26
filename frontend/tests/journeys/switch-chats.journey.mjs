// Journey: move between chats. Opening the seeded 280-row transcript for the
// first time (its history not loaded yet: the open-unloaded-chat path), then
// another chat, then back. Each open only moves forward (loading → active,
// composer moving at most once), nothing remounts, no row shows twice, and the
// reading position is sane: a chat read at the bottom comes back at its last
// rows, a chat scrolled up comes back where the reader left it.
//
// Cases:
//   away-and-back   another chat → long (first open) → the other (cached) → long
//   scrolled-up     long scrolled up 40% → the other (cached) → long: same rows on screen
//   renamed-elsewhere  a chat renamed while this tab was closed comes back under its
//                   new name, in the header too, not under the tab's saved one
//   draft-caret     a draft with the caret mid-text → long → back: typing goes in at
//                   the caret, not at the end (#864)
import { runJourney } from './runner.mjs';
import {
	SEEDED,
	chatIdByToken,
	chatState,
	expect,
	gotoApp,
	openFromSidebar,
	openNewChat,
	settleServiceWorker,
	transcriptScroll,
	typeAndSend,
	uniq,
	waitChat,
	waitChatOpen,
	waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

// The long chat's last answer (scripts/devloop/seed.py: LONG_TURNS = 70 turns, 280 rows).
const LAST_WORDS = 'Step 70 is done.';

/** The app's top bar, which names the open chat. */
const header = (page) => page.getByRole('banner');

/** The last top-level transcript row in the page. */
const lastRowInPage = (page) =>
	page.evaluate(() => {
		const rows = [...document.querySelectorAll('[role="log"] [data-ui-row]')].filter((el) => !el.parentElement?.closest('[data-ui-row]'));
		return rows[rows.length - 1]?.getAttribute('data-ui-row') ?? null;
	});

async function expectAtTail(page, what) {
	const scroll = await transcriptScroll(page);
	expect(scroll?.atBottom, `${what}: the transcript is at its bottom (${JSON.stringify(scroll)})`);
	expect(scroll.lastRow === (await lastRowInPage(page)), `${what}: the last row is on screen (${JSON.stringify(scroll)})`);
	await page.getByText(LAST_WORDS, { exact: false }).last().waitFor({ timeout: 5000 });
}

/**
 * Unrecorded: open the other chat once, in-page (a page load would drop the
 * tab's transcript cache), so the recorded switch to it is a cached open. The
 * cases judge the long chat across a switch away and back; a first open of a
 * short chat from another chat flashes the loading placeholder (#806), which no
 * marker may hide, and which open-unloaded-chat gains a case for once fixed.
 *
 * Returns what that open showed: the chat's session tag and its last row. The
 * seeded short chat is shared and writable (many journeys send into it, one
 * clears it), so a case that comes back to it judges it against what it showed
 * here, never against the seed's original rows.
 */
async function warmOtherChat(page, status) {
	await gotoApp(page, status);
	await waitChat(page, { surface: 'new' });
	await page.waitForTimeout(1000);
	await openFromSidebar(page, SEEDED.no_project);
	await waitChatOpen(page, { messagesAtLeast: 2, hold: 1000 });
	const shown = { session: (await chatState(page)).session, row: await lastRowInPage(page) };
	expect(shown.row, `the other chat shows its rows (${JSON.stringify(shown)})`);
	return shown;
}

await runJourney({
	name: 'switch-chats',
	cases: [
		{
			name: 'away-and-back',
			viewports: ['desktop', 'phone'],
			throttles: ['fast'],
			// Starts from the other chat, already opened once (warmOtherChat).
			async setup(ctx) {
				ctx.other = await warmOtherChat(ctx.page, ctx.status);
			},
			async act({ page, mark, other }) {
				await mark('open the long chat (first time)');
				await openFromSidebar(page, SEEDED.long);
				await waitChatOpen(page, { messagesAtLeast: 50 });
				await expectAtTail(page, 'first open');

				await mark('open another chat');
				await openFromSidebar(page, SEEDED.no_project);
				await waitChatOpen(page, { messagesAtLeast: 2 });
				// The same chat, back at the last row it showed before (it was read at its bottom).
				const session = (await chatState(page)).session;
				expect(session === other.session, `the other chat opened (${session}, want ${other.session})`);
				await page.getByLabel('Conversation messages').locator(`[data-ui-row=${JSON.stringify(other.row)}]`).waitFor({ timeout: 5000 });

				await mark('back to the long chat');
				await openFromSidebar(page, SEEDED.long);
				await waitChatOpen(page, { messagesAtLeast: 50 });
				await expectAtTail(page, 'coming back');
			}
		},
		{
			name: 'renamed-elsewhere',
			viewports: ['desktop', 'phone'],
			throttles: ['fast'],
			async setup(ctx) {
				const { page } = ctx;
				ctx.before = `Before ${uniq()}`;
				ctx.after = `After ${uniq()}`;
				await gotoApp(page, ctx.status);
				await settleServiceWorker(page, ctx.status);
				await openNewChat(ctx);
				await typeAndSend(page, ctx.before);
				await waitTurnSettled(page);
				await header(page).getByText(ctx.before, { exact: true }).waitFor();
			},
			async act({ page, status, mark, before, after }) {
				const app = new URL('/', status.urls.ui).toString();
				const id = await chatIdByToken(page, before);
				await mark('close the tab, then rename the chat elsewhere');
				await page.goto('about:blank');
				// Another device of the owner: no page of this tab is there to hear it.
				const renamed = await page.context().request.patch(
					new URL(`/api/v1/sessions/${id}?${new URLSearchParams({ title: after })}`, app).toString(),
					{ headers: { Origin: new URL(app).origin } }
				);
				expect(renamed.ok(), `the rename was saved (HTTP ${renamed.status()})`);
				await page.goto(app, { waitUntil: 'domcontentloaded' });
				// A new step once the recorder has seen the old page go, as reload-midstream does.
				await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
				await mark('the tab is open again');
				await waitChatOpen(page, { messagesAtLeast: 2 });
				await header(page).getByText(after, { exact: true }).waitFor({ timeout: 10_000 });
				expect(await header(page).getByText(before, { exact: true }).count() === 0, 'the header dropped the old name');
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
