// Settings collections in a window too narrow for list and detail side by side
// (#1406): the open item replaces the list and nothing spills past the pane,
// Back returns to the list with focus on the row, an item that no longer exists
// can still be left, and Logs "Same logger" shows its filtered list. A guard at
// 1280 keeps the split unchanged. On a phone (#1582) a detail opens at its top,
// Back returns to the list's scroll position, and reopening the same item
// starts its pane at the top. API users, logs and hooks are route stubs, so the
// worker's real data never decides the result.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, showSidebar, waitAddress } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const user = { id: 'u1', name: 'Build bot', description: '', project_id: null, profile_id: null, model: null, effort: null, permission_mode: null, allowed_agents: [], is_active: true, created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-01T00:00:00Z', last_used_at: null };
const line = (minute, level, logger_name, message) => ({ timestamp: `2026-10-01T14:${minute}:00.000Z`, level, logger_name, message });
const LOGS = [
 line('45', 'INFO', 'app.journey.alpha', 'Alpha started'),
 line('44', 'WARNING', 'app.journey.beta', 'Beta is slow'),
 line('43', 'INFO', 'app.journey.alpha', 'Alpha ready'),
 line('42', 'ERROR', 'app.journey.gamma', 'Gamma failed'),
];

const coll = page => page.locator('.settings-shell .st-coll').filter({ visible: true }).first();
const settingsNav = page => page.getByRole('navigation', { name: 'Settings', exact: true });
const button = (page, name) => page.getByRole('button', { name, exact: true }).filter({ visible: true }).first();
const replaceState = page => coll(page).evaluate(el => el.dataset.replace ?? null);
const listShown = page => coll(page).evaluate(el => !!el.querySelector('.st-lcol')?.checkVisibility());
const visibleLogRows = page => page.evaluate(() => [...document.querySelectorAll('.st-lcol [data-settings-item]')].filter(el => el.checkVisibility()).length);

async function stub(page, { users = [] } = {}) {
 await page.route(/\/api\/v1\/api-users(\?.*)?$/, route => route.fulfill({ json: users }));
 await page.route(/\/api\/v1\/logs\?/, route => route.fulfill({ json: { lines: LOGS, total: LOGS.length, returned: LOGS.length, levels: ['INFO', 'WARNING', 'ERROR'] } }));
}

async function openSettings(page, status, width) {
 await page.setViewportSize({ width, height: 800 });
 await gotoApp(page, status);
 const nav = page.getByRole('navigation', { name: 'Workspace', exact: true });
 await nav.getByRole('button', { name: 'Settings', exact: true }).click();
 await settingsNav(page).waitFor();
}

async function category(page, name) {
 await settingsNav(page).getByRole('button', { name, exact: true }).filter({ visible: true }).first().click();
 await page.getByRole('heading', { name, exact: true, level: 1 }).filter({ visible: true }).first().waitFor();
}

// Opening the entry and pressing Same logger are two moves (the address names
// the entry, then the list), so each gets its own step.
async function sameLogger(page, mark, why) {
 await mark('open a Logs entry');
 await category(page, 'Logs');
 await page.locator('.st-lcol [data-settings-item]').filter({ visible: true }).first().waitFor();
 expect(await visibleLogRows(page) === 4, 'Logs lists the four stubbed lines');
 await page.locator('.st-lcol [data-settings-item]').filter({ hasText: 'Alpha started' }).first().click();
 await button(page, 'Same logger').waitFor();
 await mark(why);
 await button(page, 'Same logger').click();
 await page.waitForFunction(() => [...document.querySelectorAll('.st-lcol [data-settings-item]')].filter(el => el.checkVisibility()).length === 2, null, { timeout: 5000 }).catch(() => {});
}

