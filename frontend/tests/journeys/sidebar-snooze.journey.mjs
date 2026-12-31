// Journey: snooze a chat from its sidebar row and bring it back.
//
// A snoozed chat leaves Active for its own Snoozed group, sorted by wake time,
// with the wake time where the row's age was ("until Fri 9:00 AM"). Unsnooze
// moves it straight back to Active. Guards: the row lands in the wrong group
// (Settled, or stays in Active), the group or its label is missing, the row
// jumps between groups while the change is in flight, or Snooze on a snoozed
// row opens its picker at the top of the panel, far from the row.
//
// On a phone a finger swipes a row right to snooze it. A snooze needs a time,
// so the swipe only opens the same picker: the row springs back, and moves to
// Snoozed once a time is picked. Dismissing the picker changes nothing. A
// right swipe on a snoozed row picks a new wake time; a left swipe keeps its
// old meaning (Move to Active). Guards: the swipe stays inert, the drag lane
// is not the snooze lane, the row slides away before a time is picked, or a
// dismissed picker still snoozes it.
//
// A wide row asks the same finger travel as a phone's: on the Fold's inner
// screen a slow 170px swipe opens the picker (right) and settles (left).
// Guards: the arm point grows with the row again (40% of the phone app's
// 856px list there is 342px). The responsive UI's sidebar is narrow at every
// width, so only `--mobile-shell` showed the bug. The phone app's swipe home
// has the same rule (#1636): a slow 150px drag right leaves the chat for the
// list on the Fold's inner screen as on its cover screen, and an 80px one does
// not. Guards: the settle point grows with the screen again (30% of 884px is
// 265px). That case runs only with `--mobile-shell`, as the swipe is the phone
// app's.
//
// Snoozed and Settled rest at the bottom of the panel: Needs you and Active
// read from the top, and the spare height sits between the two. Guards: the
// quiet groups sit right under Active again, a long list squeezes its rows to
// fit instead of scrolling, the last group cannot be scrolled into view, or a
// group opened in a nearly full panel shows none of its chats.
//
// The chat is the case's own (created through the API, deleted by the runner
// afterwards), so no seeded chat is touched. A short wake (the server's loop
// and the page's local re-group at the due time) is covered by unit tests and
// checked by hand: waiting a minute per variant is too slow for the suite.
// `--mobile-shell` runs the swipe cases in the built `/mobile/` app.
import { runJourney } from './runner.mjs';
import { SEEDED, api, expect, gotoApp, laneCard, laneOf, openFromSidebar, showSidebar, waitChat, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const CARD = (id) => `[data-session-card="${id}"]`;
/** The wake time in a row's second line, after the project. */
const WAKES = /(^|, )until \S/;

async function waitLane(page, id, lane, timeout = 30_000) {
	const sessions = await showSidebar(page);
	if (lane !== 'active') {
		const section = sessions.getByRole('button', { name: new RegExp(`^${lane === 'snoozed' ? 'Snoozed' : 'Settled'}`) }).first();
		await section.waitFor({ timeout });
		if ((await section.getAttribute('aria-expanded')) === 'false') await section.click();
	}
	try {
		await page.locator(laneCard(lane, id)).waitFor({ state: 'attached', timeout });
	} catch {
		throw new Error(`the row never reached the ${lane} group; it is in ${await laneOf(page, id)}`);
	}
}

/** What the server holds once the page's change has landed (the row moves first, optimistically). */
async function waitSaved(page, id, want, what) {
	let row = null;
	for (let attempt = 0; attempt < 40; attempt++) {
		row = await api(page, 'GET', `/sessions/${id}`);
		if (want(row)) return;
		await page.waitForTimeout(250);
	}
	throw new Error(`${what}; the server holds ${JSON.stringify({ is_active: row?.is_active, snoozed_until: row?.snoozed_until })}`);
}

/** The row's hover action, as sidebar-truth presses it (the buttons show on hover; a phone reaches them the same way). */
async function rowAction(page, id, name) {
	await showSidebar(page);
	await page.locator(CARD(id)).getByRole('button', { name, exact: true }).dispatchEvent('click');
}

/**
 * A finger along `path` (points { x, y, t }, `t` in ms after the press),
 * lifting at `liftAt` ms. Every touch event carries its own time, and the
 * phone app reads a drag's speed by those stamps, so the speed is
 * the path's however late a busy runner sends the events: nothing here
 * sleeps to make a speed.
 */
async function touchPath(page, path, liftAt) {
	const cdp = await page.context().newCDPSession(page);
	// Stamps in the recent past: Chrome clamps one from before the page
	// loaded, and the page has been open far longer than any gesture here.
	const base = Date.now() / 1000 - (liftAt + 50) / 1000;
	const send = (type, touchPoints, t) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints, timestamp: base + t / 1000 });
	try {
		const [press, ...moves] = path;
		await send('touchStart', [{ x: press.x, y: press.y }], press.t);
		for (const { x, y, t } of moves) await send('touchMove', [{ x, y }], t);
		await send('touchEnd', [], liftAt);
	} finally {
		await cdp.detach();
	}
}

