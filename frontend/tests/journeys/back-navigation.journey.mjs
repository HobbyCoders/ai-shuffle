// Browser Back across the app's own layers: every overlay (the phone-width
// sidebar drawer, a composer sheet, Settings, the Rewind confirmation) is one Back step of its own and
// returns to the chat it was opened over, never to the chat before that one.
// `--mobile-shell` runs the phone cases in the built /mobile/ bundle, where the
// chat list is the home screen and the lowest step: every chat, page, dialog,
// menu and panel is a step over it, Back closes the top-most thing, and only
// Back on home leaves the app.
import { fakeAiTag, runJourney } from './runner.mjs';
import { SEEDED, chatState, countUserRows, expect, gotoApp, isPhone, openNewChat, openRailPlace, seededChatId, settleServiceWorker, showSidebar, sidebarRow, startPhoneChat, typeAndSend, uniq, waitApp, waitChat, waitTurnSettled } from './lib/app.mjs';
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
	await waitApp(page);
}

/** Open the drawer (phone width), go home (phone app) or make sure the sidebar shows (desktop). */
async function openDrawer(page) {
	if (await drawer(page).isVisible()) return drawer(page);
	return showSidebar(page);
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

/** Web UI only: a window that changes size, browser Forward, the narrow icon rail. */
const webCases = mobileShell ? [] : [ {
	// The Rewind confirmation is one Back step of its own, like the other
	// overlays: Back cancels it and stays in the chat, Forward shows it again,
	// and Cancel removes its entry.
	name: 'rewind-dialog-back-keeps-the-chat',
	viewports: ['desktop'],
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

/** The phone app's pages, as its menu names them. */
const PHONE_PAGES = ['Agents', 'Projects', 'Files', 'Notes', 'Pull requests', 'Automations', 'Stats', 'Docs'];

/** What the phone app shows: `home`, the open page's name, or the open chat's id. */
const phoneShows = (page) => page.evaluate(() => {
	if (!document.querySelector('.home-layer').inert) return 'home';
	const title = document.querySelector('.topbar-mobile .tb-title')?.textContent?.trim();
	return title || document.querySelector('[data-ui-state="chat"]')?.getAttribute('data-ui-session') || 'nothing';
});

async function expectPhoneShows(page, want, what) {
	let now = await phoneShows(page);
	for (let attempt = 0; attempt < 50 && now !== want; attempt++) {
		await page.waitForTimeout(100);
		now = await phoneShows(page);
	}
	expect(now === want, `${what} shows ${want} (got ${now})`);
}

async function openPhonePage(page, label) {
	await openRailPlace(page, label);
	await expectPhoneShows(page, label, 'the menu');
	await page.waitForTimeout(400);
}

/** Back must land on `want`: home, a page's name or a chat's id. */
async function backTo(page, origin, log, what, want) {
	await back(page, origin, log, what);
	await expectPhoneShows(page, want, `Back (${what})`);
}

/** Open one thing over a page of the phone app; Back must close it alone, and the next Back leave the page. */
const overPage = (label, what, trigger, layer) => ({
	name: `phone-${what.replace(/^the /, '').replaceAll(' ', '-').toLowerCase()}-back-keeps-the-page`,
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark(`open ${label}`);
		await openPhonePage(page, label);
		await mark(`open ${what}`);
		await visible(page.getByRole('button', { name: trigger })).click();
		await visible(layer(page)).waitFor({ timeout: 10_000 });
		await page.waitForTimeout(500);
		await mark(`Back closes ${what}`);
		await back(page, origin, log, what);
		expect(!(await visible(layer(page)).isVisible()), `Back closes ${what}`);
		await expectPhoneShows(page, label, 'the page under it');
		await mark('the next Back returns home');
		await backTo(page, origin, log, label, 'home');
	}
});

/** The Pull requests page asks for the inbox, which needs a sign-in the dev instance does not have. */
const NO_GITHUB = { kind: 'failed_requests', status: 401, url: /\/github\/inbox(\?|$)/, reason: 'the dev instance has no GitHub sign-in' };

/** Phone app only. */
const phoneCases = !mobileShell ? [] : [{
	// Each of these closed the app: a page opened from the menu added no entry.
	name: 'phone-pages-back-returns-home',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		for (const label of PHONE_PAGES) {
			await mark(`open ${label}`);
			await openPhonePage(page, label);
			await mark(`Back from ${label}`);
			await backTo(page, origin, log, label, 'home');
		}
	}
}, {
	name: 'phone-pages-back-one-at-a-time',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
		// The case reloads on purpose: start from a settled service worker.
		await settleServiceWorker(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		for (const label of ['Agents', 'Projects', 'Files']) {
			await mark(`open ${label}`);
			await openPhonePage(page, label);
		}
		for (const [left, shown] of [['Files', 'Projects'], ['Projects', 'Agents']]) {
			await mark(`Back from ${left} shows ${shown}`);
			await backTo(page, origin, log, left, shown);
		}
		await mark('reload Agents');
		// The new document's first paint ends the reload's step (as in settings-address).
		await page.reload({ waitUntil: 'domcontentloaded' });
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('the reloaded app shows Agents again');
		await page.locator('.topbar-mobile').waitFor({ timeout: 90_000 });
		await page.waitForTimeout(2500);
		await expectPhoneShows(page, 'Agents', 'the reload');
		await mark('Back from Agents');
		await backTo(page, origin, log, 'Agents, reloaded', 'home');
	}
},
	overPage('Projects', 'New project', /^(New|Add) project/, (page) => page.getByRole('dialog', { name: 'New project' })),
	overPage('Agents', 'New agent', /^New agent/, (page) => page.getByRole('dialog', { name: 'New agent' })),
	overPage('Pull requests', 'the filters', /^Filter pull requests/, (page) => page.getByRole('dialog', { name: 'Filter pull requests' }).or(page.getByRole('menu', { name: 'Filter pull requests' }))),
	overPage('Files', 'the worker menu', /^Worker: /, (page) => page.getByRole('dialog', { name: 'Show files from' }).or(page.getByRole('menu', { name: 'Show files from' })).or(page.getByRole('listbox', { name: 'Show files from' }))),
{
	name: 'phone-browser-panel-back-keeps-the-chat',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const chatB = await pick(page, SEEDED.worktree);
		const panel = page.getByRole('complementary', { name: 'Session side panel' });
		await mark('open the browser panel over chat B');
		await visible(page.getByRole('button', { name: 'Toggle live browser view', exact: true })).click();
		await visible(panel).waitFor({ timeout: 10_000 });
		await page.waitForTimeout(500);
		await mark('Back closes the panel');
		await back(page, origin, log, 'the browser panel');
		expect(!(await visible(panel).isVisible()), 'Back closes the browser panel');
		await waitChat(page, { session: chatB, loading: 'false' }, { timeout: 10_000 });
		await mark('the next Back returns home');
		await backTo(page, origin, log, 'chat B', 'home');
	}
}, {
	name: 'phone-workspace-folders-back-one-step',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const chatB = await pick(page, SEEDED.worktree);
		const setup = page.getByRole('dialog', { name: 'Setup', exact: true });
		const folders = page.getByRole('dialog', { name: 'Workspace folders', exact: true });
		const openFolders = async () => {
			await page.getByRole('button', { name: /^Setup: / }).click();
			await setup.getByRole('button', { name: 'More', exact: true }).click();
			await visible(setup.getByRole('button', { name: /^Workspace folders/ })).click();
			await folders.waitFor({ timeout: 5000 });
			await page.waitForTimeout(500);
		};
		await mark('open Workspace folders in Setup over chat B');
		await openFolders();
		await mark('Back closes the list and keeps Setup');
		await back(page, origin, log, 'Workspace folders');
		expect(!(await folders.isVisible()), 'Back closes Workspace folders');
		expect(await setup.isVisible(), 'Back keeps Setup open');
		await mark('the next Back closes More, then Setup');
		await back(page, origin, log, 'More');
		expect(await setup.getByRole('button', { name: 'More', exact: true }).isVisible(), 'Back closes More and keeps Setup');
		await back(page, origin, log, 'Setup');
		await setup.waitFor({ state: 'hidden', timeout: 5000 });
		await waitChat(page, { session: chatB, loading: 'false' }, { timeout: 10_000 });
		await mark('a tap outside closes both and leaves no Back step');
		await openFolders();
		// Setup with More open reaches almost to the top: tap the strip above it.
		await page.touchscreen.tap(195, Math.round((await setup.boundingBox()).y / 2));
		await setup.waitFor({ state: 'hidden', timeout: 5000 });
		await page.waitForTimeout(500);
		await backTo(page, origin, log, 'chat B', 'home');
	}
}, {
	name: 'phone-title-sheet-back-one-step',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		const chat = await pick(page, SEEDED.no_project);
		const sheet = page.getByRole('dialog', { name: 'Chat actions', exact: true });
		const field = page.getByRole('textbox', { name: 'Rename chat', exact: true });
		await mark('rename from the title sheet');
		await page.getByRole('button', { name: /^Chat actions: / }).click();
		await sheet.getByRole('button', { name: 'Rename chat', exact: true }).click();
		await field.waitFor({ timeout: 5000 });
		await page.waitForTimeout(400);
		await mark('Back leaves the field');
		await back(page, origin, log, 'the rename field');
		expect(!(await field.isVisible()) && (await sheet.isVisible()), 'Back leaves the rename field and keeps the sheet');
		await mark('the next Back closes the sheet');
		await back(page, origin, log, 'the title sheet');
		expect(!(await sheet.isVisible()), 'the next Back closes the sheet');
		expect((await chatState(page)).session === chat, 'and keeps the chat open');
	}
}, {
	// The fork opened with no entry of its own, so Back skipped the chat forked.
	name: 'phone-fork-back-returns-to-the-forked-chat',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup(ctx) {
		await load(ctx.page, ctx.status);
		await startPhoneChat(ctx.page);
		// Only a chat that has run a turn can be forked.
		const words = `fork-${uniq()}`;
		await typeAndSend(ctx.page, `${words} ${fakeAiTag(ctx.variant)}`);
		await waitTurnSettled(ctx.page, { messagesAtLeast: 2, text: `You said: “${words}` });
		ctx.state = { words };
	},
	async act({ page, mark, log, state }) {
		const origin = new URL(page.url()).origin;
		const chatB = (await chatState(page)).session;
		await mark('fork chat B');
		await page.getByRole('button', { name: /^Chat actions: / }).click();
		await visible(page.getByRole('button', { name: 'Fork chat', exact: true })).click();
		await page.waitForFunction((b) => {
			const now = document.querySelector('[data-ui-state="chat"]')?.getAttribute('data-ui-session');
			return now?.startsWith('s:') && now !== b;
		}, chatB, { timeout: 30_000 });
		await page.waitForTimeout(800);
		await mark('Back returns to chat B');
		await backTo(page, origin, log, 'the fork', chatB);
		await mark('the next Back returns home');
		await backTo(page, origin, log, 'chat B', 'home');
	}
}, {
	name: 'phone-home-is-under-every-chat',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log, status }) {
		const origin = new URL(page.url()).origin;
		await expectPhoneShows(page, 'home', 'opening the app');
		await mark('"Ask anything" is a new chat, ready to type in');
		await startPhoneChat(page);
		const field = page.getByRole('textbox', { name: 'Message' });
		expect(await field.evaluate((el) => el.contains(document.activeElement)), 'the field of the new chat has the keyboard');
		await mark('Back returns home');
		await backTo(page, origin, log, 'the new chat', 'home');
		await mark('a chat, home by its own Back, then another chat');
		await pick(page, SEEDED.no_project);
		const chatB = await pick(page, SEEDED.worktree);
		await mark('Back is home, not the first chat');
		await backTo(page, origin, log, 'chat B', 'home');
		await mark('a link opens its chat');
		await page.goto(new URL(`/mobile/?session=${encodeURIComponent(seededChatId(status, 'no_project'))}`, origin).href);
		await waitApp(page);
		const linked = await phoneShows(page);
		expect(linked !== 'home' && linked !== chatB, `the link shows its chat (got ${linked})`);
		await mark('and Back from it is home');
		await backTo(page, origin, log, 'the linked chat', 'home');
	}
}];

await runJourney({ name: 'back-navigation', allow: [...DEV_INSTANCE_NOISE, NO_GITHUB], cases: [...webCases, ...(mobileShell ? [] : [{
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
}]), {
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
		if (mobileShell) {
			await mark('Back closes Settings onto home, where its menu is');
			await backTo(page, origin, log, 'Settings index', 'home');
			return;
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
	// The app opens on New chat (the phone app: home). Back from the first chat
	// picked there used to leave the app; it returns to where it was picked.
	name: 'first-pick-back-returns-to-the-start',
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
		await mark(`Back returns to ${mobileShell ? 'home' : 'New chat'}`);
		await back(page, origin, log, 'the first chat');
		if (mobileShell) await expectPhoneShows(page, 'home', 'Back');
		else await waitChat(page, { session: start, loading: 'false' }, { timeout: 10_000 })
			.catch(async () => { throw new Error(`Back from the first chat left ${JSON.stringify(await chatState(page))} on screen instead of New chat`); });
		await mark('Forward opens the chat again');
		await page.goForward();
		await waitChat(page, { session: chatA, loading: 'false' }, { timeout: 10_000 });
		if (mobileShell) await expectPhoneShows(page, chatA, 'Forward');
	}
}, ...phoneCases] });
