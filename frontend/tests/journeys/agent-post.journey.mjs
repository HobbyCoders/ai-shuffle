// Journey: a post from the always-on agent arrives in its open conversation,
// and "Show the work" opens the run (#2261); the morning brief arrives headed by
// its title line with the posts held overnight beneath it.
//
// The poster delivers a post as a `system.note` (subtype `agent_post`) into the
// agent's conversation, with no model turn. It shows as a card: the text
// rendered like an assistant reply but with no raw HTML and no remote image,
// then a quiet source line (duty, trigger, time, cost) and "Show the work",
// which opens the run's own session. Guards: the post shown as a plain system
// line, a field missing from the post shown as "null" or "$0.00", raw HTML or a
// remote image from mail rendered, the card arriving twice or leaving and
// coming back, "Show the work" not opening the run.
//
// The agent is simulated in the page (lib/owner-agent.mjs): its conversation
// is the seeded other-project chat and the post is appended to that chat's open
// feed as the server sends it. The run is the seeded no-project chat. The real
// producer (agent_poster.enqueue_post and the poster pass) is checked by hand
// on a dev instance; tests/core/test_owner_agent.py covers its event.
import { runJourney } from './runner.mjs';
import { SEEDED, expect, gotoApp, seededChatId, showSidebar, waitChat, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { agentRow, deliverAgentPost, simulateOwnerAgent } from './lib/owner-agent.mjs';
import { frames, markTime } from './lib/timeline.mjs';

const DELIVER = 'a post arrives';
const SHOW = 'show the work';
const TEXT = 'Main is red: `test_login` failed twice.\n\n<b onclick="alert(1)">bold</b> ![pixel](https://tracker.example/p.gif)';
// Long enough to wrap inside the source line at any width the journey runs.
const TRIGGER = 'CI failed on main after the nightly dependency refresh merged a lockfile change that pinned an older test runner';
const DUTY = 'Watch CI on main and every release branch, then say which test broke, who touched it last, and whether a rerun already passed before anyone is paged at night';
const BRIEF_TITLE = 'Morning brief, Wed 9 Dec';

await runJourney({
	name: 'agent-post',
	recorder: { selectors: ['posts=[data-agent-post]'] },
	cases: [
		{
			name: 'arrive-and-open-run',
			async setup(ctx) {
				const { page, status } = ctx;
				ctx.conversation = await simulateOwnerAgent(page, status, { conversation: 'other_project' });
				ctx.run = seededChatId(status, 'no_project');
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				const sessions = await showSidebar(page);
				await agentRow(sessions).click();
				await waitChatOpen(page);
			},
			async act({ page, variant, mark, conversation, run }) {
				const before = Number((await page.locator('[data-ui-state="chat"]').getAttribute('data-ui-messages')) || 0);
				await mark(DELIVER);
				const reached = await deliverAgentPost(page, conversation, {
					post_id: `journey-${Date.now().toString(36)}`, text: TEXT, run_session_id: run,
					duty_name: DUTY, trigger: TRIGGER, duration_ms: 134_000, cost_usd: null
				});
				expect(reached > 0, 'the conversation had an open feed to deliver into');
				const card = page.locator('[data-agent-post]').last();
				await card.waitFor({ timeout: 15_000 });
				await waitChat(page, { messagesAtLeast: before + 1, streaming: 'false' });
				await page.waitForTimeout(1500);
				expect((await page.locator('[data-agent-post]').count()) === 1, 'the post shows once');
				const body = card.locator('.post-body');
				expect((await body.locator('img, b, script').count()) === 0, 'no raw HTML element or remote image rendered');
				expect(((await body.textContent()) || '').includes('<b onclick'), 'raw HTML shows as text');
				// The separators are drawn by CSS; read the parts themselves.
				const source = (await card.locator('.post-source .part').allTextContents()).map((p) => p.trim()).join(' · ');
				expect(source === `${DUTY} · ${TRIGGER} · 2m 14s · Show the work`, `the source line names duty, trigger and time, got ${JSON.stringify(source)}`);
				expect(!/null|\$0\.00|undefined/.test(source), `a missing cost is left out, got ${JSON.stringify(source)}`);
				// A part too long for one line wraps inside the row: every line of it
				// starts where its first did, never under the clipped separator.
				const measureWrap = () => card.evaluate((el) => {
					// The text's own line boxes (a Range), not its element's box.
					const lines = (node) => {
						const range = document.createRange();
						range.selectNodeContents(node);
						const rects = [...range.getClientRects()].filter((r) => r.width > 0);
						// One box per line: merge rects that share a line top.
						return [...new Map(rects.map((r) => [Math.round(r.top), r])).values()];
					};
					const row = el.querySelector('.post-source').getBoundingClientRect();
					const duty = lines(el.querySelector('.post-source .part'));
					const outside = [...el.querySelectorAll('.post-source .part')]
						.flatMap((t) => lines(t))
						.filter((r) => r.left < row.left - 0.5 || r.right > row.right + 0.5)
						.map((r) => [Math.round(r.left), Math.round(r.right)]);
					return { lines: duty.length, lefts: [...new Set(duty.map((r) => Math.round(r.left)))], row: [Math.round(row.left), Math.round(row.right)], outside };
				});
				const checkWrap = (wrap, where) => {
					expect(wrap.lines > 1, `${where}: the long duty name wraps, got ${JSON.stringify(wrap)}`);
					expect(wrap.lefts.length === 1, `${where}: every line of the duty name starts at one edge, got ${JSON.stringify(wrap)}`);
					expect(wrap.outside.length === 0, `${where}: no line of the source runs outside its row, got ${JSON.stringify(wrap)}`);
				};
				checkWrap(await measureWrap(), variant.viewport);
				if (variant.viewport === 'phone') {
					// The narrow phones the card must hold at, in both themes.
					const size = page.viewportSize();
					for (const colorScheme of ['light', 'dark']) {
						await page.emulateMedia({ colorScheme });
						for (const width of [360, 412]) {
							await page.setViewportSize({ width, height: size.height });
							await page.waitForTimeout(300);
							const dark = await page.evaluate(() => document.documentElement.classList.contains('dark'));
							expect(dark === (colorScheme === 'dark'), `the ${colorScheme} theme is applied at ${width}px`);
							checkWrap(await measureWrap(), `${width}px ${colorScheme}`);
						}
					}
					await page.emulateMedia({ colorScheme: null });
					await page.setViewportSize(size);
				}

				await mark(SHOW);
				await card.getByRole('link', { name: 'Show the work' }).click();
				await page.locator('.title-trigger:visible').filter({ hasText: SEEDED.no_project }).first().waitFor({ timeout: 30_000 });
				await waitChatOpen(page);
				expect((await page.locator('[data-agent-post]').count()) === 0, 'the run session opened in place of the conversation');
			},
			verify({ recording }) {
				// Once shown, the card never leaves the conversation until the run opens.
				const from = markTime(recording, DELIVER);
				const to = markTime(recording, SHOW);
				const shown = frames(recording).filter(({ t }) => t >= from && t < to);
				const first = shown.findIndex(({ state }) => Number(state.posts) > 0);
				expect(first >= 0, 'a frame showed the card before "Show the work"');
				const gone = shown.slice(first).find(({ state }) => Number(state.posts) !== 1);
				if (gone) throw new Error(`the card count went to ${gone.state.posts} at ${gone.t}ms after it showed`);
			}
		},
		{
			// The morning release (#2261 S9): the brief first, headed by its title
			// line, then the posts held overnight beneath it, each once. Guards: a
			// held post above the brief, a title on an ordinary post, the title
			// running outside the card at phone widths.
			name: 'morning-brief-first',
			async setup(ctx) {
				const { page, status } = ctx;
				ctx.conversation = await simulateOwnerAgent(page, status, { conversation: 'other_project' });
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				const sessions = await showSidebar(page);
				await agentRow(sessions).click();
				await waitChatOpen(page);
			},
			async act({ page, variant, conversation }) {
				const stamp = Date.now().toString(36);
				const posts = [
					{ post_id: `brief-${stamp}`, kind: 'brief', title: BRIEF_TITLE, text: 'Two things came in overnight. CI on main is green again.' },
					{ post_id: `held1-${stamp}`, text: 'Overnight one: the nightly build passed.', duty_name: 'Watch CI on main', trigger: 'CI finished on main' },
					{ post_id: `held2-${stamp}`, text: 'Overnight two: a reply came in on the release thread.', duty_name: 'Watch the release thread', trigger: 'A new reply', title: 'Not a brief' }
				];
				for (const [i, data] of posts.entries()) {
					const reached = await deliverAgentPost(page, conversation, data, { seq: 1_000_000 + i });
					expect(reached > 0, 'the conversation had an open feed to deliver into');
				}
				await page.locator('[data-agent-post]').nth(2).waitFor({ timeout: 15_000 });
				await page.waitForTimeout(1500);
				const cards = page.locator('[data-agent-post]');
				expect((await cards.count()) === 3, 'each post shows once');
				const bodies = (await cards.locator('.post-body').allTextContents()).map((t) => t.trim());
				expect(bodies[0].startsWith('Two things came in') && bodies[1].startsWith('Overnight one') && bodies[2].startsWith('Overnight two'),
					`the brief first, then the held posts in order, got ${JSON.stringify(bodies)}`);
				const titles = await page.locator('[data-agent-post] .post-title').allTextContents();
				expect(JSON.stringify(titles) === JSON.stringify([BRIEF_TITLE]), `only the brief has a title line, got ${JSON.stringify(titles)}`);
				const inside = () => cards.first().evaluate((el) => {
					const card = el.getBoundingClientRect();
					const title = el.querySelector('.post-title').getBoundingClientRect();
					return title.left >= card.left - 0.5 && title.right <= card.right + 0.5;
				});
				expect(await inside(), `${variant.viewport}: the title line stays inside the card`);
				if (variant.viewport === 'phone') {
					const size = page.viewportSize();
					await page.setViewportSize({ width: 360, height: size.height });
					await page.waitForTimeout(300);
					expect(await inside(), '360px: the title line stays inside the card');
					await page.setViewportSize(size);
				}
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
