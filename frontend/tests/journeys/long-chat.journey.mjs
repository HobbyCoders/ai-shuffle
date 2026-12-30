// Journey: a long chat opens on its newest turns (`/events?tail=1`), and the
// turns before them arrive a page at a time (`/events/earlier`) before the
// reader needs them: scrolling up towards them, or going to one on the rail.
// What is on screen must not move, stop or repeat when they do. A page that
// cannot be read is tried again, then says so and offers a button, and a rewind
// names its message, so a prompt the chat repeats needs no older turns.
//
// `--mobile-shell` opens the phone variants in the separately built production
// /mobile/ shell (npm run build, app.preview stamp, devloop up --no-vite).
import { runJourney } from './runner.mjs';
import { composer, expect, gotoApp, scriptTag, seededChatId, SLOW_REPLY, typeAndSend, uniq, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const LOG = '[role="log"][aria-label="Conversation messages"]';
const PROMPTS = 90;
/** Messages here once the first page of older turns is in: 30 turns, and 30 more. */
const WITH_ONE_PAGE = 120;
const mobileShell = process.argv.includes('--mobile-shell');

async function openLongChat(ctx) {
	const { page, status, variant } = ctx;
	const root = mobileShell && variant.viewport === 'phone' ? '/mobile/' : '/';
	const id = seededChatId(status, 'many_turns');
	const loads = [];
	page.on('request', (request) => {
		const url = new URL(request.url());
		if (url.pathname.includes(`/sessions/${id}/events`)) loads.push(url.search);
	});
	await gotoApp(page, status, `${root}?session=${id}`);
	expect(new URL(page.url()).pathname === root, `the case runs in the shell it names (${page.url()})`);
	await waitChat(page, { loading: 'false' });
	await page.getByText(`Part ${PROMPTS} is done.`).waitFor();
	expect(loads[0].includes('tail=1') && !loads.some((search) => search.includes('from_seq=0') && !search.includes('tail=1')), `it opens on its newest turns (${loads})`);
	const shown = await messages(page);
	expect(shown > 0 && shown < PROMPTS, `only the newest turns are here (${shown} messages)`);
	ctx.state = {};
}

/** Break the first page of older turns after its first bytes, so it has to be
 *  asked for again. */
const cutFirstOlderLoad = (page) => page.evaluate(() => {
	const real = window.fetch;
	window.__olderLoads = [];
	window.fetch = async (input, init) => {
		const url = new URL(String(input?.url ?? input), location.href);
		if (!url.pathname.endsWith('/events/earlier')) return real(input, init);
		window.__olderLoads.push(url.search);
		if (window.__olderLoads.length > 1) return real(input, init);
		const response = await real(input, init);
		const reader = response.body.getReader();
		return new Response(new ReadableStream({
			async start(controller) {
				controller.enqueue((await reader.read()).value.slice(0, 100));
				await new Promise((resolve) => setTimeout(resolve, 600));
				await reader.cancel();
				controller.error(new TypeError('cut by the journey'));
			}
		}), { status: response.status, headers: response.headers });
	};
});
/** Refuse every page of older turns until `__refuseLoads` is cleared. In the page:
 *  the web UI's service worker answers its requests, where `page.route` is blind. */
const refuseOlderLoads = (page) => page.evaluate(() => {
	const real = window.fetch;
	window.__refuseLoads = true;
	window.__refusedLoads = 0;
	window.fetch = (input, init) => {
		const url = new URL(String(input?.url ?? input), location.href);
		if (!url.pathname.endsWith('/events/earlier') || !window.__refuseLoads) return real(input, init);
		window.__refusedLoads++;
		return Promise.reject(new TypeError('refused by the journey'));
	};
});
const olderLoads = (page) => page.evaluate(() => window.__olderLoads.length);

const messages = (page) => page.locator('[data-ui-state="chat"]').getAttribute('data-ui-messages').then(Number);
const pageLoaded = (page, least = WITH_ONE_PAGE) => page.waitForFunction(
	(least) => Number(document.querySelector('[data-ui-state="chat"]').getAttribute('data-ui-messages')) >= least, least);

/** Follow one row through every frame until the older turns are in and settled. */
function followFirstVisibleRow(page) {
	return page.evaluate((selector) => {
		const log = document.querySelector(selector), top = log.getBoundingClientRect().top;
		const row = [...log.querySelectorAll('[data-transcript-key]')].find((el) => el.getBoundingClientRect().bottom > top + 60); // past the title's strip
		const key = row.dataset.transcriptKey, chat = document.querySelector('[data-ui-state="chat"]');
		const seen = (window.__followed = { key, frames: [], running: true });
		const step = () => {
			const now = log.querySelector(`[data-transcript-key="${CSS.escape(key)}"]`);
			seen.frames.push({ top: now?.getBoundingClientRect().top ?? null, messages: Number(chat.getAttribute('data-ui-messages')) });
			if (seen.running) requestAnimationFrame(step);
		};
		step();
	}, LOG);
}

async function expectNoRowTwice(page) {
	const twice = await page.evaluate(() => {
		const ids = [...document.querySelectorAll('[data-transcript-key]')].map((el) => el.dataset.transcriptKey);
		return ids.filter((id, i) => ids.indexOf(id) !== i);
	});
	expect(twice.length === 0, `no row is there twice (${twice})`);
}

const cases = [
	{
		name: 'scroll-up-into-older-turns',
		throttles: ['fast'],
		setup: openLongChat,
		async act({ page, mark, log }) {
			await cutFirstOlderLoad(page);
			await mark('scroll up to the oldest turn that is here');
			await page.locator(LOG).hover();
			for (let i = 0; i < 40 && !(await olderLoads(page)); i++) {
				await page.mouse.wheel(0, -2500);
				await page.waitForTimeout(80);
			}
			await page.getByRole('button', { name: 'Loading earlier messages…' }).waitFor();
			await followFirstVisibleRow(page);
			await pageLoaded(page);
			await page.waitForTimeout(400);
			const followed = await page.evaluate(() => { window.__followed.running = false; return window.__followed; });
			const at = followed.frames.findIndex((frame) => frame.messages >= WITH_ONE_PAGE);
			const [before, after] = [followed.frames[at - 1], followed.frames.at(-1)];
			const loads = await page.evaluate(() => window.__olderLoads);
			log(`${loads.length} older loads (${loads}); ${followed.key}: top ${before?.top} before, ${after.top} after`);
			expect(loads.length >= 2, 'the cut page was asked for again');
			expect(at > 0 && before.top !== null && after.top !== null, 'the row the reader was on is still there');
			for (const frame of followed.frames.slice(at)) {
				expect(frame.top !== null && Math.abs(frame.top - before.top) <= 2, `the row stays where it was (${before.top} → ${frame.top})`);
			}
			await expectNoRowTwice(page);

			await mark('go on up to the start of the chat');
			const first = page.locator(LOG).getByText('Turn 1: carry on with part 1.', { exact: true });
			for (let i = 0; i < 120 && !(await first.count()); i++) {
				await page.mouse.wheel(0, -2500);
				await page.waitForTimeout(80);
			}
			await first.waitFor();
			await expectNoRowTwice(page);
			expect((await messages(page)) === PROMPTS * 2, 'every message is here once');
		}
	},
	{
		// The complaint this feature is judged by: on the way up nothing may stop
		// the reader, show that it loads, or put other rows under their eyes.
		name: 'reading-up-never-stops',
		throttles: ['fast'],
		setup: openLongChat,
		async act({ page, mark, log }) {
			await page.evaluate((selector) => {
				const pane = document.querySelector(selector);
				const seen = (window.__up = { stops: 0, labels: 0, back: 0, frames: 0, running: true });
				let was = new Map();
				const step = () => {
					const box = pane.getBoundingClientRect(), now = new Map();
					for (const row of pane.querySelectorAll('[data-transcript-key]')) {
						const { top, bottom } = row.getBoundingClientRect();
						if (bottom > box.top && top < box.bottom) now.set(row.dataset.transcriptKey, top);
					}
					const control = [...pane.querySelectorAll('.earlier-row:not(.earlier-measure)')].find((row) => /earlier/i.test(row.textContent));
					seen.frames++;
					if (pane.scrollTop <= 1 && control) seen.stops++;
					if (control && control.getBoundingClientRect().bottom > box.top) seen.labels++;
					const shared = [...now].find(([key]) => was.has(key));
					// Rows only ever come down while the reader goes up.
					if (was.size && (!shared || shared[1] < was.get(shared[0]) - 2)) seen.back++;
					was = now;
					if (seen.running) requestAnimationFrame(step);
				};
				step();
			}, LOG);
			await mark('read on up to the first turn');
			await page.locator(LOG).hover();
			const first = page.locator(LOG).getByText('Turn 1: carry on with part 1.', { exact: true });
			for (let i = 0; i < 1200 && !(await first.count()); i++) {
				await page.mouse.wheel(0, -150);
				await page.waitForTimeout(20);
			}
			await first.waitFor();
			const seen = await page.evaluate(() => { window.__up.running = false; return window.__up; });
			log(JSON.stringify(seen));
			expect(seen.stops === 0, `the reader never runs into the edge (${seen.stops} of ${seen.frames} frames)`);
			expect(seen.labels === 0, `nor sees that turns are loading (${seen.labels} frames)`);
			expect(seen.back === 0, `and no row moves the other way (${seen.back} frames)`);
			await expectNoRowTwice(page);
			expect((await messages(page)) === PROMPTS * 2, 'every message is here once');
		}
	},
	{
		name: 'earlier-turn-on-the-rail',
		throttles: ['fast'],
		setup: openLongChat,
		async act({ page, mark }) {
			await mark('ask the rail for the turn before the first one it shows');
			const rail = page.getByRole('navigation', { name: 'Navigate user turns' });
			await rail.getByRole('button', { name: 'Earlier turns' }).click();
			await pageLoaded(page);
			// The first turn shown is 61; 60 repeats the "continue" prompt.
			await page.getByText('Part 60 is done.').waitFor();
			await page.waitForTimeout(900);
			const top = await page.locator(LOG).evaluate((log) => {
				const body = [...log.querySelectorAll('[data-transcript-key]')].find((el) => el.textContent.includes('Part 60 is done.'));
				return body.getBoundingClientRect().top - log.getBoundingClientRect().top;
			});
			expect(top > 0 && top < 300, `turn 60 is at the top of the view (${top})`);

			await mark('go to the first turn of the chat');
			await rail.getByRole('button', { name: /^(Loaded turn|Turn) 1 of/ }).focus();
			await page.keyboard.press('Home');
			await pageLoaded(page, PROMPTS * 2);
			await page.locator(LOG).getByText('Turn 1: carry on with part 1.', { exact: true }).waitFor();
			expect(await rail.getByRole('button', { name: 'Earlier turns' }).count() === 0, 'the rail now has every turn');
			expect(await rail.getByRole('button', { name: /^Turn \d+ of 90/ }).count() === PROMPTS, 'one tick per turn');
		}
	},
	{
		// Start-up opens a linked chat a second time once its own data is in. What
		// the reader asked for before that must still arrive.
		name: 'earlier-turns-asked-for-during-start-up',
		throttles: ['fast'],
		viewports: ['desktop'], // on a phone the jump passes the largest move a case may expect
		expectShift: [{ step: 'start-up goes on', messages: [60, WITH_ONE_PAGE], maxValue: 0.45,
			reason: 'the turn the reader asked for comes to the top, too long after the click to count as its answer' }],
		async setup(ctx) {
			await ctx.page.addInitScript(() => {
				const real = window.fetch;
				let release;
				const held = new Promise((resolve) => (release = resolve));
				window.__releaseStartUp = release;
				window.__heldProjects = window.__pageLoads = 0;
				window.fetch = async (input, init) => {
					const url = new URL(String(input?.url ?? input), location.href);
					if (url.pathname === '/api/v1/projects') { window.__heldProjects++; await held; }
					// The older load is still running when start-up ends.
					if (url.pathname.endsWith('/events/earlier')) {
						window.__pageLoads++;
						await held.then(() => new Promise((resolve) => setTimeout(resolve, 500)));
					}
					return real(input, init);
				};
			});
			await openLongChat(ctx);
		},
		async act({ page, mark }) {
			expect(await page.evaluate(() => window.__heldProjects) > 0, 'start-up still waits for its data');
			const rail = page.getByRole('navigation', { name: 'Navigate user turns' });
			await mark('ask for the earlier turns before start-up is done');
			await rail.getByRole('button', { name: 'Earlier turns' }).click();
			await page.waitForTimeout(500);
			await mark('start-up goes on');
			await page.evaluate(() => window.__releaseStartUp());
			await pageLoaded(page);
			expect(await page.evaluate(() => window.__pageLoads) > 1, 'start-up opened the chat again under the load');
			await page.getByText('Part 60 is done.').waitFor();
			await expectNoRowTwice(page);
		}
	},
	{
		name: 'a-failed-load-can-be-tried-again',
		throttles: ['fast'],
		setup: openLongChat,
		async act({ page, mark }) {
			await refuseOlderLoads(page);
			const refused = () => page.evaluate(() => window.__refusedLoads);
			const shown = await messages(page);
			await mark('scroll up while the older turns cannot be loaded');
			await page.locator(LOG).hover();
			for (let i = 0; i < 40 && !(await refused()); i++) {
				await page.mouse.wheel(0, -2500);
				await page.waitForTimeout(80);
			}
			const retry = page.getByRole('button', { name: 'Could not load earlier messages. Try again' });
			await retry.waitFor({ timeout: 40_000 });
			expect((await messages(page)) === shown, 'the newest turns stay as they were');
			const asked = await refused();
			await page.mouse.wheel(0, -200);
			await page.waitForTimeout(1500);
			expect((await refused()) === asked, 'scrolling does not ask again at once');

			await mark('try again');
			await page.evaluate(() => { window.__refuseLoads = false; });
			await retry.click();
			await pageLoaded(page);
			await expectNoRowTwice(page);
		}
	},
	{
		name: 'rewind-a-repeated-prompt',
		throttles: ['fast'],
		async setup(ctx) {
			await openLongChat(ctx);
			// The seeded chat has no checkpoint to cut: judge what is asked for.
			await ctx.page.route('**/rewind/execute/**', (route) => {
				ctx.state.asked = route.request().postDataJSON();
				return route.fulfill({ json: { success: false, message: '', error: 'Refused by the journey.' } });
			});
		},
		async act({ page, mark, state }) {
			const prompts = page.locator('[data-user-turn-id]');
			await prompts.filter({ hasText: /^\s*continue/ }).last().waitFor();
			const at = (await prompts.allInnerTexts()).findLastIndex((text) => /^\s*continue/.test(text));
			const shown = await messages(page);
			await mark('rewind to the last "continue"');
			const trigger = page.getByTitle('Rewind to before this message', { exact: true }).nth(at);
			await trigger.focus();
			await trigger.press('Enter');
			await page.locator('[data-rewind-confirm]').click();
			await page.getByText('Refused by the journey.').waitFor();
			const { target_event_id: id, target_uuid: uuid, target_content: text } = state.asked;
			expect((id || uuid) && !('target_occurrence' in state.asked), `the message is named, not counted (${JSON.stringify(state.asked)})`);
			expect(uuid || text.trim() === 'continue', 'with its text as the second check');
			expect((await messages(page)) === shown, 'no older turns were needed for it');
			await page.getByRole('dialog').getByText('Cancel', { exact: true }).click();
		}
	},
	{
		// The chat opened with fewer rows mounted than would fit. The next words
		// of the reply must not mount the new older ones above the prompt.
		name: 'older-turns-during-a-short-reply',
		throttles: ['fast'],
		async setup(ctx) {
			await openLongChat(ctx);
			const word = `short-${uniq()}`;
			await typeAndSend(ctx.page, `${word} ${scriptTag(ctx.variant, 'slow')}`);
			await ctx.page.getByText(SLOW_REPLY.start).last().waitFor();
			ctx.state.word = word;
		},
		async act({ page, mark, state }) {
			await followFirstVisibleRow(page);
			const followed = await page.locator(`${LOG} [data-transcript-key="${await page.evaluate(() => CSS.escape(window.__followed.key))}"]`).innerText();
			expect(followed.includes(state.word), `the new prompt is at the top (${followed.slice(0, 60)})`);
			const room = () => page.evaluate((selector) => {
				const log = document.querySelector(selector);
				return { height: log.clientHeight, below: log.scrollHeight - log.scrollTop - log.clientHeight };
			}, LOG);
			const before = await room();
			await mark('recall an earlier prompt, which brings the older turns');
			await composer(page).press('ArrowUp');
			await pageLoaded(page);
			await page.getByText(SLOW_REPLY.end).last().waitFor();
			await waitChat(page, { streaming: 'false' });
			await page.waitForTimeout(500);
			const { frames } = await page.evaluate(() => { window.__followed.running = false; return window.__followed; });
			const tops = frames.map((frame) => frame.top);
			expect(tops.every((top) => top !== null && Math.abs(top - tops[0]) <= 2), `the prompt stays where it was (${[...new Set(tops)].slice(0, 8)})`);
			// A recalled prompt of two lines makes the composer that much taller.
			const after = await room(), taller = before.height - after.height;
			expect(after.below - taller <= 2, `the view ends at the bottom (${after.below}px below, composer ${taller}px taller)`);
			await expectNoRowTwice(page);
		},
		/** Take the turn out again: the other cases count the seeded messages. */
		async verify({ page }) {
			const held = await messages(page);
			const trigger = page.getByTitle('Rewind to before this message', { exact: true }).last();
			await trigger.focus();
			await trigger.press('Enter');
			await page.locator('[data-rewind-confirm]').click();
			await waitChat(page, { messages: String(held - 2), loading: 'false' });
		}
	}
];

await runJourney({ name: 'long-chat', cases, allow: [...DEV_INSTANCE_NOISE] });
