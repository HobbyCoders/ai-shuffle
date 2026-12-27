// Stats on a phone: every name in "Usage by provider" and "Cost by profile" is
// readable, and no text runs into another text or a bar, down to 320px. The
// profile names used to collapse to nothing with their badge under the bar.
// The tiles' large numbers stay inside their tile at the same widths.
// The analytics answers are made up here (the dev instance has almost no usage),
// so this proves the page's side only. `--mobile-shell` opens the built /mobile/.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, inPhoneApp, openRailPlace, showSidebar } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
const mobileShell = process.argv.includes('--mobile-shell');

const provider = (key, name, billing, cost, turns, tokens, unpriced = 0, estimated = 0) => ({
	key, name, billing, provider_type: 'openai', total_tokens_in: tokens, total_tokens_out: 0, cache_read_tokens: 0, cache_creation_tokens: 0,
	total_cost_usd: cost, cost_status: unpriced === 0 ? 'estimated' : unpriced >= turns ? 'unknown' : 'partial', query_count: turns,
	estimated_query_count: estimated, unpriced_query_count: unpriced, subscription_query_count: 0, api_query_count: turns, inferred_query_count: 0
});
const PROVIDERS = [
	provider('a', 'Subscription provider', 'subscription', 12345.6, 15000, 1.25e9, 1200, 40),
	provider('b', 'API provider', 'api', 2345.6, 4500, 120e6, 1200),
	provider('c', 'Mixed', 'mixed', 1.05, 20, 845_600),
	provider('d', 'No prices', 'unknown', 0, 18, 4.2e6, 18)
];
const profile = (name, cost, turns, unpriced, estimated) => ({
	key: name, name, total_tokens_in: 1000, total_tokens_out: 100, total_cost_usd: cost, query_count: turns, unpriced_query_count: unpriced, estimated_query_count: estimated
});
const PROFILES = [
	profile('Writer', 12345.6, 4500, 1200, 3),
	profile('A reviewer with quite a long descriptive name', 4321.5, 900, 300, 2),
	profile('Free and unknown', 0, 2, 1, 0),
	profile('Unknown', 0, 3, 3, 1)
];

const SUMMARY = { usage_stats: { total_tokens_in: 1.25e9, total_tokens_out: 4.2e6, total_cost_usd: 123456.78, session_count: 321, query_count: 19538, estimated_query_count: 40 }, top_profiles: [] };
async function answerAnalytics(page) {
	const answer = (path, json) => page.route((url) => url.pathname === `/api/v1/analytics/${path}`, (route) => route.fulfill({ json }));
	await answer('summary', SUMMARY);
	await answer('providers', { items: PROVIDERS });
	await answer('costs', { items: PROFILES, total_cost_usd: PROFILES.reduce((sum, p) => sum + p.total_cost_usd, 0) });
}

/** Per row: the drawn width of its name, and every pair of texts or bars that overlap. */
const measure = (page) => page.evaluate(() => {
	const clip = (rect, element, row) => {
		let { left, right, top, bottom } = rect;
		for (let e = element; e && e !== row; e = e.parentElement) {
			if (getComputedStyle(e).overflowX === 'visible') continue;
			const box = e.getBoundingClientRect();
			left = Math.max(left, box.left);
			right = Math.min(right, box.right);
		}
		return { left, right, top, bottom };
	};
	return [...document.querySelectorAll('[data-section="providers"] [data-provider], .brk-row')].map((row) => {
		const pieces = [];
		const texts = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
		while (texts.nextNode()) {
			const node = texts.currentNode;
			if (!node.data.trim() || !node.parentElement.checkVisibility()) continue;
			const range = document.createRange();
			range.selectNodeContents(node);
			for (const rect of range.getClientRects()) pieces.push({ what: node.data.trim(), owner: node, ...clip(rect, node.parentElement, row) });
		}
		for (const bar of row.querySelectorAll('.brk-track, .prov-track')) {
			if (bar.checkVisibility()) pieces.push({ what: 'the bar', owner: bar, ...clip(bar.getBoundingClientRect(), bar, row) });
		}
		const hits = [];
		pieces.forEach((a, i) => pieces.slice(i + 1).forEach((b) => {
			if (a.owner === b.owner) return;
			if (Math.min(a.right, b.right) - Math.max(a.left, b.left) > 0.5 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 2) hits.push(`"${a.what}" over "${b.what}"`);
		}));
		const name = row.querySelector('.prov-label, .brk-label');
		return { name: name.textContent.trim(), nameWidth: Math.round(name.getBoundingClientRect().width), hits };
	});
});

await runJourney({
	name: 'stats-phone-rows',
	allow: DEV_INSTANCE_NOISE,
	cases: [{
		name: 'names-and-notes-stay-clear',
		viewports: ['phone'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await answerAnalytics(page);
			await gotoApp(page, status);
			if (mobileShell) {
				await page.goto(new URL('/mobile/', status.urls.preview_listener).href);
				expect(inPhoneApp(page), 'the phone case runs in the built phone app');
			}
			await showSidebar(page);
		},
		async act({ page, mark }) {
			await mark('open Stats');
			await openRailPlace(page, 'Stats');
			await page.locator('.brk-row').first().waitFor({ timeout: 15_000 });
			for (const width of [390, 384, 360, 320]) {
				await mark(`measure the rows at ${width}px`);
				await page.setViewportSize({ width, height: 844 });
				await page.waitForTimeout(300);
				const tiles = await page.locator('.bignum').evaluateAll((all) => all.map((number) => {
					const range = document.createRange();
					range.selectNodeContents(number);
					return { text: number.textContent.trim(), room: number.parentElement.getBoundingClientRect().right - range.getBoundingClientRect().right };
				}));
				expect(tiles[0]?.text === '$123,456.78', `the first tile shows the known spend (${tiles[0]?.text})`);
				for (const tile of tiles) expect(tile.room >= 8, `"${tile.text}" stays inside its tile at ${width}px (${tile.room.toFixed(1)}px to spare)`);
				const rows = await measure(page);
				expect(rows.length === PROVIDERS.length + PROFILES.length, `every row is drawn at ${width}px (${rows.length})`);
				for (const row of rows) {
					expect(row.nameWidth >= 30, `"${row.name}" is readable at ${width}px (${row.nameWidth}px wide)`);
					expect(row.hits.length === 0, `nothing overlaps in "${row.name}" at ${width}px: ${row.hits.join('; ')}`);
				}
			}
		}
	}]
});
