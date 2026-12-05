// Browser Back across the app's own layers: every overlay (the phone-width
// sidebar drawer, Chat controls, Settings, the Rewind confirmation) is one Back step of its own and
// returns to the chat it was opened over, never to the chat before that one.
// `--mobile-shell` runs the phone cases in the built /mobile/ bundle.
import { fakeAiTag, runJourney } from './runner.mjs';
import { SEEDED, chatState, countUserRows, expect, gotoApp, isPhone, openNewChat, openRailPlace, sidebarRow, typeAndSend, uniq, waitChat, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const drawer = (page) => page.getByRole('complementary', { name: 'Chats' });
const settingsNav = (page) => page.getByRole('navigation', { name: 'Settings', exact: true });
const visible = (locator) => locator.filter({ visible: true }).first();

/** Load the app: the web UI, or the phone bundle with `--mobile-shell`. */
async function load(page, status) {
	if (!mobileShell) return gotoApp(page, status);
	await page.goto(new URL('/mobile/', status.urls.preview_listener).href);
	expect(new URL(page.url()).pathname === '/mobile/', 'native evidence uses the real phone bundle');
	await page.locator('[data-ui-state="chat"]').waitFor({ timeout: 90_000 });
}

/** Open the drawer (phone) or make sure the sidebar shows (desktop). */
async function openDrawer(page) {
	if (await drawer(page).isVisible()) return drawer(page);
	await page.getByRole('button', { name: /^(Show sidebar|Chats|Open menu)\b/ }).first().click();
	await drawer(page).waitFor({ timeout: 10_000 });
	return drawer(page);
}

/** Pick a chat from the sidebar or drawer and wait until it is the open chat. */
async function pick(page, title) {
	const row = sidebarRow(await openDrawer(page), title);
	const showSidebar = page.getByRole('button', { name: 'Show sidebar', exact: true });
	// The list can still be loading when the drawer first opens.
	await row.or(showSidebar).filter({ visible: true }).first().waitFor({ timeout: 10_000 });
	if (!(await row.isVisible())) {
		// The icon rail alone (a narrow window): Show sidebar floats the list over the page.
		await showSidebar.click();
		await row.waitFor({ timeout: 10_000 });
	}
	await row.scrollIntoViewIfNeeded();
	const before = (await chatState(page)).session;
	await row.click();
	await page.waitForFunction((b) => {
		const el = document.querySelector('[data-ui-state="chat"]');
		return el?.getAttribute('data-ui-surface') === 'active' && el.getAttribute('data-ui-loading') === 'false'
			&& el.getAttribute('data-ui-session') !== b;
	}, before, { timeout: 30_000 });
	await page.waitForTimeout(600);
	return (await chatState(page)).session;
}

/** Press browser Back and say where it went, for failure messages. */
async function back(page, origin, log, what) {
	await page.goBack();
	await page.waitForTimeout(800);
	const url = new URL(page.url());
	log(`after Back (${what}): ${url.pathname}${url.search} ${JSON.stringify(await chatState(page).catch(() => null))}`);
	expect(url.origin === origin, `Back (${what}) stays in the app (now on ${page.url()})`);
}

const settingsShown = (page) => visible(settingsNav(page)).isVisible().catch(() => false);

/** Open chat A, then chat B, and open Settings over B. */
async function settingsOverChatB(page, mark) {
	await mark('open chat A, then chat B');
	const chatA = await pick(page, SEEDED.no_project);
	const chatB = await pick(page, SEEDED.worktree);
	await mark('open Settings');
	await openDrawer(page);
	await openRailPlace(page, 'Settings');
	await visible(settingsNav(page)).waitFor({ timeout: 10_000 });
	await page.waitForTimeout(400);
	return { chatA, chatB };
}

/** Chat B is on screen with Settings closed, and the next Back returns to chat A. */
async function backReachesChatA(page, origin, log, mark, { chatA, chatB }) {
	await waitChat(page, { surface: 'active', loading: 'false' }, { timeout: 10_000 });
	const now = (await chatState(page)).session;
	expect(now === chatB, `chat B shows (expected ${chatB}, got ${now})`);
	expect(!(await settingsShown(page)), 'with Settings closed');
	await mark('the next Back returns to chat A');
	await back(page, origin, log, 'chat B');
	await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 })
		.catch(async () => { throw new Error(`Back from chat B left ${JSON.stringify(await chatState(page))} on screen instead of chat A: a Back step that changes nothing`); });
}

