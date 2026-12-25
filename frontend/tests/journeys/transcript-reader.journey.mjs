// Real browser regression: a live cross-turn selection must survive window
// shifts. The selected span is pinned inside the SAME row/content budget; at
// that boundary browsing pauses until the selection is collapsed/cleared.
import { runJourney, VIEWPORTS } from './runner.mjs';
import { SLOW_REPLY, chatState, composer, expect, openNewChat, scriptTag, stopButton, transcriptScroll, typeAndSend, uniq, waitChat, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

// Hosted journeys build only the shared desktop UI and exercise it at both
// widths. Opt in to the separately built production mobile shell for local QA:
// node frontend/tests/journeys/transcript-reader.journey.mjs --mobile-shell
const mobileShell = process.argv.includes('--mobile-shell');
// Review at the requested desktop size without changing the runner's defaults
// for any other journey (each journey runs in its own process).
if (process.argv.includes('--review-desktop')) VIEWPORTS.desktop = { viewport: { width: 1280, height: 800 } };

const cases = [{
		// #870: each streamed delta replaced the reply's {@html} blocks, which
		// detached the selected text nodes and dropped the reader's selection.
		name: 'selection-survives-streaming',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup(ctx) {
			await openNewChat(ctx);
			await ctx.page.waitForTimeout(800);
		},
		async act({ page, mark, variant, log }) {
			await mark('send a slowly streamed reply');
			await typeAndSend(page, `stream slowly tok-${uniq()} ${scriptTag(variant, 'slow', { tps: 3 })}`);
			await page.getByText(SLOW_REPLY.start, { exact: false }).first().waitFor({ timeout: 60_000 });
			await waitChat(page, { streaming: 'true' });
			await mark('select part of the streaming reply');
			const selected = await page.evaluate(start => {
				const bodies = document.querySelectorAll('[data-transcript-index] .abody');
				const body = bodies[bodies.length - 1];
				const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
				let node; while ((node = walker.nextNode()) && !node.textContent.includes(start));
				if (!node) throw new Error('The streaming reply has no selectable text yet.');
				const range = document.createRange();
				range.setStart(node, 5); range.setEnd(node, 18);
				const selection = window.getSelection();
				selection.removeAllRanges(); selection.addRange(range);
				window.__streamSelectionNode = node;
				return selection.toString();
			}, SLOW_REPLY.start);
			await page.waitForTimeout(2500);
			const state = await page.evaluate(() => ({
				streaming: document.querySelector('[data-ui-state="chat"]').getAttribute('data-ui-streaming'),
				connected: window.__streamSelectionNode.isConnected,
				text: window.getSelection().toString()
			}));
			log(`after 2.5s of deltas: streaming=${state.streaming}, connected=${state.connected}, text=${JSON.stringify(state.text)}`);
			expect(state.streaming === 'true', 'the reply was still streaming while the selection was held');
			expect(state.connected && state.text === selected, 'the selection inside the streaming reply survives appended text');
			await mark('clear the selection; the rest of the reply appears');
			await page.evaluate(() => window.getSelection().removeAllRanges());
			await waitTurnSettled(page, { text: SLOW_REPLY.end, messagesAtLeast: 2 });
		}
}, {
		// Scroll keys (like the scrollbar) send no wheel event. A fast reply kept
		// the scroll handler ignoring them, so every delta took the reader back to
		// the bottom. One try could slip between two deltas, so it takes three.
		name: 'keys-scroll-up-while-streaming',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup(ctx) {
			await openNewChat(ctx);
			await ctx.page.waitForTimeout(800);
		},
		async act({ page, mark, variant, log }) {
			const transcript = page.getByRole('log', { name: 'Conversation messages' });
			await mark('send a long, quickly streamed reply and type the next message');
			await typeAndSend(page, `stream tok-${uniq()} ${scriptTag(variant, 'reader-growth', { tps: 35 })}`);
			await page.getByText('GROWING_READER_START', { exact: false }).first().waitFor({ timeout: 60_000 });
			await composer(page).click();
			await page.keyboard.type('next message');
			await page.waitForFunction(() => {
				const el = document.querySelector('[role="log"][aria-label="Conversation messages"]');
				return el.scrollTop > 600;
			}, null, { timeout: 30_000 });
			for (let attempt = 1; attempt <= 3; attempt++) {
				await mark(`scroll up with the arrow keys (${attempt})`);
				await transcript.click({ position: { x: 20, y: 200 } });
				for (let i = 0; i < 8; i++) {
					await page.keyboard.press('ArrowUp');
					await page.waitForTimeout(120);
				}
				await page.waitForTimeout(300);
				const held = await transcriptScroll(page);
				await page.waitForTimeout(1000);
				const later = await transcriptScroll(page);
				const { streaming } = await chatState(page);
				log(`attempt ${attempt}: streaming=${streaming}, top ${held.top} then ${later.top}, ${later.max - later.top}px above the end`);
				expect(streaming === 'true', 'the reply was still streaming');
				expect(Math.abs(later.top - held.top) <= 8 && later.max - later.top > 200, 'the reader stays where the keys took them');
				if (attempt < 3) {
					await page.getByRole('button', { name: 'Jump to latest message' }).click();
					await page.waitForTimeout(500);
				}
			}
			await stopButton(page).click();
			await waitChat(page, { streaming: 'false' });
		}
}];

await runJourney({ name: 'transcript-reader', cases, allow: [...DEV_INSTANCE_NOISE] });
