// Journey: the running turn has one pill. It says "Thinking for" while the
// model thinks and "Working for" while it does not, on one clock, and a press
// opens the live thought right above it. A thought that ends open stays where
// the reader has it.
//
// Cases:
//   one-pill    a whole turn: think, command, think again (opened), command, answer
//   short-first a first thought that is over at once moves the pill into the
//               work log and changes no word
//   away        another chat and back, then New chat and back, with the thought
//               open: it is still open, and stays where it is read when it ends
//   post-behind a reload in the middle of a thought says Thinking at once; a long
//               post lands behind it, and the pill still goes to the text and back
//   long-chat   a turn in a chat long enough to drop its oldest rows as new ones
//               arrive: the chat follows its end through every switch
//   ungrouped   tool calls not grouped: the pill still opens the thought
import { runJourney } from './runner.mjs';
import { PROJECT, SEEDED, api, chatIdByToken, expect, gotoApp, openFromSidebar, openNewChat, pickAccess, showSidebar, stopButton, typeAndSend, uniq, waitChatOpen, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { deliverAgentPost, simulateOwnerAgent } from './lib/owner-agent.mjs';

const PILL = '[data-testid="turn-activity"]';
const LOG = '[role="log"][aria-label="Conversation messages"]';

/** Every wording the pill shows until the turn ends, with its clock in seconds. Runs in the page. */
const watchPillIn = (selector) => {
	const seen = (window.__pill = []);
	const tick = () => {
		const text = document.querySelector(selector)?.textContent.replace(/\s+/g, ' ').trim();
		if (text) {
			const word = /^(Thinking|Working)/.exec(text)?.[1] ?? text;
			const [, m = 0, s = 0] = /for (?:(\d+)m )?(\d+)s/.exec(text) ?? [];
			const now = { word, seconds: Number(m) * 60 + Number(s), pills: document.querySelectorAll('.live-pill').length };
			if (JSON.stringify(now) !== JSON.stringify(seen.at(-1))) seen.push(now);
		}
		requestAnimationFrame(tick);
	};
	requestAnimationFrame(tick);
};
const watchPill = (page) => page.evaluate(watchPillIn, PILL);

/** How far the open thought's text strays from where it was when the thought ended. */
const watchPlace = (page) => page.evaluate(() => {
	const place = (window.__place = { live: null, ended: false, strayed: 0 });
	const tick = () => {
		const text = document.querySelector('.thinking-content.boxed');
		const top = text?.getBoundingClientRect().top;
		// An ended thought has its row's header back.
		if (text?.parentElement.querySelector('.thinking-header')) {
			place.ended = true;
			place.strayed = Math.max(place.strayed, Math.abs(top - place.live));
		} else if (text) place.live = top;
		requestAnimationFrame(tick);
	};
	requestAnimationFrame(tick);
});

const openThought = (page) => page.getByRole('group', { name: 'Thinking', exact: true });
const says = (page, word) => page.locator(PILL).filter({ hasText: word }).waitFor({ timeout: 60_000 });

await runJourney({
	name: 'thinking-pill',
	cases: [{
		name: 'one-pill',
		throttles: ['fast'],
		async setup(ctx) {
			await openNewChat(ctx, { project: PROJECT });
			await pickAccess(ctx.page, 'Bypass');
			await watchPill(ctx.page);
			await typeAndSend(ctx.page, `Look at the setup ${uniq()} [script:thinking-turn]`);
			await says(ctx.page, 'Thinking');
			await says(ctx.page, 'Working');
			expect(await ctx.page.locator(`${PILL} button`).count() === 0, 'with no thought to read the pill is no button');
			await says(ctx.page, 'Thinking');
		},
		async act({ page, mark }) {
			const button = page.locator(PILL).getByRole('button', { name: /^Thinking/ });
			const box = openThought(page);
			await mark('open the thought');
			await button.click();
			await box.waitFor();
			expect(await button.getAttribute('aria-expanded') === 'true', 'the open pill says so');
			await mark('close it');
			await button.click();
			await box.waitFor({ state: 'detached' });
			await mark('open it again');
			await button.click();
			await box.waitFor();
			await watchPlace(page);
			await mark('the thought ends');
			await says(page, 'Working');
			expect(await box.isVisible(), 'the thought being read stays open when it ends');
			await waitTurnSettled(page, { messagesAtLeast: 2, text: 'open the source folder' });
			expect(await box.isVisible(), 'and when the turn ends');
			const place = await page.evaluate(() => window.__place);
			// The first turn of a chat cannot scroll above its top, so there it may give a little.
			expect(place.ended && place.strayed <= 16,`its text stays where it was read (${JSON.stringify(place)})`);

			const seen = await page.evaluate(() => window.__pill);
			const words = seen.map((s) => s.word).filter((w, i, all) => w !== all[i - 1]);
			// "That settles it." is over at once, so it changes no word.
			expect(words.join(' ') === 'Working Thinking Working Thinking Working', `the pill's words: ${words.join(' ')}`);
			expect(seen.every((s) => s.pills === 1), 'there is never a second pill');
			expect(seen.every((s, i) => !i || s.seconds >= seen[i - 1].seconds), 'its clock never goes back');
		}
	}, {
		name: 'short-first',
		throttles: ['fast'],
		async setup(ctx) {
			await openNewChat(ctx, { project: PROJECT });
			await pickAccess(ctx.page, 'Bypass');
			await watchPill(ctx.page);
		},
		async act({ page, mark }) {
			await mark('send');
			await typeAndSend(page, `Look here ${uniq()} [script:short-thought]`);
			await waitTurnSettled(page, { messagesAtLeast: 2, text: 'nothing to change here' });
			await page.getByRole('button', { name: /thought 1 time/ }).waitFor();
			const words = new Set(await page.evaluate(() => window.__pill.map((s) => s.word)));
			expect([...words].join(' ') === 'Working', `the pill's words: ${[...words].join(' ')}`);
		}
	}, {
		name: 'away',
		throttles: ['fast'],
		async setup(ctx) {
			const { page } = ctx;
			const token = uniq();
			await openNewChat(ctx, { project: PROJECT });
			await pickAccess(page, 'Bypass');
			await typeAndSend(page, `Look at the setup ${token} [script:thinking-turn]`);
			const id = await chatIdByToken(page, token);
			ctx.title = (await api(page, 'GET', '/sessions?limit=50')).find((row) => row.id === id).title;
			await says(page, 'Working');
			await page.getByText('ls -la').first().waitFor();
			await says(page, 'Thinking');
			await page.locator(PILL).getByRole('button', { name: /^Thinking/ }).click();
			await openThought(page).waitFor();
		},
		async act({ page, mark, title }) {
			await mark('another chat');
			await openFromSidebar(page, SEEDED.no_project);
			await openThought(page).waitFor({ state: 'detached' });
			await waitChatOpen(page, { messagesAtLeast: 2, hold: 500 });
			await mark('and back');
			await openFromSidebar(page, title);
			await openThought(page).waitFor();
			await says(page, 'Thinking');
			// The new-chat page has no transcript at all.
			await mark('new chat');
			await (await showSidebar(page)).getByRole('button', { name: 'New chat', exact: true }).click();
			await page.getByRole('region', { name: 'New chat' }).waitFor();
			await openThought(page).waitFor({ state: 'detached' });
			await mark('and back again');
			await openFromSidebar(page, title);
			await openThought(page).waitFor();
			await says(page, 'Thinking');
			await watchPlace(page);
			await mark('the thought ends');
			await waitTurnSettled(page, { messagesAtLeast: 2, text: 'open the source folder' });
			expect(await openThought(page).isVisible(), 'the thought being read is still open');
			const place = await page.evaluate(() => window.__place);
			expect(place.ended && place.strayed <= 16, `its text stays where it was read (${JSON.stringify(place)})`);
		}
	}, {
		name: 'post-behind',
		throttles: ['fast'],
		async setup(ctx) {
			const { page, status } = ctx;
			const token = uniq();
			await openNewChat(ctx, { project: PROJECT });
			await pickAccess(page, 'Bypass');
			await typeAndSend(page, `Look at the setup ${token} [script:thinking-turn]`);
			ctx.id = await chatIdByToken(page, token);
			await says(page, 'Working');
			await page.getByText('ls -la').first().waitFor();
			// The button, not the word: that lingers for a moment after the first thought.
			await page.locator(`${PILL} button`).waitFor({ timeout: 60_000 });
			await simulateOwnerAgent(page, status, { conversationId: ctx.id });
			await page.addInitScript(watchPillIn, PILL);
			await page.reload();
			await page.locator(PILL).waitFor({ timeout: 60_000 });
			await page.waitForTimeout(300);
			const [first] = await page.evaluate(() => window.__pill);
			expect(first.word === 'Thinking', `the pill's first word after a reload: ${first.word}`);
		},
		async act({ page, mark, id }) {
			await mark('a long post lands');
			const text = Array.from({ length: 40 }, (_, i) => `Line ${i + 1} of a report that is longer than the screen.`).join('\n\n');
			expect(await deliverAgentPost(page, id, { post_id: `journey-${uniq()}`, text }) > 0, 'the chat had an open feed');
			await page.locator('[data-agent-post]').waitFor();
			await page.waitForTimeout(600);
			/** How much of an element is in the transcript's view. */
			const inView = (selector) => page.evaluate(([log, selector]) => {
				const view = document.querySelector(log).getBoundingClientRect(), box = document.querySelector(selector)?.getBoundingClientRect();
				return box ? Math.round(Math.min(view.bottom, box.bottom) - Math.max(view.top, box.top)) : null;
			}, [LOG, selector]);
			await mark('open the thought');
			await page.locator(`${PILL} button`).click();
			await openThought(page).waitFor();
			await page.waitForTimeout(300);
			const shownText = await inView('.thinking-content.boxed');
			expect(shownText >= 20, `opening it shows its text (${shownText}px in view)`);
			await mark('close it');
			await page.locator(`${PILL} button`).press('Enter');
			await openThought(page).waitFor({ state: 'detached' });
			await page.waitForTimeout(600);
			const pill = await inView(PILL);
			expect(pill >= 28, `closing it comes back to the pill (${pill}px in view)`);
			const follows = await page.locator(LOG).evaluate((el) => el.style.getPropertyValue('overflow-anchor') === 'none');
			expect(follows, 'the chat follows its end again');
			await stopButton(page).first().click();
		}
	}, {
		name: 'long-chat',
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openFromSidebar(page, SEEDED.long);
			await waitChatOpen(page, { messagesAtLeast: 50 });
			await pickAccess(page, 'Bypass');
		},
		async act({ page, mark }) {
			await mark('send');
			await typeAndSend(page, `Look at the setup ${uniq()} [script:thinking-turn]`);
			const follows = async (when) => {
				await page.waitForTimeout(500);
				const short = await page.locator(LOG).evaluate((el) => Math.round(el.scrollHeight - el.clientHeight - el.scrollTop));
				expect(short <= 2, `the chat follows its end ${when} (${short}px short)`);
			};
			await says(page, 'Thinking');
			await follows('as the first thought starts');
			await says(page, 'Working');
			await follows('as a tool runs');
			await says(page, 'Thinking');
			await follows('as the second thought starts');
			await page.locator(`${PILL} button`).click();
			await follows('with the thought open');
			await stopButton(page).first().click();
			await waitTurnSettled(page, { messagesAtLeast: 50 });
		}
	}, {
		// With tool calls not grouped the pill stands in the room under the
		// transcript, which takes no input of its own.
		name: 'ungrouped',
		viewports: ['phone'],
		throttles: ['fast'],
		async setup(ctx) {
			await ctx.page.addInitScript(() => localStorage.setItem('ai-shuffle-chat-preferences', '{"groupToolCalls":false}'));
			await openNewChat(ctx, { project: PROJECT });
			await typeAndSend(ctx.page, `Look at the setup ${uniq()} [script:thinking-turn]`);
			await says(ctx.page, 'Thinking');
		},
		async act({ page, mark }) {
			await mark('open the thought');
			await page.locator(PILL).getByRole('button', { name: /^Thinking/ }).tap({ timeout: 4000 });
			await openThought(page).waitFor();
		}
	}],
	allow: [...DEV_INSTANCE_NOISE]
});
