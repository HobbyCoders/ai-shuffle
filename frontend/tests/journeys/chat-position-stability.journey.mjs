// Regression journeys for the mobile scroll/composer fix chain. Geometry is
// sampled after layout on every painted frame: transforms and a down/up bounce
// do not necessarily create a LayoutShift entry. All replies/queues/errors are
// produced by real UI sends through the devloop's fake providers; the long
// error/Stop case specifically requires the seeded Claude Code CLI project.
import { writeFileSync } from 'node:fs';
import { ERROR_ROW_PROBE, api, composer, errorRow, expect, gotoApp, pick, pickAgent, pickProject, scriptTag, seededChatId, typeAndSend, uniq, waitChat, waitChatOpen, waitSeated, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { runJourney } from './runner.mjs';

const mobile = process.argv.includes('--mobile-shell');
const LOG = '[role="log"][aria-label="Conversation messages"]';
const prefix = (variant) => mobile && variant.viewport === 'phone' ? '/mobile/' : '/';

/** IO entries are the browser's post-layout geometry, not an rAF read before
 * the app's own scroll callback. Keep chronological order at 4x CPU too. */
async function watchFrames(page, { deferAssertions = false } = {}) {
	await page.evaluate(({ deferAssertions, articleDiagnostics, errorRowProbe }) => {
		const viewport = document.querySelector('[role="log"][aria-label="Conversation messages"]');
		const pickAnchor = () => [...document.querySelectorAll('[data-transcript-key]')].find(el => el.getBoundingClientRect().bottom > (viewport?.getBoundingClientRect().top ?? 0) + 1);
		let anchor = pickAnchor();
		const watch = window.__chatFrames = { running: true, next: 0, frames: [], shifts: [], phase: 'before-stop', assertions: !deferAssertions };
		// Early diagnostics must not change which visible row the original
		// post-scroll assertion window protects.
		watch.beginAssertions = () => { anchor = pickAnchor(); watch.assertions = true; };
		const nodes = new WeakMap();
		let nextNode = 0;
		const textProbes = [];
		const nodeId = el => {
			if (!nodes.has(el)) nodes.set(el, nextNode++);
			return nodes.get(el);
		};
		watch.shiftObserver = new PerformanceObserver(list => {
			for (const entry of list.getEntries()) watch.shifts.push({ at: entry.startTime, value: entry.value, hadRecentInput: entry.hadRecentInput, lastInputTime: entry.lastInputTime,
				sources: entry.sources.map(source => ({ node: source.node ? nodeId(source.node) : null, key: (source.node?.nodeType === Node.ELEMENT_NODE ? source.node : source.node?.parentElement)?.closest('[data-transcript-key]')?.dataset.transcriptKey, html: source.node?.outerHTML?.slice(0, 500), previous: source.previousRect, current: source.currentRect })) });
		});
		watch.shiftObserver.observe({ type: 'layout-shift' });
		const sample = () => {
			if (!watch.running) return;
			const order = watch.next++;
			const log = document.querySelector('[role="log"][aria-label="Conversation messages"]');
			const prose = [...document.querySelectorAll('.chat-column .prose')].at(-1);
			const elements = {
				composer: document.querySelector('.input-slot'), rail: document.querySelector('nav.turn-nav'),
				send: document.querySelector('.send-cluster'), prose, anchor,
				banner: document.querySelector('.chat-error-banner'), errorRow: [...document.querySelectorAll(errorRowProbe.rows)].at(-1), pending: document.querySelector('.pending-messages .userrow:last-child'),
				tailControls: document.querySelector('.tail-controls'), pendingList: document.querySelector('.pending-messages'),
				tailError: document.querySelector('.tail-error'), tailSpacer: document.querySelector('.transcript-tail-spacer'),
			};
			// Content identifies a prompt across queue -> transcript delivery; nodeId
			// distinguishes a retained keyed row from a remount with the same text.
			const rows = [...document.querySelectorAll('.pending-messages .userrow, .chat-column > .msg-virtualized')].map(el => ({
				el, node: nodeId(el), key: el.dataset.transcriptKey ?? null,
				pending: el.matches('.pending-messages .userrow'), status: el.dataset.queueStatus ?? null,
				text: (el.querySelector('.bubble-text') ?? el).textContent.slice(0, 160),
				bubble: el.querySelector('.bubble'), actions: el.querySelector('.pending-actions'),
				article: articleDiagnostics ? el.querySelector('.message-container') : null,
				articleNode: articleDiagnostics && el.querySelector('.message-container') ? nodeId(el.querySelector('.message-container')) : null
			})).filter((row, i, all) => row.pending || i >= all.length - 4);
			if (articleDiagnostics && prose && log) {
				const last = textProbes.at(-1);
				const rect = last?.range.getBoundingClientRect();
				const box = log.getBoundingClientRect();
				if (!last?.textNode.isConnected || !rect?.height || rect.top < box.top || rect.bottom > box.bottom) {
					const caret = document.caretRangeFromPoint(prose.getBoundingClientRect().left + 40, box.top + box.height / 2);
					if (caret?.startContainer.nodeType === Node.TEXT_NODE && prose.contains(caret.startContainer)) {
						const textNode = caret.startContainer;
						const range = caret.cloneRange();
						range.setEnd(textNode, Math.min(textNode.length, range.startOffset + 24));
						textProbes.push({ range, textNode, node: nodeId(textNode), text: range.toString() });
						if (textProbes.length > 8) textProbes.shift();
					}
				}
			}
			const frame = { order, at: performance.now(), assertion: watch.assertions, streaming: document.querySelector('[data-ui-state="chat"]')?.dataset.uiStreaming,
				proseKey: prose?.closest('[data-transcript-key]')?.dataset.transcriptKey,
				chars: prose?.textContent.length ?? 0, scroll: log?.scrollTop, height: log?.scrollHeight, viewport: log?.clientHeight,
				tail: document.querySelector('.transcript-tail-spacer')?.getBoundingClientRect().height,
				activity: !!document.querySelector('.turn-activity') };
			const observer = new IntersectionObserver(entries => {
				observer.disconnect();
				const geometry = el => {
					const rect = entries.find(entry => entry.target === el)?.boundingClientRect;
					return rect?.height > 0 ? { top: rect.top, bottom: rect.bottom, height: rect.height, left: rect.left, width: rect.width } : null;
				};
				for (const [key, el] of Object.entries(elements)) frame[key] = geometry(el);
				frame.rows = rows.map(({ el, bubble, actions, article, ...identity }) => ({ ...identity, rect: geometry(el), bubble: geometry(bubble), actions: geometry(actions), article: geometry(article) }));
				if (articleDiagnostics) frame.textRanges = textProbes.map(({ range, textNode, node, text }) => {
					const rect = range.getBoundingClientRect();
					return { node, text, connected: textNode.isConnected, at: performance.now(), rect: { top: rect.top, bottom: rect.bottom, left: rect.left, width: rect.width, height: rect.height } };
				});
				frame.paintedAt = entries[0]?.time;
				frame.deliveredAt = performance.now();
				frame.phase = watch.phase;
				watch.frames.push(frame);
			});
			for (const el of [...Object.values(elements), ...rows.flatMap(row => [row.el, row.bubble, row.actions, row.article])].filter(Boolean)) observer.observe(el);
			requestAnimationFrame(sample);
		};
		requestAnimationFrame(sample);
	}, { deferAssertions, articleDiagnostics: process.env.JOURNEY_TRACE_ARTICLE === '1', errorRowProbe: ERROR_ROW_PROBE });
	// Include the resting frame before the action, not just its aftermath.
	await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
	return async () => {
		const frames = await page.evaluate(() => {
			window.__chatFrames.running = false;
			window.__chatFrames.shiftObserver.disconnect();
			return window.__chatFrames.frames.sort((a, b) => a.order - b.order);
		});
		if (process.env.JOURNEY_OUT) {
			writeFileSync(`${process.env.JOURNEY_OUT}/frames-${Date.now()}.json`, JSON.stringify(frames));
			writeFileSync(`${process.env.JOURNEY_OUT}/shifts-${Date.now()}.json`, JSON.stringify(await page.evaluate(() => window.__chatFrames.shifts)));
		}
		return frames.filter(frame => frame.assertion);
	};
}
const travel = (frames, key, edge = 'top') => {
	const positions = frames.filter(f => f[key]).map(f => f[key][edge]);
	return positions.length ? Math.max(...positions) - Math.min(...positions) : Infinity;
};
const summary = (frames) => ({ frames: frames.length, composer: travel(frames, 'composer'), rail: travel(frames, 'rail'),
	prose: travel(frames, 'prose'), banner: travel(frames, 'banner'), errorRow: travel(frames, 'errorRow'), pending: travel(frames, 'pending'),
	heights: [...new Set(frames.map(f => f.height))], tail: [...new Set(frames.map(f => f.tail))] });

async function openClaude(ctx, { history = false } = {}) {
	const { page, status, variant } = ctx;
	const id = status.seed?.claude_cli?.chat;
	expect(id, 'devloop must seed the fake CLI project chat');
	if (history) {
		await gotoApp(page, status, `${prefix(variant)}?session=${id}`);
		await waitChat(page, { loading: 'false' });
		// Only disposable, journey-produced data in this seeded CLI chat. Keep
		// the reproduction at eight long turns rather than accumulating across runs.
		await api(page, 'POST', `/sessions/${id}/clear`, {});
		await waitChat(page, { surface: 'cleared', messagesAtMost: 0 });
	} else {
		await gotoApp(page, status, prefix(variant));
		await waitChat(page, { surface: 'new', loading: 'false' });
		const hero = page.getByRole('region', { name: 'New chat' });
		const menu = page.getByRole('menu', { name: 'Agent selection' });
		await pick(hero.getByRole('button', { name: /^Agent:/ }), menu,
			menu.getByRole('button', { name: 'Dev (Claude Code)', exact: true }),
			hero.getByRole('button', { name: 'Agent: Dev (Claude Code)' }));
		await pickProject(page, hero);
	}
	await composer(page).waitFor();
	// The baseline seed starts empty. Build long history by actually sending to
	// the fake CLI, not by stuffing the reducer/DB with consumer-side fixtures.
	if (history) {
		for (let turn = 0; turn < 8; turn++) {
			const count = Number(await page.locator('[data-ui-state="chat"]').getAttribute('data-ui-messages'));
			await typeAndSend(page, `history ${uniq()} [script:long tps=2000]`);
			await waitChat(page, { streaming: 'true' });
			await waitTurnSettled(page, { messagesAtLeast: count + 2, hold: 200 });
		}
		await page.waitForTimeout(1600);
		const geometry = await page.locator(LOG).evaluate(el => ({ height: el.scrollHeight, messages: document.querySelector('[data-ui-state="chat"]').dataset.uiMessages, userTurns: document.querySelectorAll('[data-user-turn-id]').length, proseAnswers: document.querySelectorAll('.msg-virtualized .prose').length }));
		ctx.log(`produced fake CLI history: ${JSON.stringify(geometry)}`);
		expect(geometry.userTurns === 8 && geometry.proseAnswers >= 8, 'eight real user/answer turns were produced through the CLI (thinking events are additional rows)');
			expect(geometry.height >= (variant.viewport === 'phone' ? 23000 : 10000), 'the required long CLI history really scrolls, rather than a native fake-AI substitute');
	}
	await page.waitForTimeout(700);
}

async function openHistory(ctx) {
	await gotoApp(ctx.page, ctx.status, `${prefix(ctx.variant)}?session=${seededChatId(ctx.status, 'no_project')}`);
	await waitChatOpen(ctx.page, { messagesAtLeast: 2 });
}

async function pickNativeAgent({ page, variant }) {
	const inMobileShell = mobile && variant.viewport === 'phone';
	const controls = page.getByRole('dialog', { name: 'Chat controls', exact: true });
	if (inMobileShell) await page.getByRole('button', { name: /^All chat controls/ }).click();
	// The context line under the composer names the agent too: pick in the sheet.
	await pickAgent(page, inMobileShell ? controls : page);
	if (inMobileShell) {
		await page.keyboard.press('Escape');
		await page.getByRole('dialog', { name: 'Chat controls', exact: true }).waitFor({ state: 'hidden' });
	}
}

// These cases measure established queue/handoff geometry, not rapid-start
// admission (known product bug https://github.com/HobbyCoders/ai-shuffle/issues/1052).
// Capture the transcript frontier before Send and require this unique prompt in
// NEW reply prose: old history and optimistic streaming=true are not readiness.
async function replyFrontier(page) {
	return page.locator('.chat-column [data-transcript-key]').evaluateAll(rows => rows.map(row => row.dataset.transcriptKey));
}
async function waitForCurrentReplyProse(page, frontier, token) {
	await page.waitForFunction(({ frontier, token }) => [...document.querySelectorAll('.chat-column [data-transcript-key]')]
		.some(row => !frontier.includes(row.dataset.transcriptKey) && row.querySelector('.prose')?.textContent.includes(token)), { frontier, token });
}

const cases = [{
	name: 'queue-handoff-reader', async setup(ctx) {
		await openHistory(ctx);
		await pickNativeAgent(ctx); // Exercise native auto-delivery, not CLI steer.
	},
	async act({ page, mark, variant, log }) {
		const frontier = await replyFrontier(page), token = uniq();
		await typeAndSend(page, `reader handoff ${token} ${scriptTag(variant, 'long', { tps: 120 })}`);
		await waitChat(page, { streaming: 'true' });
		await waitForCurrentReplyProse(page, frontier, token);
		await typeAndSend(page, `queued reader ${uniq()} [script:default tps=300]`);
		await page.locator('.pending-messages [data-queue-confirmed="true"]').waitFor();
		await page.waitForFunction(selector => document.querySelector(selector).scrollTop > 650, LOG);
		await page.locator(LOG).hover();
		await page.mouse.wheel(0, -500);
		await page.waitForTimeout(150);
		await mark('leave an up-scrolled reader alone through auto handoff');
		const stop = await watchFrames(page);
		await page.locator('.pending-messages').waitFor({ state: 'hidden', timeout: 60_000 });
		await waitTurnSettled(page, { hold: 3000 });
		const frames = await stop();
		log(`reader handoff ${JSON.stringify(summary(frames))}`);
		expect(travel(frames, 'anchor') <= 2, `queued delivery leaves the reader's visible row alone (${travel(frames, 'anchor').toFixed(1)}px)`);
	}
}, ...[false].map(scrolledUp => ({
	name: scrolledUp ? 'long-cli-error-stop-reader' : 'long-cli-error-stop',
	async setup(ctx) { await openClaude(ctx, { history: true }); },
	async act({ page, mark, variant, log }) {
		// Retain diagnostic paint history from before input too: CLS can name a
		// wrapper's old rect even when the last pending child stays docked.
		const stop = await watchFrames(page, { deferAssertions: true });
		await mark('send a failing CLI turn');
		await typeAndSend(page, `error ${uniq()} ${scriptTag(variant, 'error-500', { latency_ms: 4500 })}`);
		await waitChat(page, { streaming: 'true' });
		await mark('queue messages during the failing reply');
		for (let i = 0; i < 2; i++) await typeAndSend(page, `waiting-${i} ${uniq()} [script:slow tps=2]`);
		await page.locator('.pending-messages [data-queue-confirmed="true"]').first().waitFor();
		if (scrolledUp) {
			await mark('read older prose before the queued CLI failure');
			await page.locator(LOG).hover();
			await page.mouse.wheel(0, -500);
			await page.waitForTimeout(300);
		}
		// Preserve the original strict assertion window (confirmed queue and,
		// for readers, after their deliberate scroll), plus its resting frame.
		await page.evaluate(() => window.__chatFrames.beginAssertions());
		await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
		// The failed CLI turn's error shows in its transcript Error row; the banner
		// steps aside because the row says the same words (#1341).
		await errorRow(page, 'claude reported success: API Error: 500').first().waitFor({ timeout: 60_000 });
		// The failed turn ends as its Error row shows and the first queued
		// message starts: Stop leaves its seat and comes back. On a slow page the
		// button in between holds the seat long enough for Stop to count as
		// arriving, and a press made at once is ignored (#1632). Press a Stop
		// that has kept its seat, as a person would.
		await waitSeated(page, 'Stop generating');
		await mark('Stop the failed CLI turn with queued messages');
		await page.evaluate(() => { window.__chatFrames.phase = 'stop-requested'; });
		await page.getByRole('button', { name: 'Stop generating', exact: true }).click();
		await waitTurnSettled(page, { hold: 4500 });
		const frames = await stop();
		log(`error/Stop geometry ${JSON.stringify(summary(frames))}`);
		// Anchored on the Error row's arrival (#1341: no banner repeats it).
		const banners = frames.filter(f => f.errorRow);
		expect(banners.length > 4, 'the real CLI error row appeared and was sampled');
		// The banner was chrome, so it stayed put while the queue handed off. The
		// row is transcript: once the first queued message leaves the pending list
		// a follower rightly scrolls to that new turn. The row holds still until
		// then; the held slot checks below still run through the handoff (#1341).
		// Read the painted frame: row membership is sampled in rAF, before the
		// app's own rAF commit in that frame, so a bubble that left in this paint
		// is still listed but has no painted rect.
		const handoff = frames.findIndex(f => f.errorRow && !f.rows.some(row => row.pending && row.rect && row.text.startsWith('waiting-0 ')));
		const resting = (handoff < 0 ? frames : frames.slice(0, handoff)).filter(f => f.errorRow);
		if (scrolledUp) expect(travel(frames, 'anchor') <= 2, 'error and Stop leave the older row being read alone');
		else {
			log(`error row resting frames before handoff: ${resting.length}`);
			expect(!resting.length || travel(resting, 'errorRow') <= 2, `the error row stays still until the queue hands off (${travel(resting, 'errorRow').toFixed(1)}px over ${resting.length} frames)`);
			// Both flex boxes must retain the already-presented queue slot.
			// Shrinking either during follow-scroll was the pre-Stop 0.082
			// CLS; separate paints could hide it below 0.05.
			expect(travel(banners, 'tailControls') <= 2, `the error's queue slot stays still through handoff (${travel(banners, 'tailControls').toFixed(1)}px)`);
			expect(travel(banners, 'pendingList') <= 2, `the pending list shares the held slot (${travel(banners, 'pendingList').toFixed(1)}px)`);
			const retained = banners.map(frame => ({ pending: frame.rows.find(row => row.pending && row.text.startsWith('waiting-1 '))?.bubble })).filter(frame => frame.pending);
			expect(retained.length > 4, 'the retained queued bubble was sampled');
			expect(travel(retained, 'pending') <= 2 && travel(retained, 'pending', 'bottom') <= 2, 'retaining the slot must not move its remaining queued bubble');
		}
	}
}))];

await runJourney({ name: 'chat-position-stability', viewports: ['desktop'], throttles: ['fast'], cases, allow: [...DEV_INSTANCE_NOISE] });
