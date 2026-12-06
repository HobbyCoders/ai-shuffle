// Browser Back across the app's own layers: every overlay (the phone-width
// sidebar drawer, a composer sheet, Settings, the Rewind confirmation) is one Back step of its own and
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