/**
 * A slow finger drag `travel` px sideways from (x, y): 8px steps at
 * 0.27px/ms, resting 150ms before lifting, so only distance can complete it.
 */
async function dragScreen(page, x, y, travel) {
	const steps = Math.ceil(Math.abs(travel) / 8);
	const path = Array.from({ length: steps + 1 }, (_, i) => ({ x: x + (travel * i) / steps, y, t: i * 30 }));
	await touchPath(page, path, path.at(-1).t + 150);
}

/** The phone app shows its home, or the page over it, and nothing is still moving. */
async function expectHome(page, home, what) {
	try {
		await page.waitForFunction((want) => {
			const list = document.querySelector('.home-layer');
			const over = document.querySelector('.page-layer');
			if (!list || !over || list.inert === want || over.inert !== want) return false;
			return !over.style.transform && list.getAnimations().length + over.getAnimations().length === 0;
		}, home, { timeout: 5_000 });
	} catch {
		throw new Error(what);
	}
}

/**
 * Where the row is once it is at rest. A row that changes group glides to its
 * new place, at first under that group's sticky header, and a finger there
 * presses the header. The script is at the row about 100ms after the move,
 * sooner than a person could aim at it.
 */
async function restingBox(page, id) {
	const resting = await page.waitForFunction((selector) => {
		const row = document.querySelector(selector);
		if (!row || row.getAnimations().length > 0) return null;
		const { x, y, width, height } = row.getBoundingClientRect();
		return { x, y, width, height };
	}, CARD(id), { timeout: 5_000 }).catch(() => {
		throw new Error('the row never came to rest before the swipe');
	});
	return resting.jsonValue();
}

/**
 * A finger dragging across the row, 60% of its width (past the 40% commit
 * point), paced like a real swipe and held before lifting so it commits on
 * distance, not as a flick. `beforeLift` looks at the row mid-drag.
 * `travel` instead drags a fixed number of pixels, in 8px steps at most
 * 0.3px/ms, far below the flick speed, so only distance can commit it.
 */
async function swipeRow(page, id, direction, beforeLift, { travel: fixed } = {}) {
	await showSidebar(page);
	const row = page.locator(CARD(id));
	// Centred: the phone app's bar lies over the end of its list.
	await row.evaluate((el) => el.scrollIntoView({ block: 'center' }));
	const box = await restingBox(page, id);
	const y = box.y + box.height / 2;
	// Start clear of the screen edges, where the system takes back swipes.
	const from = direction > 0 ? box.x + 40 : box.x + box.width - 40;
	const travel = (fixed ?? box.width * 0.6) * direction;
	const steps = fixed ? Math.ceil(fixed / 8) : 10;
	const cdp = await page.context().newCDPSession(page);
	const touch = (type, touchPoints) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints });
	try {
		await touch('touchStart', [{ x: from, y }]);
		for (let step = 1; step <= steps; step++) {
			await touch('touchMove', [{ x: from + (travel * step) / steps, y }]);
			await page.waitForTimeout(fixed ? 30 : 16);
		}
		await page.waitForTimeout(150);
		if (beforeLift) await beforeLift(row);
		await touch('touchEnd', []);
	} finally {
		await cdp.detach();
	}
}

