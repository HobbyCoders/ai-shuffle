// Screenshots of tests/chat-controls.html at 390x844 for review (#1816).
// Needs browser-mcp's playwright-core (`cd ../browser-mcp && npm ci`) and a
// Chromium (CHROMIUM_PATH). Serve the fixture first:
//   npx vite dev --config tests/vite.chat-controls.config.js --port 5191 --strictPort
//   CHROMIUM_PATH=... node tests/shoot-chat-controls.mjs [outDir] [scenario...]
import { createRequire } from 'node:module';
import { mkdirSync } from 'node:fs';
import { resolve } from 'node:path';

const require = createRequire(new URL('../../browser-mcp/package.json', import.meta.url));
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright-core');
const BASE = process.env.FIXTURE_URL ?? 'http://localhost:5191/mobile/tests/chat-controls.html';
const out = resolve(process.argv[2] ?? 'tests/.shots');
const only = process.argv.slice(3);
mkdirSync(out, { recursive: true });

const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH, headless: true });
const errors = [];

async function open(query = '', { height = 844, reducedMotion = 'reduce' } = {}) {
	const page = await browser.newPage({ viewport: { width: 390, height }, deviceScaleFactor: 2, hasTouch: true, reducedMotion });
	page.on('pageerror', (e) => errors.push(`${query}: ${e.message}`));
	page.on('console', (m) => { if (m.type() === 'error') errors.push(`${query}: ${m.text()}`); });
	await page.goto(`${BASE}${query}`);
	await page.waitForSelector('.qbar', { timeout: 20000 });
	await page.waitForTimeout(600);
	return page;
}
const shot = (page, name) => page.screenshot({ path: `${out}/${name}.png` });

const bar = (page) => page.locator('.mobile-composer-controls');
const line = (page) => page.locator('.composer-context-line');
/** Tap a control and wait for the sheet with that title. */
async function openSheet(page, opener, title) {
	await opener.click();
	await page.getByRole('dialog', { name: title, exact: true }).waitFor({ timeout: 5000 });
	await page.waitForTimeout(400);
}
async function closeSheet(page) {
	await page.keyboard.press('Escape');
	await page.locator('.mcp.shown').waitFor({ state: 'hidden', timeout: 5000 });
}

