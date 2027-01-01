// Journey: the transcript goes where the reader puts it, and a chat opens on
// its messages, never on blank space.
//
// Cases:
//   over-page  scrolling up with the pointer or finger over an inline HTML page
//              while the reply below it streams: the frame's document gets the
//              input, so the chat used to keep following and pull the reader back
//   reopen     a chat left mid-reply and opened again once it has finished: a
//              work log took the opening scroll for a fold and slid its rows down,
//              and the chat opened thousands of pixels below its last message
//   home-bar   a reply streaming on a phone with a home bar, then a message queued
//              under it: every update used to scroll the chat 34px further into
//              blank space, until the reply was under the header
//   return     back and forth between a short chat and the long one: each return
//              lands on the bottom at once, not short of the room its last prompt
//              needs to sit at the top
//   long-turn  one long turn of commands and prose that nobody scrolls: a run that
//              folded moved the view up, the next words brought the height back, and
//              the chat took that for the reader and stopped following for good

import { runJourney } from './runner.mjs';
import { PROJECT, SEEDED, expect, gotoApp, homeBar, openFromSidebar, openNewChat, pickAccess, showSidebar, typeAndSend, uniq, waitChat, waitChatOpen, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const LOG = '[role="log"][aria-label="Conversation messages"]';
const PAGE = '<!doctype html><body style="margin:0"><div style="height:420px;padding:20px">Status page</div></body>';

/** Record, per frame, how far the rows moved (+ is the reader going up) and what is blank. */
const watch = (page) => page.evaluate((selector) => {
	const frames = (window.__readerFrames = []);
	let previous = null;
	const frame = () => {
		if (window.__readerFrames !== frames) return;
		const log = document.querySelector(selector), tail = log?.querySelector('.transcript-tail-spacer');
		if (tail) {
			const top = log.getBoundingClientRect().top;
			const rows = new Map([...log.querySelectorAll('[data-transcript-key]')].map((row) => [row.dataset.transcriptKey, row.getBoundingClientRect().top - top]));
			const same = previous && [...rows.keys()].find((key) => previous.has(key));
			frames.push({
				moved: same ? Math.round(rows.get(same) - previous.get(same)) : 0,
				view: log.clientHeight,
				blank: Math.round(top + log.clientHeight - tail.getBoundingClientRect().top),
				spill: Math.round(log.scrollHeight - log.scrollTop + top - tail.parentElement.getBoundingClientRect().bottom),
				prompt: Math.round([...log.querySelectorAll('[data-user-turn-id]')].at(-1).getBoundingClientRect().top - top)
			});
			previous = rows;
		}
		requestAnimationFrame(frame);
	};
	requestAnimationFrame(frame);
}, LOG);
const watched = (page) => page.evaluate(() => { const frames = window.__readerFrames; window.__readerFrames = null; return frames; });

/** Scroll up by `distance` px: wheel notches, or a finger where the case has touch. */
async function scrollUp(page, { x, y }, distance, touch) {
	if (!touch) {
		await page.mouse.move(x, y);
		for (let left = distance; left > 0; left -= 40) { await page.mouse.wheel(0, -40); await page.waitForTimeout(60); }
		return;
	}
	const cdp = await page.context().newCDPSession(page);
	const send = (type, at) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints: at === undefined ? [] : [{ x, y: at, id: 1 }] });
	await send('touchStart', y);
	for (let moved = 12; moved <= distance; moved += 12) { await send('touchMove', y + moved); await page.waitForTimeout(16); }
	await send('touchEnd');
}

