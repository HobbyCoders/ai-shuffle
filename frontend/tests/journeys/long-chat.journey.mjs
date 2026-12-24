// Journey: a long chat opens on its newest turns (`/events?tail=1`), and the
// turns before them arrive when the reader needs them: scrolling up to them,
// going to one on the rail, or rewinding a prompt that the chat repeats. What
// is on screen must not move, repeat or point at another prompt when they do.
//
// `--mobile-shell` opens the phone variants in the separately built production
// /mobile/ shell (npm run build, app.preview stamp, devloop up --no-vite).
import { runJourney } from './runner.mjs';
import { expect, gotoApp, seededChatId, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const LOG = '[role="log"][aria-label="Conversation messages"]';
const PROMPTS = 90;
const mobileShell = process.argv.includes('--mobile-shell');

/** Send the chat as the server sends one compacted at the turn it opens with:
 *  the same rows, after the marker for a skipped prefix instead of `window_start`. */
const compactTheChat = (page, id) => page.addInitScript((chat) => {
	const real = window.fetch;
	window.fetch = async (input, init) => {
		const url = new URL(String(input?.url ?? input), location.href);
		const response = await real(input, init);
		if (!url.pathname.includes(`/sessions/${chat}/events`) || !url.searchParams.has('tail') || url.searchParams.get('from_seq') !== '0') return response;
		const reader = response.body.getReader(), decoder = new TextDecoder(), encoder = new TextEncoder();
		let head = '', sent = false;
		return new Response(new ReadableStream({
			async pull(controller) {
				for (;;) {
					const { done, value } = await reader.read();
					if (done) return controller.close();
					if (sent) return controller.enqueue(value);
					head += decoder.decode(value, { stream: true });
					const start = /event: window_start\r?\ndata: (.*)\r?\n\r?\n/.exec(head);
					if (!start) continue;
					sent = true;
					const seq = JSON.parse(start[1]).seq;
					const marker = { id: `elided-${chat}-${seq}`, session_id: chat, type: 'system.compaction_boundary', subtype: 'compact_boundary',
						data: { trigger: 'compacted', tier: 2, elidedEvents: seq - 1 }, seq: seq - 1, created_at: null };
					window.__compacted = true;
					return controller.enqueue(encoder.encode(head.replace(start[0], () => `event: ${marker.type}\ndata: ${JSON.stringify(marker)}\n\n`)));
				}
			},
			cancel: () => reader.cancel()
		}), { status: response.status, headers: response.headers });
	};
}, id);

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

/** Break the first whole-history load (the one without `tail=1`) after its first
 *  bytes, and hold its next connection a moment, so the page has to resume it. */
const cutFirstOlderLoad = (page) => page.evaluate(() => {
	const real = window.fetch;
	window.__olderLoads = [];
	window.fetch = async (input, init) => {
		const url = new URL(String(input?.url ?? input), location.href);
		if (!url.pathname.endsWith('/events') || url.searchParams.has('tail') || (window.__olderLoads.length === 0 && url.searchParams.get('from_seq') !== '0')) return real(input, init);
		window.__olderLoads.push(url.search);
		if (window.__olderLoads.length > 1) return real(input, init);
		const response = await real(input, init);
		const reader = response.body.getReader();
		return new Response(new ReadableStream({
			async start(controller) {
				controller.enqueue((await reader.read()).value);
				await new Promise((resolve) => setTimeout(resolve, 600));
				await reader.cancel();
				controller.error(new TypeError('cut by the journey'));
			}
		}), { status: response.status, headers: response.headers });
	};
});
const olderLoads = (page) => page.evaluate(() => window.__olderLoads.length);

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

/** Rewind to the last of the chat's identical prompts and judge what is asked
 *  for; the seeded chat has no checkpoint to cut. */
const rewindLastContinue = {
	throttles: ['fast'],
	async setup(ctx) {
		await openLongChat(ctx);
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
		expect((await messages(page)) >= PROMPTS * 2, 'the whole chat was loaded before it was counted');
		await page.getByRole('dialog').getByText('Cancel', { exact: true }).click();
	}
};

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
			await allLoaded(page);
			await page.waitForTimeout(400);
			const followed = await page.evaluate(() => { window.__followed.running = false; return window.__followed; });
			const at = followed.frames.findIndex((frame) => frame.messages >= PROMPTS * 2);
			const [before, after] = [followed.frames[at - 1], followed.frames.at(-1)];
			const loads = await page.evaluate(() => window.__olderLoads);
			log(`${loads.length} older loads (${loads}); ${followed.key}: top ${before?.top} before, ${after.top} after`);
			expect(loads.length >= 2, 'the cut load connected again');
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
	{ name: 'rewind-a-repeated-prompt', ...rewindLastContinue },
	{
		name: 'rewind-a-repeated-prompt-in-a-compacted-chat',
		...rewindLastContinue,
		async setup(ctx) {
			await compactTheChat(ctx.page, seededChatId(ctx.status, 'many_turns'));
			await rewindLastContinue.setup(ctx);
			expect(await ctx.page.evaluate(() => window.__compacted === true), 'the chat opened without its compacted part');
			expect(await ctx.page.getByRole('button', { name: 'Earlier turns' }).count() === 0, 'and says so with its divider, not as turns to load');
		}
	}
];

await runJourney({ name: 'long-chat', cases, allow: [...DEV_INSTANCE_NOISE] });