/** Web UI only: a window that changes size, browser Forward, the narrow icon rail. */
const webCases = mobileShell ? [] : [{
	name: 'forward-reopens-settings',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const chats = await settingsOverChatB(page, mark);
		await mark('Back closes Settings onto chat B');
		await back(page, origin, log, 'Settings');
		await visible(settingsNav(page)).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await settingsShown(page)), 'Back closes Settings');
		await mark('Forward opens Settings again');
		await page.goForward();
		await visible(settingsNav(page)).waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('Forward onto Settings’ entry left Settings closed'); });
		await page.waitForTimeout(400);
		await mark('Back closes it again');
		await back(page, origin, log, 'Settings after Forward');
		await visible(settingsNav(page)).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		await backReachesChatA(page, origin, log, mark, chats);
	}
}, {
	name: 'settings-closed-after-widening',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const chats = await settingsOverChatB(page, mark);
		await mark('open Providers, a page of its own at phone width');
		await visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })).click();
		await visible(page.getByRole('heading', { name: 'Providers', exact: true, level: 1 })).waitFor({ timeout: 10_000 });
		await page.waitForTimeout(400);
		await mark('widen the window to desktop, then go to Chats');
		await page.setViewportSize({ width: 1440, height: 900 });
		await page.waitForTimeout(800);
		await openRailPlace(page, 'Chats');
		await visible(settingsNav(page)).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		await page.waitForTimeout(800);
		await backReachesChatA(page, origin, log, mark, chats);
	}
}, {
	name: 'rail-chats-keeps-the-drawer-entry',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		// The icon rail with the sidebar panel floating over the page.
		await page.setViewportSize({ width: 768, height: 1024 });
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const chats = await settingsOverChatB(page, mark);
		await mark('the rail’s Chats button, with the Settings list open over the page');
		await openRailPlace(page, 'Chats');
		// The rail always shows; the list floating over the page comes with its scrim.
		const floatingList = page.locator('.sidebar-scrim');
		await floatingList.waitFor({ timeout: 5000 });
		await visible(sidebarRow(drawer(page), SEEDED.no_project)).waitFor({ timeout: 5000 });
		await page.waitForTimeout(800);
		await mark('Back closes the chat list and keeps chat B');
		await back(page, origin, log, 'chat list open');
		await floatingList.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await floatingList.isVisible()), 'Back closes the chat list');
		await backReachesChatA(page, origin, log, mark, chats);
	}
}, {
	name: 'forward-onto-the-drawer-while-docked',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('open chat A, then chat B');
		const chatA = await pick(page, SEEDED.no_project);
		const chatB = await pick(page, SEEDED.worktree);
		await mark('open the drawer, then Back closes it');
		await openDrawer(page);
		await page.waitForTimeout(400);
		await back(page, origin, log, 'drawer open');
		await drawer(page).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await drawer(page).isVisible()), 'Back closes the drawer');
		await mark('widen to desktop, where the sidebar docks, then Forward onto the drawer’s entry');
		await page.setViewportSize({ width: 1440, height: 900 });
		await page.waitForTimeout(800);
		await page.goForward();
		await page.waitForTimeout(800);
		await mark('narrow to phone width and open the drawer');
		await page.setViewportSize({ width: 390, height: 844 });
		await page.waitForTimeout(800);
		await openDrawer(page);
		await page.waitForTimeout(400);
		await mark('one Back closes the drawer and keeps chat B');
		await back(page, origin, log, 'drawer open after Forward');
		await drawer(page).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await drawer(page).isVisible()), 'one Back closes the drawer');
		await backReachesChatA(page, origin, log, mark, { chatA, chatB });
	}
}, {
	name: 'drawer-closed-over-a-detail-keeps-it',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('open a chat, open the drawer, then Back closes it');
		await pick(page, SEEDED.worktree);
		await openDrawer(page);
		await page.waitForTimeout(400);
		await back(page, origin, log, 'drawer open');
		await drawer(page).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await drawer(page).isVisible()), 'Back closes the drawer');
		await mark('widen to desktop, where the sidebar docks, then Forward onto the drawer’s entry');
		await page.setViewportSize({ width: 1440, height: 900 });
		await page.waitForTimeout(800);
		await page.goForward();
		await page.waitForTimeout(800);
		await mark('open an agent, then narrow to phone width, where its detail is a page of its own');
		await page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('button', { name: 'Agents', exact: true }).click();
		await page.locator('.page-panel [data-settings-item]').first().click();
		await page.locator('[data-view-shell="Agents"] .st-dwrap').waitFor();
		await page.setViewportSize({ width: 390, height: 844 });
		const detail = page.locator('[data-view-shell="Agents"][data-stacked][data-pane="detail"]');
		await detail.waitFor();
		await page.waitForTimeout(800);
		await mark('"Message all active chats" from Search everything opens the drawer over the detail; close the dialog');
		// The stacked detail has no sidebar button; the dialog lives in the sidebar, so it opens it.
		await page.keyboard.press('Control+Shift+F');
		const search = page.getByRole('dialog', { name: 'Search everything' });
		await search.waitFor({ timeout: 10_000 });
		await search.getByRole('button', { name: /^Message all active chats/ }).first().click();
		const broadcast = page.getByRole('dialog', { name: 'Message all active chats', exact: true });
		await broadcast.waitFor({ timeout: 10_000 });
		await drawer(page).waitFor({ timeout: 10_000 });
		await broadcast.locator('.ui-dialog-title ~ button[aria-label="Close"], button.icon[aria-label="Close"]').first().click();
		await broadcast.waitFor({ state: 'hidden', timeout: 5000 });
		await page.waitForTimeout(400);
		await mark('close the drawer from the scrim');
		log(`drawer open: ${JSON.stringify(await page.evaluate(() => ({ state: history.state, length: history.length })))}`);
		await page.locator('.sidebar-scrim').click({ position: { x: 375, y: 420 } });
		await drawer(page).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		await page.waitForTimeout(800);
		expect(!(await drawer(page).isVisible()), 'the scrim closes the drawer');
		expect(await detail.isVisible(), 'closing the drawer keeps the agent’s detail on screen');
	}
}, {
	// The Rewind confirmation is one Back step of its own, like the other
	// overlays: Back cancels it and stays in the chat, Forward shows it again,
	// and Cancel removes its entry.
	name: 'rewind-dialog-back-keeps-the-chat',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		await openNewChat(ctx);
		const words = `back-${uniq()}`;
		await typeAndSend(ctx.page, `${words} ${fakeAiTag(ctx.variant)}`);
		await waitTurnSettled(ctx.page, { messagesAtLeast: 2, text: `You said: “${words}` });
		ctx.state = { words };
	},
	async act({ page, mark, log, state }) {
		const origin = new URL(page.url()).origin;
		const chat = (await chatState(page)).session;
		const dialog = page.getByRole('dialog', { name: 'Rewind conversation?', exact: true });
		const openRewind = async () => {
			await page.getByTitle('Rewind to before this message', { exact: true }).last().focus();
			await page.keyboard.press('Enter');
			await dialog.waitFor({ timeout: 10_000 });
			await page.waitForTimeout(400);
		};
		await mark('open the Rewind confirmation');
		await openRewind();
		await mark('Back closes it');
		await back(page, origin, log, 'Rewind dialog');
		await dialog.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await dialog.isVisible()), 'Back closes the Rewind dialog');
		const now = (await chatState(page)).session;
		expect(now === chat, `and keeps the chat open (expected ${chat}, got ${now})`);
		expect((await countUserRows(page, state.words)) === 1, 'Back rewound nothing');
		await mark('Forward shows it again');
		await page.goForward();
		await dialog.waitFor({ timeout: 5000 }).catch(() => {});
		expect(await dialog.isVisible(), 'Forward onto its entry shows the Rewind dialog again');
		expect((await chatState(page)).session === chat, 'Forward keeps the chat open');
		await page.waitForTimeout(400);
		await mark('Cancel closes it and takes its entry with it');
		await dialog.getByRole('button', { name: 'Cancel', exact: true }).last().click(); // the backdrop is a Cancel too
		await dialog.waitFor({ state: 'hidden', timeout: 5000 });
		await page.waitForFunction(() => !JSON.stringify(history.state ?? {}).includes('rewindDialog'), null, { timeout: 5000 })
			.catch(() => { throw new Error('Cancel left the Rewind dialog’s history entry behind'); });
		expect((await chatState(page)).session === chat, 'Cancel keeps the chat open');
	}
}];

