// Journey: a long chat opens on its newest turns (`/events?tail=1`), and the
// turns before them arrive when the reader needs them: scrolling up to them,
// going to one on the rail, or rewinding a prompt that the chat repeats. What
// is on screen must not move, repeat or point at another prompt when they do.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, seededChatId, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const LOG = '[role="log"][aria-label="Conversation messages"]';
const PROMPTS = 90;
/** The whole-history load, not the opening one (which asks for `tail=1`). */
const isFullLoad = (url) => /\/events$/.test(url.pathname) && url.searchParams.get('from_seq') === '0' && !url.searchParams.has('tail');

async function openLongChat({ page, status, state }) {
	const id = seededChatId(status, 'many_turns');
	const loads = [];
	page.on('request', (request) => {
		const url = new URL(request.url());
		if (url.pathname.includes(`/sessions/${id}/events`)) loads.push(url.search);
	});
	await gotoApp(page, status, `/?session=${id}`);
	await waitChat(page, { loading: 'false' });
	await page.getByText(`Part ${PROMPTS} is done.`).waitFor();
	expect(loads.every((search) => search.includes('tail=1')), `it opens on its newest turns (${loads})`);
	Object.assign(state, { id, loads, shown: await messages(page) });
	expect(state.shown > 0 && state.shown < PROMPTS, `only the newest turns are here (${state.shown} messages)`);
}

const messages = (page) => page.locator('[data-ui-state="chat"]').getAttribute('data-ui-messages').then(Number);
const allLoaded = (page) => page.waitForFunction(
	(least) => Number(document.querySelector('[data-ui-state="chat"]').getAttribute('data-ui-messages')) >= least, PROMPTS * 2);

/** Follow one row through every frame until the older turns are in and settled. */
function followFirstVisibleRow(page) {
	return page.evaluate((selector) => {
		const log = document.querySelector(selector), top = log.getBoundingClientRect().top;
		const row = [...log.querySelectorAll('[data-transcript-key]')].find((el) => el.getBoundingClientRect().bottom > top + 40);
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

const scrollTo = (page, top) => page.locator(LOG).evaluate((el, y) => el.scrollTo({ top: y }), top);

const cases = [
	{
		name: 'scroll-up-into-older-turns',
		throttles: ['fast'],
		setup: openLongChat,
		async act({ page, mark, state, log }) {
			// The older load loses its first connection.
			let cut = 0;
			await page.route(isFullLoad, async (route) => {
				if (cut++) await route.fallback();
				else await route.abort('connectionreset');
			});
			await mark('scroll up to the oldest turn that is here');
			for (let i = 0; i < 12; i++) {
				if (await page.getByText('Turn 61: carry on', { exact: false }).count()) break;
				await scrollTo(page, 0);
				await page.waitForTimeout(120);
			}
			await followFirstVisibleRow(page);
			await allLoaded(page);
			await page.waitForTimeout(400);
			const followed = await page.evaluate(() => { window.__followed.running = false; return window.__followed; });
			const at = followed.frames.findIndex((frame) => frame.messages >= PROMPTS * 2);
			const [before, after] = [followed.frames[at - 1], followed.frames.at(-1)];
			log(`${cut} older loads; ${followed.key}: top ${before?.top} before, ${after.top} after`);
			expect(cut >= 2, 'the cut load connected again');
			expect(at > 0 && before.top !== null && after.top !== null, 'the row the reader was on is still there');
			for (const frame of followed.frames.slice(at)) {
				expect(frame.top !== null && Math.abs(frame.top - before.top) <= 2, `the row stays where it was (${before.top} → ${frame.top})`);
			}
			await expectNoRowTwice(page);

			await mark('go on up to the start of the chat');
			const first = page.getByText('Turn 1: carry on with part 1.', { exact: true });
			for (let i = 0; i < 80 && !(await first.count()); i++) {
				await scrollTo(page, 0);
				await page.waitForTimeout(80);
			}
			await first.waitFor();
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
			await allLoaded(page);
			// The first turn shown is 61; 60 repeats the "continue" prompt.
			await page.getByText('Part 60 is done.').waitFor();
			await page.waitForTimeout(900);
			const top = await page.locator(LOG).evaluate((log) => {
				const body = [...log.querySelectorAll('[data-transcript-key]')].find((el) => el.textContent.includes('Part 60 is done.'));
				return body.getBoundingClientRect().top - log.getBoundingClientRect().top;
			});
			expect(top > 0 && top < 300, `turn 60 is at the top of the view (${top})`);
			expect(await rail.getByRole('button', { name: 'Earlier turns' }).count() === 0, 'the rail now has every turn');
			expect(await rail.getByRole('button', { name: /^Turn \d+ of 90/ }).count() === PROMPTS, 'one tick per turn');
		}
	},
	{
		name: 'rewind-a-repeated-prompt',
		throttles: ['fast'],
		async setup(ctx) {
			await openLongChat(ctx);
			// Judge what is asked for; the seeded chat has no checkpoint to cut.
			await ctx.page.route('**/rewind/execute/**', (route) => {
				ctx.state.asked = route.request().postDataJSON();
				return route.fulfill({ json: { success: false, message: '', error: 'Refused by the journey.' } });
			});
		},
		async act({ page, mark, state }) {
			const prompts = page.locator('[data-user-turn-id]').filter({ hasText: /^\s*continue/ });
			await prompts.last().waitFor();
			await mark('rewind to the last "continue"');
			const trigger = page.getByTitle('Rewind to before this message', { exact: true }).last();
			await trigger.focus();
			await trigger.press('Enter');
			await page.locator('[data-rewind-confirm]').click();
			await page.getByText('Refused by the journey.').waitFor();
			// Turns 5, 10 … 90 say "continue": the last is the 18th in the chat,
			// and only the 6th of the turns it opened with.
			expect(state.asked.target_occurrence === 17 && state.asked.target_content.trim() === 'continue', `the last of 18 identical prompts is asked for (${JSON.stringify(state.asked)})`);
			expect((await messages(page)) === PROMPTS * 2, 'the whole chat was loaded before it was counted');
			await page.getByRole('button', { name: 'Cancel', exact: true }).click();
		}
	}
];

await runJourney({ name: 'long-chat', cases, allow: [
	...DEV_INSTANCE_NOISE,
	{ kind: 'failed_requests', url: /\/events\?from_seq=0$/, reason: 'the scroll case cuts the first older load on purpose' }
] });
