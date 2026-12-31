// Journey: put the sidebar's chats in an order of your own.
//
// Needs you and Active list a project's chats in the order they were started.
// The user can move one: drag it with a mouse, press Alt and an arrow key, or
// on touch hold it until it lifts and drag. The row follows the pointer, the
// rows it passes step aside, and the order is kept with the account.
//
// Guards: the drag also opens the chat it moved, the row does not follow the
// pointer, letting go drops it somewhere other than where it was drawn, Escape
// or a cancelled touch still moves it, a finger that only scrolls picks a row
// up, a hold with no drag stops starting selection, a drag near the edge of
// a long list cannot reach the rows out of sight, or the app reading the
// account's settings again takes the row out of the finger (#2452).
//
// The chats are the case's own (created through the API, deleted by the runner
// afterwards). They share one group ("No project") with whatever else has no
// project, and as the newest they are its last rows.
// `--mobile-shell` runs the touch cases in the built `/mobile/` app.
import { runJourney } from './runner.mjs';
import { api, expect, gotoApp, showSidebar, waitChat, chatState } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const CARD = (id) => `[data-session-card="${id}"]`;

async function openApp(page, status) {
	if (mobileShell) {
		await page.goto(new URL('/mobile/', status.urls.preview_listener).href);
		expect(new URL(page.url()).pathname === '/mobile/', 'native evidence uses the real phone bundle');
	} else {
		await gotoApp(page, status);
		await waitChat(page, { surface: 'new' });
	}
}

async function setupChats({ page, status, log }, count) {
	await openApp(page, status);
	const ids = [];
	for (let i = 0; i < count; i++) ids.push((await api(page, 'POST', '/sessions', {})).session_id);
	await showSidebar(page);
	for (const id of ids) await page.locator(CARD(id)).waitFor({ state: 'attached', timeout: 30_000 });
	page.__chats = ids;
	log(`${count} chats${mobileShell ? ' in /mobile/' : ''}`);
}

/** The case's own chats in the order Active lists them. */
const order = (page) => page.evaluate((ids) =>
	[...document.querySelectorAll('[data-group="active"] [data-session-card]')].map((el) => el.dataset.sessionCard).filter((id) => ids.includes(id)),
page.__chats);

async function expectOrder(page, want, what) {
	const same = (now) => now.length === want.length && now.every((id, i) => id === want[i]);
	let now = [];
	for (let attempt = 0; attempt < 20; attempt++) {
		now = await order(page);
		if (same(now)) return;
		await page.waitForTimeout(100);
	}
	const name = (ids) => ids.map((id) => page.__chats.indexOf(id)).join(',');
	throw new Error(`${what}: expected ${name(want)}, got ${name(now)}`);
}

/** Every row is at rest in its own place, nothing lifted, glided or stepped aside. */
async function expectRest(page) {
	await page.waitForFunction(() => [...document.querySelectorAll('[data-session-card]')].every((el) =>
		!el.style.transform && !el.classList.contains('moving') && !el.classList.contains('held') && el.getAnimations().length === 0
	), null, { timeout: 5_000 }).catch(() => { throw new Error('a row never came to rest after the move'); });
}

const middle = async (page, id) => {
	const box = await page.locator(CARD(id)).boundingBox();
	return { x: box.x + 60, y: box.y + box.height / 2, height: box.height };
};

/** Mid-drag the row is drawn under the pointer, over the others. */
async function expectFollows(page, id, y) {
	const now = await middle(page, id);
	expect(Math.abs(now.y - y) <= 3, `the row follows the pointer: it is drawn at ${now.y}, the pointer is at ${y}`);
	expect(await page.locator(CARD(id)).evaluate((el) => el.classList.contains('moving')), 'the row being moved is lifted');
}

/** Drag `id` onto the row `over` with the mouse; `beforeDrop` runs with the button still down. */
async function mouseDrag(page, id, over, beforeDrop) {
	await page.locator(CARD(id)).scrollIntoViewIfNeeded();
	const from = await middle(page, id);
	const to = await middle(page, over);
	await page.mouse.move(from.x, from.y);
	await page.mouse.down();
	await page.mouse.move(from.x, to.y, { steps: 12 });
	await expectFollows(page, id, to.y);
	if (beforeDrop) await beforeDrop();
	await page.mouse.up();
}