await runJourney({ name: 'back-navigation', allow: DEV_INSTANCE_NOISE, cases: [...webCases, {
	name: 'drawer-back-keeps-the-chat',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('open chat A, then chat B from the drawer');
		const chatA = await pick(page, SEEDED.no_project);
		const chatB = await pick(page, SEEDED.worktree);
		expect(!(await drawer(page).isVisible()), 'picking a chat closes the drawer');
		await mark('open the drawer over chat B');
		await openDrawer(page);
		await page.waitForTimeout(400);
		await mark('Back closes the drawer');
		await back(page, origin, log, 'drawer open');
		await drawer(page).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await drawer(page).isVisible()), 'Back closes the drawer');
		const now = (await chatState(page)).session;
		expect(now === chatB, `and keeps chat B open (expected ${chatB}, got ${now})`);
		await mark('the next Back returns to chat A');
		await back(page, origin, log, 'chat B');
		await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
		expect(!(await drawer(page).isVisible()), 'with the drawer still closed');
	}
}, {
	name: 'controls-sheet-back-keeps-the-chat',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('open chat A, then chat B');
		const chatA = await pick(page, SEEDED.no_project);
		const chatB = await pick(page, SEEDED.worktree);
		await mark('open Chat controls over chat B');
		const sheet = page.getByRole('dialog', { name: 'Chat controls', exact: true });
		await page.getByRole('button', { name: /^All chat controls/ }).click();
		await sheet.waitFor({ timeout: 10_000 });
		await page.waitForTimeout(400);
		await mark('Back closes Chat controls');
		await back(page, origin, log, 'Chat controls open');
		await sheet.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await sheet.isVisible()), 'Back closes Chat controls');
		const now = (await chatState(page)).session;
		expect(now === chatB, `and keeps chat B open (expected ${chatB}, got ${now})`);
		await mark('the next Back returns to chat A');
		await back(page, origin, log, 'chat B');
		await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
		expect(!(await sheet.isVisible()), 'without reopening Chat controls');
	}
}, {
	name: 'settings-back-returns-to-the-chat',
	viewports: mobileShell ? ['phone'] : undefined,
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log, variant }) {
		const origin = new URL(page.url()).origin;
		await mark('open chat A, then chat B');
		const chatA = await pick(page, SEEDED.no_project);
		const chatB = await pick(page, SEEDED.worktree);
		await mark('open Settings, then Providers');
		await openDrawer(page);
		// The phone app keeps Settings under More.
		await openRailPlace(page, 'Settings');
		await visible(settingsNav(page)).waitFor({ timeout: 10_000 });
		await visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })).click();
		await visible(page.getByRole('heading', { name: 'Providers', exact: true, level: 1 })).waitFor({ timeout: 10_000 });
		await page.waitForTimeout(400);
		if (isPhone(variant)) {
			await mark('Back from Providers shows the Settings index');
			await back(page, origin, log, 'Providers');
			await visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })).waitFor({ timeout: 5000 });
		}
		await mark('Back closes Settings onto chat B');
		await back(page, origin, log, isPhone(variant) ? 'Settings index' : 'Providers');
		await visible(settingsNav(page)).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
		expect(!(await settingsShown(page)), 'Back closes Settings');
		await waitChat(page, { surface: 'active', loading: 'false' }, { timeout: 10_000 });
		const now = (await chatState(page)).session;
		expect(now === chatB, `and shows chat B, the chat Settings was opened from (expected ${chatB}, got ${now})`);
		await mark('the next Back returns to chat A');
		await back(page, origin, log, 'chat B');
		await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
		expect(!(await settingsShown(page)), 'without reopening Settings');
	}
}, {
	// The app opens on New chat. Back from the first chat picked there used to
	// leave the app (the phone app closed); it returns to New chat.
	name: 'first-pick-back-returns-to-new-chat',
	viewports: mobileShell ? ['phone'] : undefined,
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const start = (await chatState(page)).session;
		log(`on load: ${JSON.stringify(await chatState(page))}`);
		expect(!/^s:/.test(start ?? ''), `the app opens on New chat (got ${start})`);
		await mark('pick the first chat');
		const chatA = await pick(page, SEEDED.no_project);
		await mark('Back returns to New chat');
		await back(page, origin, log, 'the first chat');
		await waitChat(page, { session: start, loading: 'false' }, { timeout: 10_000 })
			.catch(async () => { throw new Error(`Back from the first chat left ${JSON.stringify(await chatState(page))} on screen instead of New chat`); });
		await mark('Forward opens the chat again');
		await page.goForward();
		await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
	}
}] });