/** Mid-drag, the lane behind a right-swiped row is the armed snooze lane. */
async function expectSnoozeLane(row) {
	const lane = await row.evaluate((frame) => {
		const on = frame.querySelector('.lane.on');
		return { text: on?.textContent?.trim() ?? null, snooze: !!on?.classList.contains('snooze'), armed: frame.classList.contains('armed') };
	});
	expect(lane.snooze && lane.text === 'Snooze' && lane.armed, `a right swipe uncovers the armed Snooze lane, got ${JSON.stringify(lane)}`);
}

/** After a right swipe the row is back in place, not sliding off or folded. */
async function expectRowInPlace(page, id) {
	await page.waitForFunction((selector) => {
		const frame = document.querySelector(selector);
		const card = frame?.querySelector('.scard');
		return !!frame && !frame.classList.contains('sliding') && !frame.classList.contains('folded') && !frame.classList.contains('dragging')
			&& frame.getBoundingClientRect().height > 20 && !card?.style.transform;
	}, CARD(id), { timeout: 5000 }).catch(() => {
		throw new Error('the row did not spring back into place after the right swipe');
	});
}

const snoozePicker = (page) => page.getByRole('dialog', { name: 'Snooze chat' });

/**
 * The desktop picker opens right beside the row that opened it, not pinned
 * under the search bar (a snoozed row rests at the bottom of the panel, so
 * the picker used to open the whole panel's height away from it). The phone
 * shell's bottom sheet is left alone.
 */
async function expectPickerBesideRow(page, id) {
	const placed = await page.evaluate((selector) => {
		const sheet = document.querySelector('[role="dialog"][aria-label="Snooze chat"]');
		const row = document.querySelector(selector);
		if (!sheet || !row) return null;
		const s = sheet.getBoundingClientRect();
		const r = row.getBoundingClientRect();
		return { popover: sheet.classList.contains('popover'), gap: s.top >= r.bottom ? s.top - r.bottom : r.top - s.bottom, sheet: [s.top, s.bottom], row: [r.top, r.bottom] };
	}, CARD(id));
	expect(placed, 'the picker and its row are on the page');
	if (!placed.popover) return;
	expect(placed.gap >= 0 && placed.gap <= 12, `the picker opens beside its row, got ${JSON.stringify(placed)}`);
}

/** A swipe-right case's own chat, on the responsive phone UI or the native shell. */
async function swipeSetup({ page, status, log }, { settled = false } = {}) {
	if (mobileShell) {
		await page.goto(new URL('/mobile/', status.urls.preview_listener).href);
		expect(new URL(page.url()).pathname === '/mobile/', 'native evidence uses the real phone bundle');
	} else {
		await gotoApp(page, status);
		await waitChat(page, { surface: 'new' });
	}
	const { session_id: id } = await api(page, 'POST', '/sessions', {});
	if (settled) await api(page, 'PATCH', `/sessions/${id}/active`, { is_active: false });
	// A collapsed Settled group renders no rows: waitLane opens it.
	await waitLane(page, id, settled ? 'settled' : 'active');
	page.__snoozeChat = id;
	log(`chat ${id}${settled ? ' (settled)' : ''}${mobileShell ? ' in /mobile/' : ''}`);
}

/**
 * Type a wake time `days` from now at 10:00 into the open picker's own field.
 * Late on a Sunday the picker has a single quick choice, so a second,
 * different time comes from here; returns the value typed.
 */