/** One finger: press, optionally hold, travel, look, lift (or be cancelled). */
async function finger(page, { x, y }, { hold = 0, dy = 0, steps = 12, beforeLift, cancel = false }) {
	const cdp = await page.context().newCDPSession(page);
	const touch = (type, touchPoints) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints });
	try {
		await touch('touchStart', [{ x, y }]);
		if (hold) {
			await page.waitForTimeout(hold);
			// A slow page lifts the row later; a finger that travels first only scrolls.
			await page.locator('.scard-frame.held').waitFor({ timeout: 5_000 });
		}
		for (let step = 1; dy && step <= steps; step++) {
			await touch('touchMove', [{ x, y: y + (dy * step) / steps }]);
			await page.waitForTimeout(16);
		}
		await page.waitForTimeout(50); // the last step is delivered with the next frame
		if (beforeLift) await beforeLift();
		await touch(cancel ? 'touchCancel' : 'touchEnd', []);
	} finally {
		await cdp.detach();
	}
}

const HOLD = 650;
const centre = (page, id) => page.evaluate((selector) => document.querySelector(selector).scrollIntoView({ block: 'center' }), CARD(id));
const listScroll = (page) => page.evaluate(() => document.querySelector('.sidebar .list').scrollTop);

/**
 * Have the app read the account again, as it does about once a minute and when
 * the connection comes back, and wait until it has taken the settings in. The
 * saved layout gets a width of its own to tell by; a new dev instance has no
 * saved layout, and a preview cannot write one.
 */
async function readAccountAgain(page) {
	const sidebarWidth = 333;
	await page.route('**/api/v1/preferences/all', async (route) => {
		const response = await route.fetch();
		const body = await response.json();
		body.preferences.layout = { sidebarCollapsed: false, sidebarWidth };
		await route.fulfill({ response, json: body });
	});
	const list = page.waitForResponse((response) => /\/sessions\/cursor\?.*membership=active/.test(response.url()));
	await page.evaluate(() => window.dispatchEvent(new Event('online')));
	await page.waitForFunction((width) => JSON.parse(localStorage.getItem('ai-shuffle-layout') ?? '{}').sidebarWidth === width, sidebarWidth);
	await list;
}