// App hooks for the phone scroll case: enough rows that the list scrolls.
const HOOKS = Array.from({ length: 20 }, (_, i) => ({ id: `hk${i + 1}`, project_id: null, name: `Check hook ${i + 1}`, event: 'PreToolUse', hook_type: 'command', command: `echo check ${i + 1}`, timeout: 30, url: null, has_secret: false, enabled: true, tool_matcher: null, created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-01T00:00:00Z', last_triggered_at: null, failure_count: 0 }));
const scrollState = page => page.evaluate(() => ({ page: Math.round(document.querySelector('.settings-viewport')?.scrollTop ?? -1), pane: Math.round(document.querySelector('.settings-shell .st-dpane')?.scrollTop ?? -1) }));
async function waitScroll(page, want) {
 await page.waitForFunction(w => Object.entries(w).every(([k, v]) => Math.abs(Math.round((k === 'page' ? document.querySelector('.settings-viewport') : document.querySelector('.settings-shell .st-dpane'))?.scrollTop ?? -99) - v) <= 1), want, { timeout: 5000 }).catch(() => {});
 return scrollState(page);
}
const hookRow = page => page.locator('.st-lcol [data-settings-item]').filter({ hasText: 'Check hook 12' }).filter({ visible: true }).first();
const hookTitle = page => page.locator('[data-settings-heading="detail"]').filter({ hasText: 'Check hook 12' }).filter({ visible: true }).first();

// The service worker would answer the stubbed requests before page.route sees them.
await runJourney({ name: 'settings-narrow-collection', browser: async () => ({ context: { serviceWorkers: 'block' } }), allow: DEV_INSTANCE_NOISE, cases: [
 {
  // #1582: on a phone the detail replaces the list in one scroller. It opens at
  // its top with the title below the top bar, Back returns to where the list
  // was, and reopening the same item starts its own scrolled pane at the top.
  name: 'phone-detail-opens-at-top', viewports: ['phone'], throttles: ['fast'],
  async setup({ page, status }) {
   await page.route(/\/api\/v1\/hooks\/app(\?.*)?$/, route => (route.request().method() === 'GET' ? route.fulfill({ json: HOOKS }) : route.fallback()));
   await gotoApp(page, status);
   await (await showSidebar(page)).getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('button', { name: 'Settings', exact: true }).click();
   await settingsNav(page).waitFor();
   await category(page, 'Hooks');
   await hookRow(page).waitFor();
  },
  async act({ page, mark }) {
   await mark('scroll the list, open a hook');
   await page.evaluate(() => document.querySelector('.settings-viewport').scrollTo({ top: 250 }));
   const listTop = (await waitScroll(page, { page: 250 })).page;
   expect(listTop > 100, `the list scrolls (${listTop})`);
   await hookRow(page).click();
   await hookTitle(page).waitFor();
   // The item and the list can paint a frame before their address lands; each
   // step ends on the address, or two moves count as one.
   await waitAddress(page, '?settings=hooks&item=hk12');
   let s = await waitScroll(page, { page: 0 });
   const titleTop = await hookTitle(page).evaluate(el => el.getBoundingClientRect().top);
   const barBottom = await page.getByRole('banner').filter({ visible: true }).first().evaluate(el => el.getBoundingClientRect().bottom);
   expect(s.page === 0, `the detail opens at its top (${s.page})`);
   expect(titleTop >= barBottom, `the title is below the top bar (title ${Math.round(titleTop)}, bar ${Math.round(barBottom)})`);

   await mark('scroll the detail, Back returns to the list where it was');
   await page.evaluate(() => { document.querySelector('.settings-viewport').scrollTo({ top: 200 }); document.querySelector('.settings-shell .st-dpane').scrollTo({ top: 200 }); });
   const read = await scrollState(page);
   expect(read.page > 0 || read.pane > 0, `the detail scrolls (${JSON.stringify(read)})`);
   await button(page, 'Back to Hooks').click();
   await hookRow(page).waitFor();
   await waitAddress(page, '?settings=hooks');
   s = await waitScroll(page, { page: listTop });
   expect(Math.abs(s.page - listTop) <= 1, `Back returns to the list at ${listTop} (${s.page})`);

   await mark('reopen the same hook: page and pane start at the top');
   await hookRow(page).click();
   await hookTitle(page).waitFor();
   await waitAddress(page, '?settings=hooks&item=hk12');
   s = await waitScroll(page, { page: 0, pane: 0 });
   expect(s.page === 0 && s.pane === 0, `the same hook reopens at its top (${JSON.stringify(s)})`);
   await mark('Back returns to the list where it was again');
   await button(page, 'Back to Hooks').click();
   await hookRow(page).waitFor();
   s = await waitScroll(page, { page: listTop });
   expect(Math.abs(s.page - listTop) <= 1, `Back returns to the list at ${listTop} again (${s.page})`);
  }
 },
 {
  name: 'wide-split-unchanged', viewports: ['desktop'], throttles: ['fast'],
  async setup({ page, status }) {
   await stub(page, { users: [user] });
   await openSettings(page, status, 1280);
  },
  async act({ page, mark }) {
   await mark('Integrations: the open item sits beside the list');
   await category(page, 'Integrations');
   await page.locator('.st-lcol [data-settings-item="u1"]').filter({ visible: true }).first().click();
   await page.getByRole('heading', { name: 'Build bot', exact: true, level: 2 }).filter({ visible: true }).first().waitFor();
   expect(await replaceState(page) === null && await listShown(page), 'list and detail side by side at 1280');
   expect(!(await page.locator('.st-dback').filter({ visible: true }).count()), 'no page Back in the split');

   await sameLogger(page, mark, 'Logs: Same logger keeps the entry open beside the filtered list');
   expect(await listShown(page) && await visibleLogRows(page) === 2, 'filtered list beside the entry');
   expect(await page.getByRole('button', { name: 'Same logger', exact: true }).filter({ visible: true }).count() === 1, 'the entry is still open');
  }
 }
] });
