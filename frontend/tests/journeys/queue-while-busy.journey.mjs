// Journey: send a second message while the first reply is still streaming.
// The second message must show as queued/pending right away (the user can see
// it was taken), be delivered exactly once after the first turn, and get its
// own reply. At no point may it show twice (queued bubble and
// delivered row together, or two rows), and nothing may remount.
import { fakeAiTag, runJourney } from './runner.mjs';
import {
	SEEDED,
	SLOW_REPLY,
	api,
	chatIdByToken,
	composer,
	countUserRows,
	expect,
	holdBootLoad,
	openFromSidebar,
	openNewChat,
	scriptTag,
	stopButton,
	typeAndSend,
	uniq,
	waitApp,
	waitChat,
	waitChatOpen,
	waitTurnSettled,
	watchUserText
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { STOP_SELECTOR, expectStopFollowsStreaming, markTime } from './lib/timeline.mjs';

await runJourney({
	name: 'queue-while-busy',
	viewports: ['desktop'],
	throttles: ['fast'],
	recorder: { selectors: [STOP_SELECTOR, 'pending=.pending-messages [role="article"]'] },
	cases: [
		{
			name: 'queue',
			async setup(ctx) {
				await openNewChat(ctx);
				await ctx.page.waitForTimeout(800);
			},
			async act({ page, mark, variant, log }) {
				await mark('send the first');
				await typeAndSend(page, `first tok-${uniq()} ${scriptTag(variant, 'slow', { tps: 5 })}`);
				await page.getByText(SLOW_REPLY.start, { exact: false }).first().waitFor({ timeout: 60_000 });
				await waitChat(page, { streaming: 'true' });

				await mark('send while busy');
				const second = `tok-${uniq()}`;
				const seen = await watchUserText(page, second);
				const t0 = Date.now();
				await typeAndSend(page, `queued ${second} ${fakeAiTag(variant)}`.trim());
				// Taken at once: the message shows (queued, or already a row) within a moment.
				await page.waitForFunction(
					(n) =>
						[...document.querySelectorAll('[data-user-turn-id], .pending-messages [role="article"]')].some((el) =>
							(el.textContent || '').includes(n)
						),
					second,
					{ timeout: 3000, polling: 'raf' }
				);
				log(`second message on screen ${Date.now() - t0}ms after send`);

				// The first reply finishes, then the second is delivered and answered.
				await page.getByText(SLOW_REPLY.end, { exact: false }).first().waitFor({ timeout: 90_000 });
				await waitTurnSettled(page, { text: `You said: “queued ${second}`, messagesAtLeast: 4, timeout: 90_000 });
				const peak = await seen();
				expect(peak.max === 1, `the queued message showed ${peak.max} times at once (at ${peak.at}ms)`);
				expect((await countUserRows(page, second)) === 1, 'the queued message is delivered once');
				expect((await page.locator('.pending-messages [role="article"]').count()) === 0, 'no pending bubble left behind');
			},
			verify({ recording }) {
				expectStopFollowsStreaming(recording, { from: markTime(recording, 'send the first') });
			}
		},
		{
			// A chat opened while the app was still starting never got its socket,
			// so a message another device queued in it stayed off this screen until
			// the running turn ended. The rest of the page looked live: the reply
			// itself streams over a different connection.
			name: 'from-another-device',
			async setup(ctx) {
				const { page, status, variant } = ctx;
				await openNewChat(ctx);
				const token = `tok-${uniq()}`;
				await typeAndSend(page, `${token} ${fakeAiTag(variant)}`.trim());
				await waitTurnSettled(page, { messagesAtLeast: 2 });
				const id = await chatIdByToken(page, token);
				ctx.title = (await api(page, 'GET', `/sessions/${id}`)).title;
				ctx.other = await page.context().browser().newContext();
				await ctx.other.addCookies(await page.context().cookies());
				ctx.otherPage = await ctx.other.newPage();
				await ctx.otherPage.goto(status.urls.ui);
				await waitApp(ctx.otherPage);
				await openFromSidebar(ctx.otherPage, ctx.title);
				await waitChatOpen(ctx.otherPage);
				// Leave the chat, so the reload lands elsewhere and a click opens it.
				await openFromSidebar(page, SEEDED.no_project);
				await page.locator('[data-user-turn-id]').filter({ hasText: token }).waitFor({ state: 'detached' });
				await waitChatOpen(page);
				await holdBootLoad(page, '/api/v1/preferences/all', 12_000, { releaseOnSignal: true });
				await page.reload({ waitUntil: 'domcontentloaded' });
				await composer(page).waitFor({ timeout: 60_000 });
				await page.waitForFunction(() => window.__journeyBootHold.startedAt !== null);
				await openFromSidebar(page, ctx.title);
				await page.locator('[data-user-turn-id]').filter({ hasText: token }).waitFor({ timeout: 10_000 });
				expect(await page.evaluate(() => window.__journeyBootHold.releasedAt === null), 'the chat opened before startup finished');
				await page.evaluate(() => window.__journeyBootHold.release());
				await waitChatOpen(page);
			},
			async act({ page, other, otherPage, mark, variant, log }) {
				try {
					await mark('another device sends');
					await typeAndSend(otherPage, `first tok-${uniq()} ${scriptTag(variant, 'slow', { tps: 5 })}`);
					await waitChat(page, { streaming: 'true' });

					await mark('another device sends while busy');
					const queued = `tok-${uniq()}`;
					const t0 = Date.now();
					await typeAndSend(otherPage, `queued ${queued} ${fakeAiTag(variant)}`.trim());
					await page.locator('.pending-messages [role="article"]').filter({ hasText: queued }).waitFor({ timeout: 3000 });
					log(`the other device's message on screen ${Date.now() - t0}ms after send`);

					await waitTurnSettled(page, { text: `You said: “queued ${queued}`, messagesAtLeast: 6, timeout: 90_000 });
					expect((await countUserRows(page, queued)) === 1, 'the queued message is delivered once');
					expect((await page.locator('.pending-messages [role="article"]').count()) === 0, 'no pending bubble left behind');
				} finally {
					await other.close();
				}
			}
		},
		{
			// Stop aborts queued messages on purpose (they must not run), but the
			// words must survive: each one becomes its own "Not sent (stopped)" row
			// that stays across a reload and never touches what is in the composer,
			// and restoring one keeps whatever is already typed there.
			name: 'stop-keeps-queued-text',
			async setup(ctx) {
				await openNewChat(ctx);
				await ctx.page.waitForTimeout(800);
			},
			async act({ page, mark, variant, log }) {
				const first = `tok-${uniq()}`;
				const second = `tok-${uniq()}`;
				const draft = `half-typed tok-${uniq()}`;
				const notSent = (text) => page.locator('[data-not-sent="true"]').filter({ hasText: text });
				const composerText = () => page.locator('[contenteditable="true"]').first().innerText();

				await mark('send');
				await typeAndSend(page, `stream tok-${uniq()} ${scriptTag(variant, 'slow', { tps: 2 })}`);
				await page.getByText(SLOW_REPLY.start, { exact: false }).first().waitFor({ timeout: 60_000 });
				await waitChat(page, { streaming: 'true' });

				await mark('queue two');
				await typeAndSend(page, `queued ${first}`);
				await page.locator('.pending-messages [role="article"]').filter({ hasText: first }).waitFor({ timeout: 5000 });
				await typeAndSend(page, `queued ${second}`);
				await page.locator('.pending-messages [role="article"]').filter({ hasText: second }).waitFor({ timeout: 5000 });

				await mark('type a draft');
				await page.locator('[contenteditable="true"]').first().click();
				await page.keyboard.type(draft);

				await mark('stop');
				await stopButton(page).click();
				await waitChat(page, { streaming: 'false' }, { timeout: 15_000 });
				await stopButton(page).waitFor({ state: 'detached', timeout: 5000 });
				await notSent(first).waitFor({ timeout: 5000 });
				await notSent(second).waitFor({ timeout: 5000 });
				expect((await page.locator('.pending-messages [role="article"]').count()) === 0, 'no pending bubble left behind');
				expect((await composerText()).includes(draft), 'Stop left the draft in the composer alone');
				expect(!(await composerText()).includes(first), 'Stop did not write queued text into the composer');
				await page.locator('[data-testid="reply-stopped"]').first().waitFor({ timeout: 5000 });

				// Stay stopped: neither message may start a turn on its own.
				await page.waitForTimeout(3000);
				const state = await page.evaluate(() => document.querySelector('[data-ui-state="chat"]').getAttribute('data-ui-streaming'));
				expect(state === 'false', 'still not streaming 3s after Stop');
				expect((await page.getByText(`You said: “queued ${first}`, { exact: false }).count()) === 0, 'the queued message never ran');

				await mark('reload');
				await page.reload({ waitUntil: 'domcontentloaded' });
				// A new step once the recorder has seen the old page go: the reload
				// itself is not the app going backwards; what boots next is judged.
				await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
				await mark('page reloaded');
				await notSent(first).waitFor({ timeout: 30_000 });
				await notSent(second).waitFor({ timeout: 5000 });
				await waitChat(page, { streaming: 'false' }, { timeout: 15_000 });
				await page.locator('[data-testid="reply-stopped"]').first().waitFor({ timeout: 5000 });
				// A not-sent row must not take over the viewport: the reply it follows
				// stays on screen with it after a reload.
				await page.waitForTimeout(500);
				const onScreen = await page.evaluate(() => {
					const box = document.querySelector('.msg-scroll').getBoundingClientRect();
					const stopped = document.querySelector('.msg-scroll [data-testid="reply-stopped"]');
					const top = stopped.getBoundingClientRect().top;
					return top >= box.top && top < box.bottom;
				});
				expect(onScreen, 'the stopped reply is in view after reload');

				// A composer that already holds text keeps it when a row is restored.
				await page.locator('[contenteditable="true"]').first().click();
				await page.keyboard.type(draft);

				await mark('restore one');
				await notSent(first).getByRole('button', { name: 'Restore to composer' }).click();
				await notSent(first).waitFor({ state: 'detached', timeout: 10_000 });
				await page.waitForFunction((t) => document.querySelector('[contenteditable="true"]')?.innerText.includes(t), `queued ${first}`, { timeout: 10_000 });
				const merged = await composerText();
				log(`composer after restore: ${merged.replace(/\s+/g, ' ')}`);
				expect(merged.includes(draft), 'restoring kept the draft');
				expect((await notSent(second).count()) === 1, 'the other not-sent row is still there');

				await mark('reload after restore');
				await page.reload({ waitUntil: 'domcontentloaded' });
				await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
				await mark('page reloaded after restore');
				await notSent(second).waitFor({ timeout: 30_000 });
				expect((await notSent(first).count()) === 0, 'a restored row stays gone after reload');
			},
			verify({ recording }) {
				expectStopFollowsStreaming(recording, { from: markTime(recording, 'send') });
			}
		},
	],
	allow: [...DEV_INSTANCE_NOISE]
});
