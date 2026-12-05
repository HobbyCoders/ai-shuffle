// Real browser regression: a live cross-turn selection must survive window
// shifts. The selected span is pinned inside the SAME row/content budget; at
// that boundary browsing pauses until the selection is collapsed/cleared.
import { runJourney, VIEWPORTS } from './runner.mjs';
import { SLOW_REPLY, expect, openNewChat, scriptTag, typeAndSend, uniq, waitChat, waitTurnSettled } from './lib/app.mjs';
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
}];

await runJourney({ name: 'transcript-reader', cases, allow: [...DEV_INSTANCE_NOISE] });
