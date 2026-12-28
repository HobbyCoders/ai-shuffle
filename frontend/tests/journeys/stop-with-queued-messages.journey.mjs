// Journey: the ways Stop with messages queued can go. A Stop the server never
// confirms, or that never leaves the page; a turn the feed has not named yet; a
// parked turn and its background job; a reload or a chat switch straight after.
// Words stay shown exactly once and can always be got back.

import { join } from 'node:path';
import {
	PROJECT,
	chatState,
	expect,
	pickAccess,
	pickProject,
	scriptTag,
	stopButton,
	waitSeated,
	typeAndSend,
	uniq,
	waitChat
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { runJourney } from './runner.mjs';
import { STOP_SELECTOR } from './lib/timeline.mjs';
import { openStopChat, watchStopFrames, PAST_SETTLEMENT_MS, queueDuringASlowTurn, expectEachOnceInEveryFrame } from './lib/stop-queue.mjs';

/** The composer's Stop: a background job's row has a Stop button of its own. */
const stopGenerating = (page) => page.getByRole('button', { name: 'Stop generating' });

/** Stop asks first when background work is running, since it ends that too. */
async function stopEverything(page) {
	// Stop is back in Send's place after a queued send: it takes presses once it has been there a moment.
	await waitSeated(page, 'Stop generating');
	await stopGenerating(page).click();
	await page.getByRole('button', { name: 'Stop everything' }).click();
}

/**
 * Lets a case make this page miss the end of a turn the server really did end.
 * Set before the page loads; it starts dropping once `withholdTurnEnd` is on,
 * and stays on across a reload until it is turned off.
 */
async function canWithholdTurnEnd(page, holdFeedTail = false) {
	await page.addInitScript((holdFeedTail) => {
		const withheld = () => sessionStorage.getItem('journey-withhold-turn-end') === '1';
		const held = [];
		let feedPaused = false;
		let socketPaused = false;
		window.__releaseHeldTurnEnds = () => {
			feedPaused = false;
			socketPaused = false;
			held.splice(0).forEach(({ release }) => release());
		};
		window.__hasHeldFeedEnd = () => held.some((entry) => entry.feedEnd);
		window.__releaseFirstHeldFeedEnd = () => {
			const index = held.findIndex((entry) => entry.feedEnd);
			if (index < 0) throw new Error('No terminal feed frame is waiting');
			held.splice(index, 1)[0].release();
		};
		const feedTurnEnd = /"(?:type|event_type)"\s*:\s*"turn\.(?:completed|aborted)"/;
		const socketTurnEnd = /"(?:type|event_type)"\s*:\s*"(?:stopped|interrupted|done|turn\.completed|turn\.aborted)"/;
		const queueSnapshot = /"(?:type|event_type)"\s*:\s*"queue_updated"/;
		const realFetch = window.fetch;
		window.fetch = async (input, init) => {
			const res = await realFetch(input, init);
			if (!new Headers(init?.headers).get('accept')?.includes('text/event-stream') || !res.body) return res;
			const decoder = new TextDecoder();
			const encoder = new TextEncoder();
			let tail = '';
			const kept = res.body.pipeThrough(new TransformStream({
				transform(chunk, out) {
					tail += decoder.decode(chunk, { stream: true });
					const frames = tail.split(/\r?\n\r?\n/);
					tail = frames.pop();
					for (const frame of frames) {
						const release = () => out.enqueue(encoder.encode(`${frame}\n\n`));
						const feedEnd = feedTurnEnd.test(frame);
						if (withheld() && (feedEnd || (holdFeedTail && feedPaused))) {
							feedPaused = true;
							held.push({ release, feedEnd });
						} else release();
					}
				}
			}));
			return new Response(kept, { status: res.status, statusText: res.statusText, headers: res.headers });
		};
		const onmessage = Object.getOwnPropertyDescriptor(WebSocket.prototype, 'onmessage');
		Object.defineProperty(WebSocket.prototype, 'onmessage', {
			configurable: true,
			get: onmessage.get,
			set(handler) {
				onmessage.set.call(this, (event) => {
					const release = () => handler.call(this, event);
					const text = typeof event.data === 'string' ? event.data : '';
					if (withheld() && (socketPaused || socketTurnEnd.test(text))) {
						held.push({ release, feedEnd: false });
						return;
					}
					release();
					// The server starts the waiting message about 50ms after confirming it,
					// and that snapshot takes its bubble away. Stop here so the confirmed
					// bubble is still waiting however fast the server is.
					const waitingFor = window.__pauseSocketOnceQueued;
					if (withheld() && waitingFor && queueSnapshot.test(text) && text.includes(waitingFor)) socketPaused = true;
				});
			}
		});
	}, holdFeedTail);
}

const withholdTurnEnd = (page, on) => page.evaluate((value) => sessionStorage.setItem('journey-withhold-turn-end', value), on ? '1' : '0');

/** The recorder's next step starts once it has seen the old page go. */
async function reloadThePage(page, mark, name) {
	await mark(`reload: ${name}`);
	await page.reload({ waitUntil: 'domcontentloaded' });
	await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
	await mark(`reloaded: ${name}`);
}

const STOPPED_BUBBLE = '.pending-messages [data-queue-status="stopped"]';

await runJourney({
	name: 'stop-with-queued-messages',
	recorder: { selectors: [STOP_SELECTOR, 'pending=.pending-messages [role="article"]'] },
	cases: [
		{
			// Stop reached the server and the rows came back, but this page never
			// hears the turn end. Stop's own timeout must not leave words in a
			// bubble with no way to get them back.
			name: 'stop-timeout-still-gives-the-words-back',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await canWithholdTurnEnd(ctx.page);
				await openStopChat(ctx);
				await ctx.page.waitForTimeout(800);
			},
			async act({ page, mark, variant, log }) {
				const texts = await queueDuringASlowTurn(page, mark, variant, 2);
				const notSent = (text) => page.locator('[data-not-sent="true"]').filter({ hasText: text });
				await withholdTurnEnd(page, true);
				const collect = await watchStopFrames(page, texts);
				await mark('stop');
				const pressedAt = Date.now();
				await waitSeated(page, 'Stop generating');
				await stopButton(page).click();
				await page.waitForFunction((sel) => document.querySelectorAll(sel).length === 2, STOPPED_BUBBLE, { timeout: 8000 });
				log(`labelled bubbles at ${Date.now() - pressedAt}ms`);
				expect((await notSent(texts[0]).count()) === 0, 'the rows wait in bubbles while the turn looks live');
				await mark('timeout');
				await notSent(texts[0]).waitFor({ timeout: 15_000 });
				const waited = Date.now() - pressedAt;
				log(`rows at ${waited}ms`);
				expect(waited >= 8000, `the timeout released them, not the turn ending (${waited}ms)`);
				await waitChat(page, { streaming: 'false' }, { timeout: 5000 });
				const frames = await collect();
				expectEachOnceInEveryFrame(frames);
				await mark('restore');
				await notSent(texts[0]).getByRole('button', { name: 'Restore to composer' }).click();
				await page.waitForFunction((t) => document.querySelector('[role="textbox"][aria-label="Message"]')?.textContent?.includes(t), `queued ${texts[0]}`, { timeout: 10_000 });
				await notSent(texts[0]).waitFor({ state: 'detached', timeout: 10_000 });
				await notSent(texts[1]).getByRole('button', { name: 'Restore to composer' }).waitFor({ timeout: 5000 });
			}
		},
		{
			// Stop also ends the chat's background work, which must not bring back a
			// wake turn that sends what Stop refused.
			name: 'stop-with-a-background-job-keeps-the-words-out',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await openStopChat(ctx);
				await pickProject(ctx.page, PROJECT);
				await pickAccess(ctx.page, 'Bypass');
				await ctx.page.waitForTimeout(800);
			},
			async act({ page, mark, variant, log }) {
				const notSent = (text) => page.locator('[data-not-sent="true"]').filter({ hasText: text });
				await mark('start a background job');
				await typeAndSend(page, `job tok-${uniq()} ${scriptTag(variant, 'tool-background-stream', { tps: 2, latency_ms: 0 })}`);
				await page.locator('[data-ui-mount="MessageArea"]').getByTestId('tasks-toggle').waitFor({ timeout: 60_000 });
				await waitChat(page, { streaming: 'true' }, { timeout: 30_000 });

				await mark('queue');
				const texts = [`tok-${uniq()}`, `tok-${uniq()}`];
				for (const text of texts) {
					await typeAndSend(page, `queued ${text}`);
					await page.locator('.pending-messages [role="article"]').filter({ hasText: text }).waitFor({ timeout: 5000 });
				}
				// Watch from a confirmed queue, as the other Stop cases do. Before that,
				// a bubble can drop out on its own, with no Stop involved (issue 1052).
				await page.waitForFunction(
					(n) => document.querySelectorAll('.pending-messages [data-queue-confirmed="true"]').length === n,
					texts.length,
					{ timeout: 30_000 }
				);
				const collect = await watchStopFrames(page, texts);
				await mark('stop');
				await stopEverything(page);
				await waitChat(page, { streaming: 'false' }, { timeout: 15_000 });
				for (const text of texts) await notSent(text).waitFor({ timeout: 8000 });
				await page.waitForTimeout(PAST_SETTLEMENT_MS);
				const frames = await collect();
				expectEachOnceInEveryFrame(frames);
				const state = await chatState(page);
				log(`after Stop: ${JSON.stringify(state)}`);
				expect(state.streaming === 'false', 'still stopped well after Stop');
				expect((await page.getByText(`You said: “queued`, { exact: false }).count()) === 0, 'neither message ran');
				await notSent(texts[0]).getByRole('button', { name: 'Restore to composer' }).waitFor({ timeout: 5000 });
			}
		},
		{
			// A reload while the turn still looks live rebuilds the same hold from the
			// replayed events: bubbles again, and rows once the turn has ended.
			name: 'stop-reload-before-the-turn-ends-shows-bubbles',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await canWithholdTurnEnd(ctx.page);
				await openStopChat(ctx);
				await ctx.page.waitForTimeout(800);
			},
			async act({ page, mark, variant, log }) {
				const texts = await queueDuringASlowTurn(page, mark, variant, 2);
				const notSent = page.locator('[data-not-sent="true"]');
				await withholdTurnEnd(page, true);
				await mark('stop');
				await waitSeated(page, 'Stop generating');
				await stopButton(page).click();
				await page.waitForFunction((sel) => document.querySelectorAll(sel).length === 2, STOPPED_BUBBLE, { timeout: 8000 });

				await reloadThePage(page, mark, 'turn still looks live');
				await waitChat(page, { surface: 'active', loading: 'false', session: /^s:/, messagesAtLeast: 1 }, { timeout: 60_000 });
				await page.waitForFunction((sel) => document.querySelectorAll(sel).length === 2, STOPPED_BUBBLE, { timeout: 30_000 });
				await page.waitForTimeout(1500);
				const shown = await page.locator(STOPPED_BUBBLE).allInnerTexts();
				log(`after the reload: ${shown.length} labelled bubbles, ${await notSent.count()} rows`);
				expect(texts.every((t) => shown.filter((s) => s.includes(t)).length === 1), `each is one bubble: ${shown.join(' | ')}`);
				expect((await notSent.count()) === 0, 'no row beside a bubble');

				await withholdTurnEnd(page, false);
				await reloadThePage(page, mark, 'turn ended');
				for (const text of texts) {
					await notSent.filter({ hasText: text }).getByRole('button', { name: 'Restore to composer' }).waitFor({ timeout: 30_000 });
				}
				expect((await page.locator(STOPPED_BUBBLE).count()) === 0, 'no bubble beside a row');
			}
		},
	],
	allow: [...DEV_INSTANCE_NOISE]
});
