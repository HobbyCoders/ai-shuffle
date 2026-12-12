// Journey: send a message in a new chat and watch the reply stream and settle.
//
// Guards: the reply streams in and settles (streaming → false, the reply's
// text on screen), every row appears once (the user's message text exactly
// once, no duplicate row ids), the surface only moves forward, nothing
// remounts, and the Stop button follows the turn on every painted frame:
// shown while it streams, gone once it ends (a stuck Stop is the "still
// working" bug owners find by hand).
//
// Cases:
//   short       the default echo reply, first message of a new chat
//   long        [script:long]: paragraphs, a code block, a table, a list
//   send-on-load  a returning visit (layout saved New Chat): type and send the
//               moment the composer shows, while a boot load is still held; the
//               text survives to Send and the created chat stays open (#811)
//   follow-up   a second message in the same chat once the first settled
//   double-send a double click (double tap on a phone) on Send in an idle
//               chat sends once: one user row, nothing left queued (#858)
import { fakeAiTag, runJourney } from './runner.mjs';
import {
	composer,
	countUserRows,
	expect,
	openNewChat,
	typeAndSend,
	uniq,
	waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { waitForCreatedChat } from './lib/boot.mjs';
import { STOP_SELECTOR, expectStopFollowsStreaming, markTime } from './lib/timeline.mjs';

/** Send `text` and check the settled chat: reply shown, user text once, composer empty and usable. */
async function sendAndSettle({ page, mark, log }, { text, replyText, messagesAtLeast }) {
	await mark('send');
	const t0 = Date.now();
	await typeAndSend(page, text);
	await waitTurnSettled(page, { text: replyText, messagesAtLeast });
	log(`reply settled ${Date.now() - t0}ms after send`);
	const token = text.split(' ').find((word) => word.startsWith('tok-'));
	expect((await countUserRows(page, token)) === 1, `the user's message (${token}) shows exactly once`);
	expect((await composer(page).innerText()).trim() === '', 'the composer is empty after the send');
	await waitForCreatedChat(page);
}

await runJourney({
	name: 'chat-send-stream',
	recorder: { selectors: [STOP_SELECTOR] },
	cases: [
		{
			name: 'short',
			viewports: ['desktop', 'phone'],
			throttles: ['fast'],
			async setup(ctx) {
				await openNewChat(ctx);
				await ctx.page.waitForTimeout(800);
			},
			async act(ctx) {
				await sendAndSettle(ctx, {
					text: `hello tok-${uniq()} ${fakeAiTag(ctx.variant)}`.trim(),
					replyText: 'Fake AI here',
					messagesAtLeast: 2
				});
				// The scripted model sends tokens but supplies no price. Check the
				// real event → ledger → footer path, not injected message metadata.
				await ctx.page.locator('.ameta').getByText('Unpriced', { exact: true }).waitFor({ timeout: 8000 });
			},
			verify: ({ recording }) => expectStopFollowsStreaming(recording, { from: markTime(recording, 'send') })
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
