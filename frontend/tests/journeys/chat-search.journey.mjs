// Journey: find a chat with the search in the side panel ("Search everything"). Typing on ends
// the search for the shorter text, or replaces its answer; "More chat results"
// adds the rest without repeating a chat; an emptied box is back at its start; and
// a chat found by what was said in it opens.
import { fakeAiTag, runJourney } from './runner.mjs';
import {
	api, expect, gotoApp, isPhone, openNewChat, settleServiceWorker, showSidebar, startNewChat, typeAndSend, uniq, waitChat, waitChatOpen, waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const CHATS = 23; // more than the 20 of a page
/** Search takes the side panel over from the chats. */
const box = (page) => page.getByRole('complementary', { name: 'Chats' }).getByRole('search', { name: 'Search everything' });
const input = (page) => box(page).getByRole('textbox', { name: 'Search everything' });
const found = (page) => box(page).getByRole('region', { name: 'Chats', exact: true });
const queryOf = (request) => {
	const url = new URL(request.url());
	return url.pathname.endsWith('/sessions/search/paginated') ? url.searchParams.get('q') : null;
};

/** The titles of this run's chats in the results, from top to bottom. */
const titles = (page, token) => found(page).getByRole('button', { name: token }).evaluateAll((rows) => rows.map((row) => row.innerText.split('\n')[0]));

await runJourney({
	name: 'chat-search',
	allow: [...DEV_INSTANCE_NOISE],
	cases: [{
		name: 'type-more-clear-open',
		viewports: ['desktop', 'phone'],
		throttles: ['fast'],
		async setup(ctx) {
			const { page, variant } = ctx;
			if (!isPhone(variant)) await page.setViewportSize({ width: 1280, height: 800 });
			// A chat to find by a word that its title does not have.
			ctx.word = `lantern${uniq()}`;
			// With the service worker in control, as in a browser on https or
			// localhost: a search that it fetched itself would not end when dropped,
			// and the route below would not see it.
			await gotoApp(page, ctx.status);
			await settleServiceWorker(page, ctx.status);
			await openNewChat(ctx);
			// Settling gives up quietly; only a plain-HTTP instance has no worker.
			expect(await page.evaluate(() => !window.isSecureContext || !!navigator.serviceWorker.controller), 'the service worker controls the page');
			await typeAndSend(page, `${fakeAiTag(variant)} ${'Please keep this in mind for the walk home tonight. '.repeat(4)}Bring the ${ctx.word}.`);
			await waitTurnSettled(page);
			await startNewChat(page);
			await waitChat(page, { surface: 'new' });
			ctx.token = `crosswalk${uniq()}`;
			for (let i = 0; i < CHATS; i++) {
				const { session_id: id } = await api(page, 'POST', '/sessions', {});
				await api(page, 'PATCH', `/sessions/${id}?title=${ctx.token}%20number%20${i}`);
			}
			// The newest chat, so it tops the results for the first letters; the whole text does not find it.
			ctx.shortOnly = `crossbow${uniq()}`;
			const { session_id: id } = await api(page, 'POST', '/sessions', {});
			await api(page, 'PATCH', `/sessions/${id}?title=${ctx.shortOnly}`);
			// The shorter text's first answer is held back until the search for it has been dropped.
			ctx.early = ctx.token.slice(0, 5);
			ctx.asked = [];
			ctx.dropped = new Promise((resolve) => page.on('requestfailed', (request) => {
				if (queryOf(request) === ctx.early) resolve(request.failure()?.errorText);
			}));
			await page.route('**/sessions/search/paginated**', async (route) => {
				const query = queryOf(route.request());
				ctx.asked.push(query);
				if (query === ctx.early) await ctx.dropped;
				await route.continue().catch(() => {}); // the dropped one is gone
			});
			await showSidebar(page);
		},
		async act({ page, mark, token, word, early, shortOnly, asked, dropped }) {
			const old = found(page).getByRole('button', { name: shortOnly });
			await mark('open the search box');
			await (await showSidebar(page)).getByRole('button', { name: /^Search\b/ }).click();
			await input(page).waitFor();

			await mark('type the first letters');
			const first = page.waitForRequest((request) => queryOf(request) === early);
			await input(page).pressSequentially(early, { delay: 30 });
			await first;
			await box(page).getByText('Searching…').waitFor();

			await mark('type on');
			await input(page).pressSequentially(token.slice(early.length), { delay: 30 });
			const ended = await Promise.race([dropped, page.waitForTimeout(5000)]);
			expect(/ABORTED/.test(ended ?? ''), `the search for the first letters was dropped (${ended})`);
			await found(page).getByRole('button', { name: 'More chat results' }).waitFor();
			const page1 = await titles(page, token);
			expect(page1.length === 20, `a full page of chats (${page1.length})`);
			expect(await found(page).getByRole('heading', { name: 'Chats 20+' }).isVisible(), 'the count says that there are more');
			expect(asked.at(-1) === token, `the last search is for the whole text (${asked})`);
			expect(!(await box(page).getByText(/Could not search/).isVisible()), 'a dropped search is no error');
			expect(!(await old.isVisible()), 'no answer of the dropped search');

			await mark('go back to the first letters');
			await input(page).fill(early);
			await old.waitFor();

			await mark('type on with that answer on screen');
			await input(page).pressSequentially(token.slice(early.length), { delay: 30 });
			await old.waitFor({ state: 'hidden' });
			await found(page).getByRole('button', { name: 'More chat results' }).waitFor();
			expect((await titles(page, token)).join() === page1.join(), 'the same chats as before');
			await page.waitForTimeout(600);
			expect(!(await old.isVisible()), 'the old answer stays away');

			await mark('load more');
			await found(page).getByRole('button', { name: 'More chat results' }).click();
			await found(page).getByRole('heading', { name: `Chats ${CHATS}`, exact: true }).waitFor();
			const all = await titles(page, token);
			expect(all.length === CHATS && new Set(all).size === CHATS, `every chat once (${all.length})`);
			expect(page1.every((title, i) => all[i] === title), 'the first page stayed where it was');
			expect(!(await found(page).getByRole('button', { name: 'More chat results' }).isVisible()), 'nothing more to load');

			await mark('clear');
			await input(page).fill('');
			await box(page).getByRole('region', { name: 'Quick actions' }).waitFor();
			await page.waitForTimeout(600);
			expect(!(await found(page).isVisible()), 'no chats for an empty box');

			await mark('find a chat by its words and open it');
			await input(page).fill(word);
			const chat = found(page).getByRole('button', { name: word });
			await chat.waitFor();
			expect(!(await chat.innerText()).split('\n')[0].includes(word), 'found by its message, not by its title');
			await chat.click();
			await box(page).waitFor({ state: 'hidden' });
			await waitChatOpen(page, { messagesAtLeast: 2 });
			await page.getByRole('log', { name: 'Conversation messages' }).getByText(word).first().waitFor();
		}
	}]
});