const overPage = {
	name: 'over-page', throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		await page.route(/by-path\?path=.*status\.html/, (route) => route.fulfill({ contentType: 'text/html', body: PAGE }));
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(page, 'Bypass');
		await typeAndSend(page, `page ${uniq()} [script:html-then-reply]`);
		await page.locator('figure.html-artifact.revealed iframe').waitFor({ timeout: 60_000 });
		await page.getByText('Paragraph 2 of the reply', { exact: false }).last().waitFor({ timeout: 60_000 });
	},
	async act({ page, mark, log }) {
		const frame = await page.locator('figure.html-artifact iframe').boundingBox();
		const view = await page.locator(LOG).boundingBox();
		const top = Math.max(view.y, frame.y), bottom = Math.min(view.y + view.height, frame.y + frame.height);
		expect(bottom - top > 60, `the page is still on screen (${JSON.stringify({ frame, view })})`);
		await mark('scroll up over the page while the reply streams below');
		await watch(page);
		const touch = page.viewportSize().width < 600;
		await scrollUp(page, { x: frame.x + frame.width / 2, y: top + 30 }, 240, touch);
		await page.waitForTimeout(2000);
		const frames = await watched(page);
		await waitChat(page, { streaming: 'true' });
		const up = frames.reduce((sum, f) => sum + Math.max(0, f.moved), 0);
		// The reply may still take a line before the finger has moved far enough to count.
		const back = frames.slice(frames.findIndex((f) => f.moved > 0)).reduce((sum, f) => sum - Math.min(0, f.moved), 0);
		log(`went up ${up}px, pulled back ${back}px over ${frames.length} frames`);
		// A 240px swipe moved the chat 117 to 142px on CI, and the wheel all 240px.
		expect(up >= (touch ? 60 : 120), `the chat scrolls with the reader (${up}px)`);
		expect(back <= 2, `the reply does not pull the reader back down (${back}px)`);
	}
};

const reopen = {
	name: 'reopen', throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		ctx.token = uniq();
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(page, 'Bypass');
		await typeAndSend(page, `earlier ${ctx.token} [script:long tps=2000]`);
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await typeAndSend(page, `leave ${uniq()} [script:tool-tall-reply]`);
		await page.getByText('Paragraph 1 of the reply', { exact: false }).last().waitFor({ timeout: 60_000 });
		await openFromSidebar(page, SEEDED.no_project);
		await waitChatOpen(page, { messagesAtLeast: 2 });
		// Longer than the slow reply takes: the chat finishes while nobody looks.
		await page.waitForTimeout(25_000);
	},
	async act({ page, mark, log, token }) {
		await mark('open the finished chat again');
		await (await showSidebar(page)).getByRole('group', { name: new RegExp(token) }).getByRole('button').first().click();
		await waitChatOpen(page, { messagesAtLeast: 4 });
		await watch(page);
		await page.waitForTimeout(1500);
		const frames = await watched(page), rest = frames.at(-1);
		log(`at rest ${JSON.stringify(rest)}`);
		const lost = frames.filter((f) => f.blank >= f.view);
		expect(lost.length === 0, `no frame is past the last message (${lost.length} of ${frames.length}, first ${JSON.stringify(lost[0])})`);
		expect(rest.blank >= 0 && (rest.blank <= 48 || (rest.prompt >= 0 && rest.prompt <= 34)),
			`the chat rests at the end of the reply, or on a short turn's prompt (${JSON.stringify(rest)})`);
		expect(Math.abs(rest.spill) <= 1, `nothing hangs below the transcript (${rest.spill}px)`);
	}
};