const scenarios = {
	// The composer at rest, then each of the four sheets from its own control.
	async rest(theme) {
		const page = await open(`?theme=${theme}`);
		await shot(page, `${theme}-1-rest`);
		await openSheet(page, bar(page).locator('[data-cell="model"]'), 'Model');
		await shot(page, `${theme}-2-model`);
		await closeSheet(page);
		await openSheet(page, bar(page).locator('[data-cell="access"]'), 'Permissions');
		await shot(page, `${theme}-3-permissions`);
		await closeSheet(page);
		await openSheet(page, bar(page).locator('[data-cell="usage"] button').first(), 'Context and usage');
		await shot(page, `${theme}-4-usage`);
		await closeSheet(page);
		await openSheet(page, line(page).locator('[data-controls-trigger]'), 'Setup');
		await shot(page, `${theme}-5-setup`);
		await closeSheet(page);
		await line(page).locator('[data-tasks-trigger]').click();
		await page.locator('.mcp.shown [data-page="tasks"]').waitFor({ timeout: 5000 });
		await page.waitForTimeout(400);
		await shot(page, `${theme}-6-tasks`);
		await page.close();
	},
	async keyboard(theme) {
		const page = await open(`?theme=${theme}`, { height: 520 });
		await page.locator('.ProseMirror').click();
		await page.keyboard.type('Also cover the AppImage permissions step and the desktop entry file for GNOME and KDE users who install by hand');
		await page.waitForTimeout(300);
		await shot(page, `${theme}-7-keyboard-up`);
		await page.close();
	},
	async prompts(theme) {
		const page = await open(`?theme=${theme}&prompt=all`);
		await shot(page, `${theme}-8-prompt-1of4`);
		const knob = page.getByRole('slider').first();
		const box = await knob.boundingBox();
		await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
		await page.mouse.down();
		await page.mouse.move(box.x + box.width / 2 + 90, box.y + box.height / 2, { steps: 8 });
		await shot(page, `${theme}-9-sliding`);
		await page.mouse.move(box.x + box.width / 2 + 160, box.y + box.height / 2, { steps: 4 });
		await page.mouse.up();
		await page.waitForTimeout(300);
		await shot(page, `${theme}-10-approved`);
		await page.waitForTimeout(1200);
		await shot(page, `${theme}-11-next-access`);
		await page.getByRole('button', { name: /of \d+\. Show the next/ }).click();
		await page.getByRole('button', { name: /of \d+\. Show the next/ }).click();
		await page.waitForTimeout(400);
		await shot(page, `${theme}-12-question`);
		await page.close();
	},
	// Setup's Runs on row opens its own page (the row is fixed text when the chat cannot move).
	async runsOn(theme) {
		const page = await open(`?theme=${theme}`);
		await openSheet(page, line(page).locator('[data-controls-trigger]'), 'Setup');
		const runner = page.locator('.mcp.shown').getByRole('button', { name: /^(Runner:|Runs on )/ });
		if (await runner.count()) { await runner.first().click(); await page.waitForTimeout(600); }
		await shot(page, `${theme}-13-runs-on-menu`);
		const other = page.getByRole('menuitem', { name: 'ServerWorker' });
		if (await other.count()) { await other.click(); await page.waitForTimeout(600); }
		await shot(page, `${theme}-14-runs-on-busy`);
		await page.close();
	},
	async conn(theme) {
		const page = await open(`?theme=${theme}&prompt=none`);
		await page.getByRole('button', { name: /^Connected to/ }).click();
		await page.waitForTimeout(500);
		await shot(page, `${theme}-17-connected-to`);
		await page.close();
	},
	// Dragging a sheet's header down closes it.
	async drag(theme) {
		const page = await open(`?theme=${theme}&prompt=none`, { reducedMotion: 'no-preference' });
		await openSheet(page, bar(page).locator('[data-cell="access"]'), 'Permissions');
		const head = await page.locator('.mcp.shown .mcp-head').boundingBox();
		const x = head.x + head.width / 2, y = head.y + 6;
		await page.mouse.move(x, y);
		await page.mouse.down();
		await page.mouse.move(x, y + 90, { steps: 8 });
		await shot(page, `${theme}-19-drag-half`);
		await page.mouse.move(x, y + 320, { steps: 6 });
		await page.mouse.up();
		await page.waitForTimeout(600);
		console.log('sheet closed after drag:', !(await page.locator('.mcp.shown').count()));
		await page.close();
	},
	// #2274: the context meter on a provider model, unknown window vs a server-resolved one.
	async contextBound(theme) {
		for (const bound of ['unknown', 'server']) {
			const page = await open(`?theme=${theme}&prompt=none&bound=${bound}`);
			const label = await page.locator('.qcell.usage .usage-indicator').getAttribute('aria-label');
			const quick = await page.locator('.qcell.usage .usage-percent').textContent();
			console.log(`${bound}: quick bar "${quick}", label "${label}"`);
			await shot(page, `${theme}-21-context-${bound}-bar`);
			await openSheet(page, bar(page).locator('[data-cell="usage"] button').first(), 'Context and usage');
			await shot(page, `${theme}-22-context-${bound}-sheet`);
			await page.close();
		}
	}
};

for (const theme of ['dark', 'vercel']) {
	for (const [name, run] of Object.entries(scenarios)) {
		if (only.length && !only.includes(name)) continue;
		try { await run(theme); } catch (e) { errors.push(`${theme}/${name}: ${e.message.split('\n')[0]}`); }
	}
}
await browser.close();
console.log(errors.length ? `errors:\n${errors.join('\n')}` : 'no page errors');
