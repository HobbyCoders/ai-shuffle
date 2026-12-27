// Journey: a message sent while the agent works, and "Send now" on it.
//
// By default the running command finishes and the agent reads the message
// before it starts anything else: the call it had lined up behind is "Not run".
// "Send now" cuts the running step (a command, or the reply being written) and
// the SAME turn carries on with the message. Either way the words show once,
// the chat never looks stopped in between, and nothing reads as a failure.
//
// Cases:
//   next-step       the message waits for the running command, then is read
//   send-now-tool   Send now during a long command
//   send-now-reply  Send now while a long reply is streaming
//   send-now-stop   Stop right after Send now: the message has one outcome

import { runJourney } from './runner.mjs';
import {
	PROJECT,
	SLOW_REPLY,
	countText,
	countUserRows,
	expect,
	openNewChat,
	pickAccess,
	scriptTag,
	typeAndSend,
	uniq,
	waitChat,
	waitSeated,
	waitTurnSettled,
	watchUserText
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { STOP_SELECTOR, expectStopFollowsStreaming, markTime } from './lib/timeline.mjs';

const PENDING = '.pending-messages [role="article"]';
const READ_IT = 'Read your message and carried on.';

const pendingRow = (page) => page.locator('.pending-messages .pending-actions');

/** A project chat, so commands have a checkout; Bypass, so none of them asks. */
async function openToolChat(ctx) {
	await openNewChat(ctx, { project: PROJECT });
	await pickAccess(ctx.page, 'Bypass');
	await ctx.page.waitForTimeout(800);
}

/** Send a second message while the first turn runs; resolves once it is queued. */
async function sendMeanwhile(page, text) {
	const seen = await watchUserText(page, text);
	await typeAndSend(page, text);
	await page.locator(PENDING).filter({ hasText: text }).waitFor({ timeout: 5000 });
	await page.locator('.pending-messages [data-queue-confirmed="true"]').waitFor({ timeout: 15_000 });
	return seen;
}

/**
 * Start the two-command turn and wait until the long one is running. `pace`:
 * { tps } slows the answer that follows the message, and nothing before it;
 * { latency_ms } holds back each of the model's replies.
 */
async function startLongCommand(page, variant, pace) {
	await typeAndSend(page, `check tok-${uniq()} ${scriptTag(variant, 'tool-steer', pace)}`);
	await waitChat(page, { streaming: 'true' });
	await page.getByRole('button', { name: /long-check-started.*Running/ }).first().waitFor({ timeout: 60_000 });
}

async function pressSendNow(page) {
	const button = pendingRow(page).getByRole('button', { name: 'Send now' });
	await button.waitFor();
	// Delivery can remove the row before a poll from here sees it, so the page notes what the press shows.
	await page.evaluate(() => {
		const row = () => document.querySelector('.pending-messages .pending-actions');
		const top = () => [...row().querySelectorAll('button')].find((el) => el.textContent.includes('Send now')).getBoundingClientRect().top;
		const press = (window.__sendNowPress = { before: top(), after: null });
		new MutationObserver((_, observer) => {
			const hint = [...(row()?.children ?? [])].find((el) => el.textContent.includes('Sending now…'));
			const box = hint?.getBoundingClientRect();
			if (!box?.width || !box.height || !hint.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return;
			observer.disconnect();
			press.after = top();
		}).observe(document, { childList: true, subtree: true, characterData: true, attributes: true });
	});
	await button.click();
	// The press answers at once, and nothing in the row moves under the finger.
	await page.waitForFunction(() => window.__sendNowPress.after !== null, null, { timeout: 1000 });
	const { before, after } = await page.evaluate(() => window.__sendNowPress);
	expect(Math.abs(after - before) < 1, 'the row keeps its height when the hint changes');
}

/** How many words of the answer to the message the chat shows. */
async function answerWords(page) {
	const chat = await page.getByRole('log', { name: 'Conversation messages' }).innerText();
	const words = READ_IT.split(' ');
	return words.findLastIndex((_, i) => chat.includes(words.slice(0, i + 1).join(' '))) + 1;
}

/** The cards of the two commands, read from the opened work log. */
async function expectCards(page, labels) {
	const log = page.getByRole('region', { name: 'Work log' }).last();
	const toggle = log.getByRole('button', { name: /work details/ }).first();
	if ((await toggle.count()) && (await toggle.getAttribute('aria-expanded')) !== 'true') await toggle.click();
	for (const label of labels) await page.getByRole('button', { name: label }).first().waitFor({ timeout: 10_000 });
	expect((await page.getByRole('button', { name: /^Bash: .*Failed$/ }).count()) === 0, 'no command reads as failed');
}

async function expectDeliveredOnce(page, text, seen) {
	const peak = await seen();
	expect(peak.max === 1, `the message showed ${peak.max} times at once (at ${peak.at}ms)`);
	expect((await countUserRows(page, text)) === 1, 'the message is delivered once');
	expect((await page.locator(PENDING).count()) === 0, 'no pending bubble left behind');
}

/** The cut reply, the message, then its answer in a row of its own. */
async function expectReplyMessageAnswer(page, text) {
	const rows = await page.locator('.sequence-row').allTextContents();
	const [first, mine, answer] = [SLOW_REPLY.start, text, 'Fake AI here'].map((part) => rows.findIndex((row) => row.includes(part)));
	expect(first >= 0 && first < mine && mine < answer, `reply, message, answer in order (rows ${first}, ${mine}, ${answer})`);
}

const verifyStop = ({ recording }) =>
	expectStopFollowsStreaming(recording, { from: markTime(recording, 'send the first') });

await runJourney({
	name: 'send-now',
	throttles: ['fast'],
	recorder: { selectors: [STOP_SELECTOR, `pending=${PENDING}`] },
	cases: [
		{
			name: 'next-step',
			setup: openToolChat,
			async act({ page, mark, variant }) {
				await mark('send the first');
				// The hint names the running tool only in a page that saw the model write the call: its feed must be open by then.
				await startLongCommand(page, variant, { latency_ms: 2000 });
				await mark('send while it runs');
				const text = `instead tok-${uniq()}`;
				const seen = await sendMeanwhile(page, text);
				await pendingRow(page).getByText(/^Not seen yet · .+ running$/).waitFor({ timeout: 5000 });
				await waitTurnSettled(page, { text: READ_IT, messagesAtLeast: 3 });
				await expectDeliveredOnce(page, text, seen);
				await mark('open the work log');
				await expectCards(page, [/long-check-started.*Complete$/, /second-check-ran.*Not run$/]);
			},
			verify: verifyStop
		},
		{
			name: 'send-now-tool',
			setup: openToolChat,
			async act({ page, mark, variant, log }) {
				await mark('send the first');
				await startLongCommand(page, variant);
				await mark('send while it runs');
				const text = `instead tok-${uniq()}`;
				const seen = await sendMeanwhile(page, text);
				await mark('send now');
				const t0 = Date.now();
				await pressSendNow(page);
				await page.getByText(READ_IT, { exact: false }).last().waitFor({ timeout: 8000 });
				log(`answered ${Date.now() - t0}ms after Send now`);
				await waitTurnSettled(page, { text: READ_IT, messagesAtLeast: 3 });
				await expectDeliveredOnce(page, text, seen);
				await mark('open the work log');
				// The stopped command's cell never reached the second one.
				await expectCards(page, [/long-check-started.*Stopped$/]);
				expect((await page.getByRole('button', { name: /second-check-ran/ }).count()) === 0, 'the command behind it never started');
			},
			verify: verifyStop
		},
		{
			name: 'send-now-reply',
			async setup(ctx) {
				ctx.state = {};
				await openNewChat(ctx);
				await ctx.page.waitForTimeout(800);
			},
			async act({ page, mark, variant, log, state }) {
				await mark('send the first');
				await typeAndSend(page, `first tok-${uniq()} ${scriptTag(variant, 'slow', { tps: 2 })}`);
				await page.getByText(SLOW_REPLY.start, { exact: false }).first().waitFor({ timeout: 60_000 });
				await waitChat(page, { streaming: 'true' });
				await mark('send while it streams');
				const text = `instead tok-${uniq()}`;
				const seen = await sendMeanwhile(page, text);
				await mark('send now');
				const t0 = Date.now();
				await pressSendNow(page);
				await page.locator(PENDING).waitFor({ state: 'detached', timeout: 8000 });
				log(`delivered ${Date.now() - t0}ms after Send now`);
				await waitTurnSettled(page, { messagesAtLeast: 4 });
				await expectDeliveredOnce(page, text, seen);
				state.text = text;
				await expectReplyMessageAnswer(page, text);
				// What was already written stays; the rest of it never came.
				expect((await page.getByText(SLOW_REPLY.start, { exact: false }).count()) > 0, 'the partial reply is kept');
				expect((await page.getByText(SLOW_REPLY.end, { exact: false }).count()) === 0, 'the old reply did not go on');
			},
			// Not recorded: a reload replaces the page.
			async verify({ page, recording, state }) {
				verifyStop({ recording });
				await page.reload();
				await waitChat(page, { surface: 'active', streaming: 'false', messagesAtLeast: 4 });
				await expectReplyMessageAnswer(page, state.text);
			}
		},
		{
			name: 'send-now-stop',
			async setup(ctx) {
				ctx.state = {};
				await openToolChat(ctx);
			},
			async act({ page, mark, variant, log, state }) {
				await mark('send the first');
				// A word every 2 s: the answer takes 10 s, so Stop always meets a running turn.
				await startLongCommand(page, variant, { tps: 0.5 });
				const text = `instead tok-${uniq()}`;
				const seen = await sendMeanwhile(page, text);
				// On the phone Stop is back where Send was a moment ago.
				await waitSeated(page, 'Stop generating');
				await mark('send now, then stop');
				await pendingRow(page).getByRole('button', { name: 'Send now' }).click();
				await page.waitForTimeout(100);
				await page.getByRole('button', { name: 'Stop generating' }).click();
				await waitChat(page, { streaming: 'false' });
				await page.locator(PENDING).waitFor({ state: 'detached', timeout: 10_000 });
				await page.waitForTimeout(500); // what had arrived before the Stop is painted by now
				const words = await answerWords(page);
				expect(words < READ_IT.split(' ').length, `Stop cut the answer short (${words} words)`);
				await page.waitForTimeout(2500); // a late second verdict, or the answer's next word, would land here
				const peak = await seen();
				expect(peak.max === 1, `the message showed ${peak.max} times at once (at ${peak.at}ms)`);
				state.outcome = async () => {
					const shown = await countText(page, text);
					expect(shown === 1, `the message shows once (${shown})`);
					const now = await answerWords(page);
					expect(now === words, `the stopped answer did not go on (${words} words, then ${now})`);
					return (await page.locator('[data-not-sent="true"]').filter({ hasText: text }).count()) ? 'not sent' : 'read';
				};
				state.live = await state.outcome();
				log(`the message was ${state.live}; ${words} words of the answer`);
			},
			// Not recorded: a reload replaces the page.
			async verify({ page, state: { outcome, live } }) {
				await page.reload();
				await waitChat(page, { surface: 'active', streaming: 'false', messagesAtLeast: 2 });
				expect((await outcome()) === live, `a reload still says ${live}`);
			}
		}
	],
	allow: DEV_INSTANCE_NOISE
});