async function pickCustom(page, days) {
	const picker = snoozePicker(page);
	const value = await page.evaluate((days) => {
		const d = new Date();
		d.setDate(d.getDate() + days);
		const pad = (n) => String(n).padStart(2, '0');
		return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T10:00`;
	}, days);
	// The phone keeps the date field behind one more tap.
	const other = picker.getByRole('button', { name: 'Another time', exact: true });
	if (await other.isVisible()) await other.click();
	await picker.getByLabel('Pick a date and time').fill(value);
	await picker.getByRole('button', { name: 'Snooze', exact: true }).click();
	await picker.waitFor({ state: 'hidden', timeout: 10_000 });
	return value;
}

/** Pick quick choice `index` in the open picker; returns its label. */
async function pickPreset(page, index) {
	const picker = snoozePicker(page);
	const choices = picker.getByRole('group', { name: 'Quick choices' }).getByRole('button');
	expect((await choices.count()) > index, `the picker offers quick choice ${index + 1}`);
	const picked = await choices.nth(index).getAttribute('aria-label');
	await choices.nth(index).click();
	await picker.waitFor({ state: 'hidden', timeout: 10_000 });
	return picked;
}

// Later journeys on this instance start from the same account settings. Cleanup
// runs after the browser context closes, so ask the owner listener directly.
async function restoreLanes(origin, before) {
	const key = 'sidebar_collapsed_groups';
	const res = await fetch(`${origin}/api/v1/preferences/${key}`, {
		method: before === undefined ? 'DELETE' : 'PUT',
		headers: { Origin: origin, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json' },
		...(before === undefined ? {} : { body: JSON.stringify({ key, value: before }) })
	});
	if (!res.ok) throw new Error(`restoring ${key} returned ${res.status}`);
}

await runJourney({
	name: 'sidebar-snooze',
	viewports: ['desktop', 'phone'],
	recorder: { selectors: ['snoozed=[data-group="snoozed"] [data-session-card]'] },
	cases: [
		{
			name: 'multi-select-actions',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status, variant }) {
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				// Chromium exercises the real controls but has no frameless Electron
				// window. Turn on its chrome styles and check the native drag source.
				if (variant.viewport === 'desktop') {
					await page.evaluate(() => document.documentElement.classList.add('desktop'));
				}
				page.__bulkChats = [];
				for (let i = 0; i < 2; i++) {
					const { session_id: id } = await api(page, 'POST', '/sessions', {});
					page.__bulkChats.push(id);
				}
				for (const id of page.__bulkChats) await waitLane(page, id, 'active');
			},
			async act({ page, mark, variant }) {
				const ids = page.__bulkChats;
				const chats = await showSidebar(page);
				const bar = chats.locator('.selbar');
				const action = (name) => bar.getByRole('button', { name, exact: true });
				const cancel = action('Cancel selection');
				const desktop = variant.viewport === 'desktop';
				const dragRegion = () => chats.locator('.p-head').evaluate(el => getComputedStyle(el).getPropertyValue('-webkit-app-region'));
				async function selectBoth() {
					const first = chats.locator(`${CARD(ids[0])} .scard`);
					await first.scrollIntoViewIfNeeded();
					const row = await first.boundingBox();
					await page.mouse.move(row.x + 40, row.y + row.height / 2);
					await page.mouse.down();
					try {
						await cancel.waitFor({ timeout: 5000 });
					} finally {
						await page.mouse.up();
					}
					await chats.locator(`${CARD(ids[1])} .scard`).click();
					await bar.getByText('2 selected', { exact: true }).waitFor();
				}

				await mark('select two chats and cancel from the toolbar');
				if (desktop) expect(await dragRegion() === 'drag', 'the regular desktop header is draggable');
				await selectBoth();
				if (desktop) {
					// Electron applies app regions in DOM order, not visual stacking
					// order. The toolbar takes the Ask bar's place at the foot, so the
					// header's drag region must not reach under its buttons.
					const [head, tools] = [await chats.locator('.p-head').boundingBox(), await bar.boundingBox()];
					expect(head.y + head.height <= tools.y, `the title bar's drag region (to ${head.y + head.height}) covers the selection toolbar (from ${tools.y})`);
				}
				await cancel.click();
				await cancel.waitFor({ state: 'hidden' });
				if (desktop) expect(await dragRegion() === 'drag', 'the desktop header is still draggable after cancel');
				for (const id of ids) await waitLane(page, id, 'active');

				await mark('snooze both chats from the selection toolbar');
				await selectBoth();
				await action('Snooze').click();
				await pickPreset(page, 0);
				await cancel.waitFor({ state: 'hidden' });
				for (const id of ids) {
					await waitLane(page, id, 'snoozed');
					await waitSaved(page, id, row => !row.is_active && !!row.snoozed_until, `bulk Snooze did not save ${id}`);
				}

				await mark('settle both chats from the selection toolbar');
				await selectBoth();
				await action('Settle').click();
				await cancel.waitFor({ state: 'hidden' });
				for (const id of ids) {
					await waitLane(page, id, 'settled');
					await waitSaved(page, id, row => !row.is_active && !row.snoozed_until, `bulk Settle did not save ${id}`);
				}
			}
		},
		{
			name: 'snooze-then-unsnooze',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status, log }) {
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				const { session_id: id } = await api(page, 'POST', '/sessions', {});
				await showSidebar(page); // a phone's drawer lists the rows only while open
				await page.locator(CARD(id)).waitFor({ state: 'attached', timeout: 30_000 });
				page.__snoozeChat = id;
				log(`chat ${id}`);
			},
			async act({ page, mark }) {
				const id = page.__snoozeChat;
				await waitLane(page, id, 'active');

				await mark('snooze with a quick choice');
				await rowAction(page, id, 'Snooze chat');
				const picker = page.getByRole('dialog', { name: 'Snooze chat' });
				await picker.waitFor({ timeout: 10_000 });
				await picker.getByRole('heading', { name: 'Snooze until' }).waitFor();
				const choices = picker.getByRole('group', { name: 'Quick choices' }).getByRole('button');
				expect((await choices.count()) >= 1, 'the picker offers at least one quick choice');
				const picked = await choices.first().getAttribute('aria-label');
				await choices.first().click();
				await picker.waitFor({ state: 'hidden', timeout: 10_000 });
				await waitLane(page, id, 'snoozed');
				const label = (await page.locator(`${CARD(id)} .say`).innerText()).trim();
				expect(WAKES.test(label), `the row shows its wake time, got ${JSON.stringify(label)} (picked ${picked})`);
				expect((await page.locator(`[data-group="settled"] ${CARD(id)}`).count()) === 0, 'a snoozed chat is not listed under Settled');
				await waitSaved(page, id, (row) => !row.is_active && !!row.snoozed_until, 'the snooze never reached the server');

				await mark('snooze the snoozed row again: the picker opens beside it, then dismiss');
				await rowAction(page, id, 'Snooze chat');
				await picker.waitFor({ timeout: 10_000 });
				// Its scale-in transition ends before the box is measured.
				await page.waitForFunction(() => {
					const sheet = document.querySelector('[role="dialog"][aria-label="Snooze chat"]');
					return !!sheet && sheet.getAnimations().length === 0;
				}, null, { timeout: 5_000 });
				await expectPickerBesideRow(page, id);
				await page.keyboard.press('Escape');
				await picker.waitFor({ state: 'hidden', timeout: 10_000 });
				await waitLane(page, id, 'snoozed');

				await mark('unsnooze');
				await rowAction(page, id, 'Unsnooze chat and move it to Active');
				await waitLane(page, id, 'active');
				expect(!(await page.locator(`${CARD(id)} .say`).allInnerTexts()).some((say) => WAKES.test(say.trim())), 'an active row shows no wake time');
				await waitSaved(page, id, (row) => row.is_active && !row.snoozed_until, 'unsnooze never cleared the wake time');
				// Hold: a late push or reload must not put it back in Snoozed.
				await page.waitForTimeout(1500);
				await waitLane(page, id, 'active', 1000);
			}
		},
		{
			// Snoozed and Settled are held above the bar. When the chats all but fill
			// the panel, opening one must still show a chat, not leave them all behind
			// the Settled line or the bar.
			name: 'open-with-no-room-left',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status }) {
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				const { session_id: snoozed } = await api(page, 'POST', '/sessions', {});
				const { session_id: settled } = await api(page, 'POST', '/sessions', {});
				await waitLane(page, snoozed, 'active');
				await api(page, 'PATCH', `/sessions/${snoozed}/active`, { is_active: false, snoozed_until: new Date(Date.now() + 86_400_000).toISOString() });
				await api(page, 'PATCH', `/sessions/${settled}/active`, { is_active: false });
				for (const lane of ['snoozed', 'settled']) {
					await waitLane(page, lane === 'snoozed' ? snoozed : settled, lane);
					const head = page.locator(`.sidebar .${lane}-foot button`);
					// Rows out of sight: the first click brings them up, the next closes.
					for (let i = 0; i < 3 && (await head.getAttribute('aria-expanded')) === 'true'; i++) {
						await head.click();
						await page.waitForTimeout(600);
					}
					expect((await head.getAttribute('aria-expanded')) === 'false', `${lane} closes`);
				}
			},
			async act({ page, mark }) {
				const spare = () => page.evaluate(() => document.querySelector('.sidebar .list > .spare').getBoundingClientRect().height);
				const { width } = page.viewportSize();
				/** Resize, and wait until the page has laid itself out at that height. */
				const resize = async (height) => {
					await page.setViewportSize({ width, height });
					await page.waitForFunction((height) => innerHeight === height, height);
					await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
				};
				await resize(2000);
				await resize(Math.round(2000 - (await spare()) + 16));
				expect(Math.abs((await spare()) - 16) <= 1, `16px are left over, got ${await spare()}`);
				for (const lane of ['snoozed', 'settled']) {
					const head = page.locator(`.sidebar .${lane}-foot button`);
					await mark(`open ${lane} with 16px to spare, then close it`);
					await head.click();
					await page.waitForFunction((lane) => {
						const list = document.querySelector('.sidebar .list');
						const row = list.querySelector(`[data-group="${lane}"] [data-session-card]`)?.getBoundingClientRect();
						// The rows fade out over the 16px above the Settled line.
						const edge = lane === 'snoozed'
							? list.querySelector('.settled-foot').getBoundingClientRect().top - 16
							: list.getBoundingClientRect().bottom - parseFloat(getComputedStyle(list).paddingBottom);
						return !!row && row.bottom <= edge + 1;
					}, lane, { timeout: 5_000 }).catch(() => {
						throw new Error(`opening ${lane} left its first chat out of sight`);
					});
					await page.waitForTimeout(600);
					await head.click();
					expect((await head.getAttribute('aria-expanded')) === 'false', `a second click closes ${lane}`);
				}
			}
		},
		// A chat opened by its link is scrolled into view by other code than the
		// lane's own line, and must rest where that line counts it as in view.
		...['snoozed', 'settled'].map((lane) => ({
			name: `${lane}-opened-by-link-then-closed`,
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status: instance, deferCleanup }) {
				// Which lanes are open is an account setting, and only the owner's address may save one.
				const port = instance.app?.local_port;
				expect(Number.isInteger(port), 'the dev instance reports its local-owner port');
				const status = { ...instance, urls: { ui: `http://localhost:${port}/` } };
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				const { preferences } = await api(page, 'GET', '/preferences/all');
				deferCleanup(() => restoreLanes(`http://127.0.0.1:${port}`, preferences.sidebar_collapsed_groups));
				const ids = {};
				for (const each of ['snoozed', 'settled']) {
					ids[each] = (await api(page, 'POST', '/sessions', {})).session_id;
					await api(page, 'PATCH', `/sessions/${ids[each]}/active`, {
						is_active: false,
						...(each === 'snoozed' ? { snoozed_until: new Date(Date.now() + 86_400_000).toISOString() } : {})
					});
					await waitLane(page, ids[each], each);
				}
				// The load below takes it from the account: let the save finish first.
				const saved = async () => (await api(page, 'GET', '/preferences/all')).preferences.sidebar_collapsed_groups ?? {};
				for (let i = 0; i < 40 && (await saved()).settled !== false; i++) await page.waitForTimeout(250);
				expect((await saved()).settled === false, 'the open Settled lane was saved');
				await page.setViewportSize({ width: page.viewportSize().width, height: 560 });
				await gotoApp(page, status, `/?session=${encodeURIComponent(ids[lane])}`);
				await page.locator(laneCard(lane, ids[lane])).waitFor({ state: 'attached' });
				await page.waitForTimeout(1500);
				expect(await page.evaluate(() => document.querySelector('.sidebar .list').scrollTop) > 0, `the list scrolled to the ${lane} chat`);
			},
			async act({ page, mark }) {
				const head = page.locator(`.sidebar .${lane}-foot button`);
				await mark(`close ${lane} with one click`);
				await head.click();
				expect((await head.getAttribute('aria-expanded')) === 'false', `one click closes ${lane}`);
				await page.waitForTimeout(600);
			}
		})),
		{ ...{
			name: `${mobileShell ? 'native' : 'responsive'}-swipe-right-snoozes`,
			viewports: ['phone'],
			setup: (ctx) => swipeSetup(ctx),
			async act({ page, mark }) {
				const id = page.__snoozeChat;
				await waitLane(page, id, 'active');

				await mark('swipe an active row right: the picker opens, the row stays');
				await swipeRow(page, id, 1, expectSnoozeLane);
				await snoozePicker(page).waitFor({ timeout: 10_000 });
				// The phone app's sheet carries the heading; the web picker has its own.
				await snoozePicker(page).getByRole('heading', { name: mobileShell ? 'Snooze chat' : 'Snooze until' }).waitFor();
				await expectRowInPlace(page, id);
				expect(await laneOf(page, id) === 'active', 'the row stays in Active until a time is picked');

				await mark('pick a quick choice: the row moves to Snoozed');
				const first = await pickPreset(page, 0);
				await waitLane(page, id, 'snoozed');
				await waitSaved(page, id, (row) => !row.is_active && !!row.snoozed_until, `the snooze (${first}) never reached the server`);
				const before = (await api(page, 'GET', `/sessions/${id}`)).snoozed_until;

				await mark('swipe the snoozed row right: a new wake time');
				await swipeRow(page, id, 1, expectSnoozeLane);
				await snoozePicker(page).waitFor({ timeout: 10_000 });
				await expectRowInPlace(page, id);
				const second = await pickCustom(page, 10);
				await waitSaved(page, id, (row) => !row.is_active && !!row.snoozed_until && row.snoozed_until !== before,
					`the new wake time (${second}) never replaced ${before}`);
				await waitLane(page, id, 'snoozed');

				await mark('swipe the snoozed row left: Move to Active, as before');
				await swipeRow(page, id, -1);
				await waitLane(page, id, 'active');
				await waitSaved(page, id, (row) => row.is_active && !row.snoozed_until, 'a left swipe on a snoozed row never moved it to Active');
				expect(!(await snoozePicker(page).isVisible()), 'a left swipe opens no picker');
			}
		}, viewports: ['phone'], throttles: ['fast'] },
		...(mobileShell ? [{
			// The swipe home asks the same finger travel on a wide screen as on
			// a phone (#1636): a slow 150px drag leaves the chat, an 80px one
			// does not.
			name: 'native-swipe-home-fixed-travel',
			viewports: ['fold-inner', 'fold-cover'],
			async setup(ctx) {
				await swipeSetup(ctx);
				await openFromSidebar(ctx.page, SEEDED.no_project);
				await waitChatOpen(ctx.page);
			},
			async act({ page, mark, log }) {
				const { width, height } = page.viewportSize();
				log(`screen ${width}px wide`);
				await expectHome(page, false, 'the chat never opened over home');

				await mark('slow 80px drag right on the chat: it stays');
				await dragScreen(page, 40, height / 2, 80);
				await expectHome(page, false, 'an 80px drag left the chat');

				await mark('slow 150px drag right on the chat: home');
				await dragScreen(page, 40, height / 2, 150);
				await expectHome(page, true, `a slow 150px drag did not go home on a ${width}px screen`);
			}
		}] : [])
	],
	allow: [...DEV_INSTANCE_NOISE]
});
