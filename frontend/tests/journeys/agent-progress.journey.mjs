// Journey: a long task's progress line in the agent's conversation is one card
// updated in place (#2261 T3), and files the run made show on it as download
// chips (T4).
//
// The poster delivers each update as a new `system.note` (subtype
// `agent_post`) with the same `post_id` and a higher `revision`; the reducer
// draws it in the first card's place. Guards: a second card per update, the
// card jumping to the bottom when an update lands after another post, a late
// (older) revision putting old text back, the status line or a chip running
// outside the card at phone widths, a chip rendering the file inline.
//
// The agent is simulated in the page (lib/owner-agent.mjs), as in
// agent-post.journey.mjs: posts are appended to the seeded chat's open feed as
// the server sends them, so a reload cannot replay them here. Replay order is
// covered by reducer.agent-post.test.ts (live, projection and reducer.cjs);
// the real producer (agent_poster.upsert_progress, attach_files and the poster
// pass) by tests/core/test_agent_progress.py and by hand on a dev pair.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, showSidebar, waitChat, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { agentRow, deliverAgentPost, simulateOwnerAgent } from './lib/owner-agent.mjs';
import { frames, markTime } from './lib/timeline.mjs';

const FIRST = 'first update';
const DONE = 'checked';
const LONG_FILE = 'quarterly-vendor-comparison-with-every-quote-and-the-shipping-terms-spelled-out.xlsx';

await runJourney({
	name: 'agent-progress',
	recorder: { selectors: ['posts=[data-agent-post]', 'progress=[data-agent-progress]'] },
	cases: [
		{
			name: 'updates-in-place-with-files',
			async setup(ctx) {
				const { page, status } = ctx;
				ctx.conversation = await simulateOwnerAgent(page, status, { conversation: 'other_project' });
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				const sessions = await showSidebar(page);
				await agentRow(sessions).click();
				await waitChatOpen(page);
			},
			async act({ page, variant, mark, conversation }) {
				const stamp = Date.now().toString(36);
				const postId = `task-progress:journey-${stamp}`;
				const at = (minute) => new Date(Date.UTC(2026, 11, 9, 19, minute)).toISOString();
				const progress = (revision, text, extra = {}) => ({
					post_id: postId, kind: 'progress', task_id: `journey-${stamp}`, revision, done: false,
					updated_at: at(10 + revision), text, duty_name: 'Compare the vendor quotes', ...extra
				});
				const deliver = async (data, seq, revision) => {
					const reached = await page.evaluate(
						(event) => window.__deliverAgentPost(event),
						{
							type: 'system.note', subtype: 'agent_post', seq, session_id: conversation,
							id: revision ? `agent-post:${data.post_id}:${revision}` : `agent-post:${data.post_id}`,
							created_at: new Date().toISOString(), data
						}
					);
					expect(reached > 0, 'the conversation had an open feed to deliver into');
				};
				const cards = page.locator('[data-agent-post]');

				await mark(FIRST);
				await deliver(progress(1, 'Step 1 of 3: reading the three quotes'), 1_000_000, 1);
				await cards.first().waitFor({ timeout: 15_000 });
				// Another post lands after it: later updates must not move below it.
				await deliverAgentPost(page, conversation, { post_id: `other-${stamp}`, text: 'CI on main is green.' }, { seq: 1_000_001 });
				await cards.nth(1).waitFor({ timeout: 15_000 });
				await deliver(progress(2, 'Step 2 of 3: comparing the three quotes'), 1_000_002, 2);
				await page.getByText('Step 2 of 3: comparing the three quotes').waitFor({ timeout: 15_000 });
				const hash = (c) => c.repeat(64);
				const files = [
					{ hash: hash('a'), name: 'quotes.csv', size: 1536, mime: 'text/csv' },
					{ hash: hash('b'), name: LONG_FILE, size: 48_211, mime: 'application/octet-stream' }
				];
				await deliver(progress(3, 'Done: quote B is cheapest once shipping is counted.', { done: true, files, session_id: conversation }), 1_000_003, 3);
				const card = cards.first();
				await card.locator('[data-agent-progress="done"]').waitFor({ timeout: 15_000 });
				// A late frame of an older revision changes nothing.
				await deliver(progress(2, 'Step 2 of 3: comparing the three quotes'), 1_000_004, 2);
				await page.waitForTimeout(1500);
				await mark(DONE);

				expect((await cards.count()) === 2, `one progress card and the other post, got ${await cards.count()}`);
				const bodies = (await cards.locator('.post-body').allTextContents()).map((t) => t.trim());
				expect(bodies[0].startsWith('Done: quote B') && bodies[1] === 'CI on main is green.',
					`the progress card stays first with its newest text, got ${JSON.stringify(bodies)}`);
				const line = ((await card.locator('[data-agent-progress]').textContent()) || '').replace(/\s+/g, ' ').trim();
				expect(/^Done · /.test(line), `the status line says Done with its time, got ${JSON.stringify(line)}`);
				const chips = card.locator('.post-files a');
				expect((await chips.count()) === 2, 'one chip per file');
				const hrefs = await chips.evaluateAll((links) => links.map((a) => a.getAttribute('href')));
				expect(hrefs[0] === `/api/v1/artifacts/${hash('a')}?session_id=${encodeURIComponent(conversation)}`,
					`a chip downloads through the artifact route for this conversation, got ${hrefs[0]}`);
				expect((await card.locator('.post-files img, .post-files iframe, .post-files object').count()) === 0, 'no file is rendered inline');

				const fits = () => card.evaluate((el) => {
					const box = el.getBoundingClientRect();
					const parts = [...el.querySelectorAll('[data-agent-progress], .post-files a, .post-files .name')];
					const out = parts.map((p) => p.getBoundingClientRect())
						.filter((r) => r.left < box.left - 0.5 || r.right > box.right + 0.5)
						.map((r) => [Math.round(r.left), Math.round(r.right)]);
					const [a, b] = [...el.querySelectorAll('.post-files a')].map((p) => p.getBoundingClientRect());
					const overlap = a && b && a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
					return { out, overlap: !!overlap, box: [Math.round(box.left), Math.round(box.right)] };
				});
				const check = (fit, where) => {
					expect(fit.out.length === 0, `${where}: the status line and chips stay inside the card, got ${JSON.stringify(fit)}`);
					expect(!fit.overlap, `${where}: the chips do not overlap, got ${JSON.stringify(fit)}`);
				};
				check(await fits(), variant.viewport);
				if (variant.viewport === 'phone') {
					const size = page.viewportSize();
					for (const width of [360, 412]) {
						await page.setViewportSize({ width, height: size.height });
						await page.waitForTimeout(300);
						check(await fits(), `${width}px`);
					}
					await page.setViewportSize(size);
				}
			},
			verify({ recording }) {
				// From the first update on: one progress card, never removed or doubled.
				const from = markTime(recording, FIRST);
				const to = markTime(recording, DONE);
				const shown = frames(recording).filter(({ t }) => t >= from && t <= to);
				const first = shown.findIndex(({ state }) => Number(state.progress) > 0);
				expect(first >= 0, 'a frame showed the progress card');
				const wrong = shown.slice(first).find(({ state }) => Number(state.progress) !== 1);
				if (wrong) throw new Error(`the progress card count went to ${wrong.state.progress} at ${wrong.t}ms`);
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