const homeBarReply = {
	name: 'home-bar', viewports: ['phone'], throttles: ['fast'],
	async setup(ctx) {
		await homeBar(ctx.page);
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(ctx.page, 'Bypass');
	},
	async act({ page, mark, log }) {
		const place = () => page.locator(LOG).evaluate((el) => {
			const top = el.getBoundingClientRect().top;
			return {
				prompt: Math.round([...el.querySelectorAll('[data-user-turn-id]')].at(-1).getBoundingClientRect().top - top),
				end: Math.round(el.querySelector('.transcript-tail-spacer').getBoundingClientRect().top - top)
			};
		});
		const atTop = async (what) => {
			const now = await place();
			log(`${what}: ${JSON.stringify(now)}`);
			expect(now.prompt >= 0 && now.prompt <= 34, `${what}: the prompt is at the top of a reply that fits (${JSON.stringify(now)})`);
		};
		const inset = await page.evaluate(() => {
			const probe = document.body.appendChild(document.createElement('div'));
			probe.style.paddingBottom = 'env(safe-area-inset-bottom, 0px)';
			const px = getComputedStyle(probe).paddingBottom;
			probe.remove();
			return px;
		});
		expect(inset === '34px', `the phone has a home bar (${inset})`);
		await mark('send');
		await typeAndSend(page, `home bar ${uniq()} [script:tool-tall-reply]`);
		await page.getByText('Paragraph 1 of the reply', { exact: false }).last().waitFor({ timeout: 60_000 });
		await atTop('replying');
		await mark('queue a message');
		await typeAndSend(page, `queued ${uniq()}`);
		await page.locator('.pending-messages').waitFor({ timeout: 20_000 });
		await page.waitForTimeout(500);
		await atTop('with a message queued');
	}
};

const back = {
	name: 'return', viewports: ['phone'], throttles: ['fast'],
	async setup({ page, status }) {
		await gotoApp(page, status);
		await waitChat(page, { surface: 'new' });
		await openFromSidebar(page, SEEDED.no_project);
		await waitChatOpen(page, { messagesAtLeast: 2 });
		await openFromSidebar(page, SEEDED.long);
		await waitChatOpen(page, { messagesAtLeast: 50 });
	},
	async act({ page, mark, log }) {
		for (let round = 1; round <= 3; round++) {
			await mark(`away ${round}`);
			await openFromSidebar(page, SEEDED.no_project);
			await waitChatOpen(page, { messagesAtLeast: 2, hold: 600 });
			await mark(`return ${round}`);
			await openFromSidebar(page, SEEDED.long);
			await waitChatOpen(page, { messagesAtLeast: 50 });
			const short = await page.locator(LOG).evaluate((el) => Math.round(el.scrollHeight - el.clientHeight - el.scrollTop));
			log(`return ${round}: ${short}px short of the bottom`);
			expect(short <= 2, `return ${round} lands on the bottom (${short}px short)`);
		}
	}
};

const longTurn = {
	name: 'long-turn', throttles: ['fast'],
	allow: [{ kind: 'layout_shift', reason: 'the working pill moves a little with each of seventy rounds, which adds up over a turn this long' }],
	async setup(ctx) {
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(ctx.page, 'Bypass');
	},
	async act({ page, mark, log }) {
		await mark('send, then only watch');
		await typeAndSend(page, `watch ${uniq()} [script:tool-long-work]`);
		await waitChat(page, { streaming: 'true' });
		// The transcript says whether it follows: it turns the browser's own anchoring off.
		await page.evaluate((selector) => {
			const seen = (window.__following = { running: true, frames: 0, released: null });
			const step = () => {
				const pane = document.querySelector(selector);
				if (pane) {
					seen.frames++;
					if (!seen.released && pane.style.overflowAnchor !== 'none') {
						seen.released = { frame: seen.frames, top: Math.round(pane.scrollTop), height: pane.scrollHeight };
					}
				}
				if (seen.running) requestAnimationFrame(step);
			};
			step();
		}, LOG);
		await waitTurnSettled(page, { text: 'Finding 8:', messagesAtLeast: 100, timeout: 180_000 });
		const seen = await page.evaluate((selector) => {
			window.__following.running = false;
			const pane = document.querySelector(selector);
			return { ...window.__following, short: Math.round(pane.scrollHeight - pane.clientHeight - pane.scrollTop) };
		}, LOG);
		log(JSON.stringify(seen));
		expect(seen.released === null, `the chat never stops following on its own (${JSON.stringify(seen.released)})`);
		expect(seen.short <= 48, `it ends at the end of the reply (${seen.short}px short)`);
	}
};

await runJourney({ name: 'reader-scroll', cases: [overPage, reopen, homeBarReply, back, longTurn], allow: [...DEV_INSTANCE_NOISE] });