await runJourney({
	name: 'sidebar-move',
	viewports: ['desktop', 'phone'],
	cases: [
		{
			name: 'mouse-and-keys',
			viewports: ['desktop'],
			setup: (ctx) => setupChats(ctx, 3),
			async act({ page, mark }) {
				const [a, b, c] = page.__chats;
				await expectOrder(page, [a, b, c], 'chats start in the order they were started');

				await mark('drag the last chat above the first');
				await mouseDrag(page, c, a);
				await expectOrder(page, [c, a, b], 'the dragged chat is first');
				await expectRest(page);
				expect((await chatState(page))?.surface === 'new', 'moving a chat does not open it');

				await mark('Escape puts a chat being dragged back');
				await mouseDrag(page, c, b, () => page.keyboard.press('Escape'));
				await expectRest(page);
				await expectOrder(page, [c, a, b], 'Escape moves nothing');

				await mark('Alt+Down moves the focused chat, and it keeps focus');
				await page.locator(`${CARD(c)} .scard`).focus();
				await page.keyboard.press('Alt+ArrowDown');
				await expectOrder(page, [a, c, b], 'Alt+Down moves one place');
				await page.keyboard.press('Alt+ArrowDown');
				await expectOrder(page, [a, b, c], 'the row keeps focus, so a second press moves it again');
				await page.keyboard.press('Alt+ArrowUp');
				await expectOrder(page, [a, c, b], 'Alt+Up moves it back up');
				await expectRest(page);
			},
			async verify({ page }) {
				// A plain click still opens the chat.
				await page.locator(`${CARD(page.__chats[2])} .scard`).click();
				await waitChat(page, { session: /^s:/ });
			}
		},
		{
			name: 'quick-mouse-from-a-row-edge',
			viewports: ['desktop'],
			throttles: ['fast'],
			setup: (ctx) => setupChats(ctx, 3),
			async act({ page, mark }) {
				const [a, b, c] = page.__chats;
				await centre(page, b);
				await mark('press near the first row\'s bottom edge; the first move is already over the next row');
				const from = await page.locator(CARD(a)).boundingBox();
				const to = await middle(page, c);
				await page.mouse.move(from.x + 60, from.y + from.height - 3);
				await page.mouse.down();
				await page.mouse.move(from.x + 60, to.y);
				await page.mouse.up();
				await expectOrder(page, [b, c, a], 'the chat moved though the mouse left its row at once');
				await page.waitForTimeout(700);
				expect(!(await page.getByRole('button', { name: 'Cancel selection' }).isVisible()), 'the finished drag does not start selection');
				await expectRest(page);
			}
		},
		{
			name: 'keys-past-the-edge',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await setupChats(ctx, 24);
				const { session_id: id } = await api(ctx.page, 'POST', '/sessions', {});
				await api(ctx.page, 'PATCH', `/sessions/${id}/active`, { is_active: false, snoozed_until: new Date(Date.now() + 86_400_000).toISOString() });
				await ctx.page.locator('.sidebar .snoozed-foot').waitFor({ timeout: 30_000 });
			},
			async act({ page, mark }) {
				const first = page.__chats[0];
				/** The row is whole: below the list's top and clear of the Snoozed line held over its foot. */
				const expectSeen = async (what) => {
					await expectRest(page);
					const seen = await page.evaluate((selector) => {
						const row = document.querySelector(selector).getBoundingClientRect();
						const list = document.querySelector('.sidebar .list').getBoundingClientRect();
						const foot = document.querySelector('.sidebar .snoozed-foot').getBoundingClientRect();
						return { above: row.top - list.top, below: foot.top - row.bottom };
					}, CARD(first));
					expect(seen.above >= 0 && seen.below >= 0, `${what}: ${JSON.stringify(seen)}`);
				};
				await centre(page, first);
				await page.locator(`${CARD(first)} .scard`).focus();
				await mark('Alt+Down past the bottom of the list, one place at a time');
				for (let i = 0; i < 16; i++) {
					await page.keyboard.press('Alt+ArrowDown');
					await expectSeen(`the moved row is in view after ${i + 1} down`);
				}
				await mark('and back up past the top');
				for (let i = 0; i < 16; i++) {
					await page.keyboard.press('Alt+ArrowUp');
					await expectSeen(`the moved row is in view after ${i + 1} up`);
				}
				await expectOrder(page, page.__chats, 'as many places up as down');
			}
		},
		{
			// A preview grant cannot write account preferences, so this case signs in
			// as the dev instance's own owner, whose port serves the stamped build.
			name: 'kept-with-the-account',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				const port = ctx.status.app?.local_port;
				expect(Number.isInteger(port), 'the dev instance reports its local-owner port');
				await setupChats({ ...ctx, status: { ...ctx.status, urls: { ui: `http://localhost:${port}/` } } }, 3);
			},
			async act({ page, mark }) {
				const [a, b, c] = page.__chats;
				await mark('drag the last chat above the first');
				await mouseDrag(page, c, a);
				await expectOrder(page, [c, a, b], 'the dragged chat is first');
				await expectRest(page);
			},
			async verify({ page }) {
				const [a, b, c] = page.__chats;
				const saved = async () => (await api(page, 'GET', '/preferences/all')).preferences['ui:sidebar_chat_places'] ?? [];
				for (let attempt = 0; attempt < 40 && !(await saved()).some(([id]) => id === c); attempt++) await page.waitForTimeout(250);
				expect((await saved()).some(([id]) => id === c), 'the move was saved to the account');
				// Without this browser's cache the order can only come from the account.
				await page.evaluate(() => localStorage.clear());
				await page.reload();
				await page.locator(CARD(a)).waitFor({ timeout: 30_000 });
				await expectOrder(page, [c, a, b], 'the order in a browser that never saw the move');
			}
		},
		{
			name: `${mobileShell ? 'native' : 'responsive'}-hold-and-drag`,
			viewports: ['phone'],
			setup: (ctx) => setupChats(ctx, 3),
			async act({ page, mark }) {
				const [a, b, c] = page.__chats;
				// Clear of the list's edges, where a drag also scrolls it.
				await centre(page, b);
				const pitch = (await middle(page, b)).y - (await middle(page, a)).y;

				await mark('hold the first chat, then drag it below the last');
				const from = await middle(page, a);
				await finger(page, from, { hold: HOLD, dy: pitch * 2, beforeLift: () => expectFollows(page, a, from.y + pitch * 2) });
				await expectOrder(page, [b, c, a], 'the held chat moved to the end');
				await expectRest(page);
				const bar = page.getByRole('button', { name: 'Cancel selection' });
				expect(!(await bar.isVisible()), 'moving a chat does not start selection');

				await mark('a touch the system takes away moves nothing');
				await finger(page, await middle(page, a), { hold: HOLD, dy: -pitch * 2, cancel: true });
				await expectRest(page);
				await expectOrder(page, [b, c, a], 'a cancelled touch moves nothing');

				await mark('Escape puts the held chat back and leaves the chat list open');
				await finger(page, await middle(page, a), { hold: HOLD, dy: -pitch * 2, beforeLift: () => page.keyboard.press('Escape') });
				await expectRest(page);
				await expectOrder(page, [b, c, a], 'Escape moves nothing');
				expect(await page.getByRole('complementary', { name: 'Chats' }).isVisible(), 'Escape during a drag keeps the chat list open');

				await mark('hold and let go: selection, as before');
				await finger(page, await middle(page, b), { hold: HOLD });
				if (mobileShell) {
					// The phone app opens the row's actions; closing them leaves it selected.
					const actions = page.getByRole('dialog', { name: 'Chat actions' });
					await actions.waitFor({ timeout: 5_000 });
					await page.goBack();
					await actions.waitFor({ state: 'hidden', timeout: 5_000 });
				}
				await bar.waitFor({ timeout: 5_000 });
				await bar.click();
				await bar.waitFor({ state: 'hidden' });
				await expectOrder(page, [b, c, a], 'selecting moves nothing');
			}
		},
		{
			name: `${mobileShell ? 'native' : 'responsive'}-drag-while-settings-load`,
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => setupChats(ctx, 3),
			async act({ page, mark }) {
				const [a, b, c] = page.__chats;
				await centre(page, b);
				const from = await middle(page, a);
				const dy = ((await middle(page, b)).y - from.y) * 2;
				await mark('the account is read again while the first chat is held below the last');
				await finger(page, from, {
					hold: HOLD,
					dy,
					async beforeLift() {
						await expectFollows(page, a, from.y + dy);
						await readAccountAgain(page);
						await expectFollows(page, a, from.y + dy);
					}
				});
				await expectOrder(page, [b, c, a], 'the chat lands where the finger let it go');
				await expectRest(page);
			}
		},
		{
			name: `${mobileShell ? 'native' : 'responsive'}-long-list`,
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => setupChats(ctx, 20),
			async act({ page, mark }) {
				const ids = page.__chats;
				const first = ids[0];
				await centre(page, first);

				await mark('a finger that moves at once scrolls the list and picks nothing up');
				const before = await listScroll(page);
				await finger(page, await middle(page, ids[2]), { dy: -160 });
				await page.waitForTimeout(400);
				expect(await listScroll(page) > before + 60, `the list scrolled, from ${before} to ${await listScroll(page)}`);
				await expectOrder(page, ids, 'scrolling moves nothing');
				await expectRest(page);

				await mark('hold a chat at the bottom edge: the list scrolls under it to the end');
				await centre(page, first);
				const from = await middle(page, first);
				const bottom = await page.evaluate(() => document.querySelector('.sidebar .list').getBoundingClientRect().bottom);
				await finger(page, from, { hold: HOLD, dy: bottom - 10 - from.y, beforeLift: () => page.waitForTimeout(3000) });
				await expectOrder(page, [...ids.slice(1), first], 'the chat reached the end of a list longer than the screen');
				await expectRest(page);
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
