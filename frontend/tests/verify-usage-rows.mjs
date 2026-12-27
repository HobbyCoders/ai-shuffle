// Real-browser check of the usage popover rows and Settings > Providers > fal.ai (#1607) at
// desktop and phone widths.
//
// Run from frontend/ while the fixture is serving:
//   npx vite dev --config tests/vite.usage-rows.config.js --host 127.0.0.1 --port 5291 --strictPort
//   node tests/verify-usage-rows.mjs [screenshot-dir]
// Needs browser-mcp's playwright-core (npm ci --prefix ../browser-mcp) and a
// Chrome/Chromium binary (CHROMIUM_PATH). USAGE_ROWS_FIXTURE_URL overrides the URL.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { join } from 'node:path';
const require = createRequire(new URL('../../browser-mcp/package.json', import.meta.url));
const { chromium } = require('playwright-core');
const browser = await chromium.launch({
	executablePath: process.env.CHROMIUM_PATH || {
		win32: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
		darwin: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
	}[process.platform] || '/usr/bin/chromium',
	headless: true,
	args: ['--no-sandbox', '--disable-gpu'],
});
const base = process.env.USAGE_ROWS_FIXTURE_URL || 'http://127.0.0.1:5291/tests/usage-rows.html';
const shots = process.argv[2];
let passed = 0;

async function run(viewport, touch) {
	const name = `${viewport.width}x${viewport.height}`;
	const context = await browser.newContext({ viewport, isMobile: touch, hasTouch: touch, deviceScaleFactor: 1, serviceWorkers: 'block' });
	const page = await context.newPage();
	const errors = [];
	page.on('pageerror', (e) => errors.push(e.message));
	const check = (condition, label, detail) => {
		assert.ok(condition, `[${name}] ${label}${detail === undefined ? '' : `: ${JSON.stringify(detail)}`}`);
		passed++;
	};
	const press = async (locator) => { await (touch ? locator.tap() : locator.click()); await page.waitForTimeout(120); };
	const noHorizontalOverflow = () => page.evaluate(() => {
		const vw = document.documentElement.clientWidth;
		const out = [];
		document.querySelectorAll('.usage-popover *, .guard-panel *').forEach((e) => {
			const b = e.getBoundingClientRect();
			if (b.width && (b.right > vw + 0.5 || b.left < -0.5)) out.push(`${e.tagName}.${e.className}`.slice(0, 60));
		});
		return out;
	});

	// ── Usage popover ──
	await page.goto(`${base}?view=usage`);
	await press(page.locator('.usage-indicator'));
	const popover = page.locator('.usage-popover');
	check(await popover.isVisible(), 'popover opens');
	const text = async (locator) => (await locator.textContent()).replace(/\s+/g, ' ').trim();
	const pane = (id) => popover.locator(`[data-pane="${id}"]`).first();
	const back = popover.locator('.back');
	const plan = await text(popover.getByRole('region', { name: 'Plan usage' }));
	check(/^Claude 35% left ?5-hour limit, resets in/.test(plan), 'the plan leads, under its name', plan);
	check(!/Context|full/.test(plan), 'the context is not in the plan part', plan);
	check((await popover.getByRole('region', { name: 'This chat' }).count()) === 1, 'the context has its own part');
	check((await noHorizontalOverflow()).length === 0, 'main screen fits the viewport', await noHorizontalOverflow());
	if (shots) await page.screenshot({ path: join(shots, `usage-${name}.png`) });

	await press(pane('plan'));
	check((await text(popover)).includes('Checked 42m ago'), 'the plan says when it was checked', await text(popover));
	await press(back);
	await press(pane('all'));
	const accounts = await popover.locator('.account').allTextContents();
	check(accounts.length === 4, 'every account is listed', accounts);
	check((await text(pane('provider:codex'))).includes('70% left'), 'ChatGPT shows its window, not its extra credits');
	check((await text(pane('provider:fal-ai'))).includes('$18.11 left'), 'fal.ai balance shown');
	check((await noHorizontalOverflow()).length === 0, 'account list fits the viewport', await noHorizontalOverflow());
	if (shots) await page.screenshot({ path: join(shots, `usage-accounts-${name}.png`) });
	await press(pane('provider:codex'));
	check((await text(popover)).includes('12.5 extra credits available'), 'ChatGPT extra credits in its details');
	await press(back);
	await press(pane('provider:router'));
	check((await text(popover)).includes('Checked 25m ago'), 'a stale provider says when it was checked', await text(popover));

	// ── Settings panels ──
	await page.goto(`${base}?view=settings`);
	// Settings > Providers > fal.ai: the key shows in its list row and its detail.
	const detail = page.locator('.st-dwrap', { has: page.getByRole('heading', { name: 'Media key', level: 2 }) });
	await detail.waitFor();
	check((await detail.getByText('fal-abc...wxyz').count()) >= 1, 'fal.ai detail shows the saved key');
	check((await page.getByText(/Admin API key|billing access/i).count()) === 0, 'no fal.ai Admin billing UI');
	check((await noHorizontalOverflow()).length === 0, 'settings panel fits the viewport', await noHorizontalOverflow());
	if (shots) await page.screenshot({ path: join(shots, `settings-${name}.png`), fullPage: true });

	check(errors.length === 0, 'no page errors', errors);
	await context.close();
}

try {
	await run({ width: 1440, height: 900 }, false);
	await run({ width: 390, height: 844 }, true);
	console.log(`usage rows: ${passed} checks passed`);
} finally {
	await browser.close();
}
