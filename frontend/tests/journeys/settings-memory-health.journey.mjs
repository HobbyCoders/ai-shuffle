// Settings > Memory > Memory health against synthetic answers (never the
// owner's memory): healthy stays quiet, a loss shows on the Memory list's
// health row without opening it and never in the sidebar's "Needs you" lane
// (the owner cannot act on it; the worker repairs by itself), a late answer
// moves nothing in the detail pane, and a store never checked says so (#1042).
// It was a row on Settings > System until Settings was reorganized.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, showSidebar } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const MINUTE = 60;
const now = () => Math.floor(Date.now() / 1000);
const LOSS = 'Automatic cleanup has recorded 3 permanent deletions of older facts (3 at the archive limit; 0 on expiry). Raise the archive limit to keep more.';
const attention = (checkedAt = now() - 12 * MINUTE) => ({
	state: 'attention',
	checked_at: checkedAt,
	signals: [
		{ id: 'capacity', label: 'Capacity', state: 'attention', reason: LOSS },
		{ id: 'index', label: 'Search index', state: 'attention', reason: 'The search index is 40 facts behind.' },
		{ id: 'backup', label: 'Backup', state: 'healthy', reason: 'Backed up 2h ago.' }
	],
	repairs: []
});

const HEALTH = /\/api\/v1\/memory\/health(\?|$)/;
const row = (page) => page.locator('[data-setting-anchor="memory.health"]').filter({ visible: true }).first();
const hint = (page) => row(page).locator('.st-rh');
// The health item in the Memory list, beside Learned guidance.
const listRow = (page) => page.locator('[data-settings-item="health"]').filter({ visible: true }).first();
const details = (page) => page.locator('.mh-list').filter({ visible: true });
// The page carries no warning notice of its own: the row's value says it.
const pageNotice = (page) => page.locator('.settings-viewport .st-banner').filter({ visible: true });

/**
 * Answer the health check with `payload` (the app asks only as Settings >
 * Memory opens). With `held`, the answer waits until
 * `page.memoryHealth.release()` (a worker slow to answer). `answer(next)`
 * changes what later requests get.
 */
async function answerHealth(page, payload, { held = false } = {}) {
	let release;
	const gate = held ? new Promise((done) => (release = done)) : Promise.resolve();
	page.memoryHealth = { hits: 0, payload, release: () => release?.(), answer: (next) => (page.memoryHealth.payload = next) };
	await page.route(HEALTH, async (route) => {
		if (route.request().method() !== 'GET') return route.continue();
		page.memoryHealth.hits++;
		await gate;
		await route.fulfill({ json: page.memoryHealth.payload }).catch(() => {});
	});
}

/** Settings > Memory, the list only. */
async function openMemoryList(page, status, variant) {
	await gotoApp(page, status);
	if (variant.viewport === 'phone') await showSidebar(page);
	await page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('button', { name: 'Settings', exact: true }).click();
	await page.getByRole('navigation', { name: 'Settings', exact: true }).getByRole('button', { name: 'Memory', exact: true }).filter({ visible: true }).first().click();
	await listRow(page).waitFor({ timeout: 15_000 });
}

/** The list row's text, waited on until it has `text`. */
const listRowSays = (page, text) =>
	page.waitForFunction(
		(want) => [...document.querySelectorAll('[data-settings-item="health"]')].some((el) => el.checkVisibility() && el.textContent.includes(want)),
		text,
		{ timeout: 15_000 }
	);

const valueIs = (page, text) =>
	page.waitForFunction(
		(want) => [...document.querySelectorAll('[data-testid="memory-health"]')].some((el) => el.checkVisibility() && el.textContent.trim() === want),
		text,
		{ timeout: 15_000 }
	);

await runJourney({
	name: 'settings-memory-health',
	// The service worker would answer the health request before page.route sees it.
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	allow: [
		...DEV_INSTANCE_NOISE
	],
	cases: [
		{
			name: 'attention-on-time',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status, variant }) {
				await answerHealth(page, attention());
				await openMemoryList(page, status, variant);
			},
			async act({ page, mark }) {
				await mark('the Memory list shows the warning on the health row, unopened');
				await listRowSays(page, '2 need attention');
				expect((await listRow(page).locator('.st-dot.warn').count()) === 1, 'the health row carries a warning dot');
				expect((await pageNotice(page).count()) === 0, 'no warning notice in the page');
				await mark('opening the row shows the check and its details');
				await listRow(page).click();
				await valueIs(page, '2 need attention');
				expect((await hint(page).textContent()) === 'Checked 12m ago', 'the hint says when it checked');
				await details(page).waitFor({ timeout: 5_000 });
				expect((await details(page).textContent()).includes('The search index is 40 facts behind.'), 'the details list each signal');
				expect((await pageNotice(page).count()) === 0, 'no warning notice in the detail pane');
				await page.waitForTimeout(800);
			}
		},
	]
});
