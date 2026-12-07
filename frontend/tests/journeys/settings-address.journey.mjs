// Every Settings page has an address of its own: `?settings=<page>`, plus
// `&item=<id>` for an open item. The address bar follows the page on screen, a
// reload reopens that page, and a link to it opens it, with Back closing
// Settings onto the app. `--mobile-shell` runs the phone cases in the built
// /mobile/ bundle.
import { runJourney } from './runner.mjs';
import { CHAT, expect, gotoApp, holdBootLoad, openRailPlace, settleServiceWorker } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const settingsNav = (page) => page.getByRole('navigation', { name: 'Settings', exact: true });
const visible = (locator) => locator.filter({ visible: true }).first();
const heading = (page, name) => visible(page.getByRole('heading', { name, exact: true, level: 1 }));
/** Settings on screen, whatever page it shows (a phone's detail page has no Settings menu). */
const shell = (page, view) => page.locator(view ? `.settings-shell[data-view="${view}"]` : '.settings-shell').first();
const PROVIDER = 'provider:claude';
/** The heading of that provider's own page (an item's page heading, not a list's). */
const providerPage = (page) => visible(page.locator('[data-settings-heading="detail"]').filter({ hasText: /^Claude$/ }));

/**
 * Hold the chat list in every later document, page-side: the built app's
 * service worker makes the request, so page.route would never see it.
 */
const CHAT_LIST = '/api/v1/sessions/cursor';
const holdChatList = (page) => holdBootLoad(page, CHAT_LIST, 60_000, { releaseOnSignal: true });
/** The click landed while boot still waited on the chat list. */
async function expectChatListHeld(page, what) {
	const hold = await page.evaluate(() => {
		const h = window.__journeyBootHold;
		return h ? { started: h.startedAt !== null, released: h.releasedAt !== null } : null;
	});
	expect(!!hold?.started && !hold.released, `${what} landed while the chat list was still held (${JSON.stringify(hold)})`);
}
const releaseChatList = (page) => page.evaluate(() => window.__journeyBootHold?.release?.());

/** The app's own path: the web UI, or the phone bundle with `--mobile-shell`. */
const appPath = () => (mobileShell ? '/mobile/' : '/');

/**
 * Load the app and wait for the chat. With `search` (a Settings address), then
 * open that address as a new document, the way a bookmark or a pasted link
 * loads, and wait for Settings.
 */
async function load(page, status, search = '') {
	const base = mobileShell ? status.urls.preview_listener : status.urls.ui;
	if (mobileShell) {
		await page.goto(new URL(appPath(), base).href);
		await page.locator(CHAT).waitFor({ timeout: 90_000 });
		expect(new URL(page.url()).pathname === '/mobile/', 'native evidence uses the real phone bundle');
	} else {
		await gotoApp(page, status);
	}
	// Cases reload on purpose: start from a settled service worker.
	await settleServiceWorker(page, status);
	if (!search) return;
	await page.goto(new URL(appPath() + search, base).href);
	await shell(page).waitFor({ timeout: 90_000 });
}

/**
 * Reload, as settings-reload does: the new document's first paint ends this
 * step, so the app coming back once it hydrates is the next step's change.
 */
async function reload(page, mark, next) {
	await page.reload({ waitUntil: 'domcontentloaded' });
	await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
	await mark(next);
}

/** What the address bar says about Settings. */
function address(page) {
	const url = new URL(page.url());
	return { path: url.pathname, settings: url.searchParams.get('settings'), item: url.searchParams.get('item') };
}

/**
 * Wait until the address says `want` (null: no Settings address). `anyItem`:
 * only the page is checked (side by side a page may open with an item already
 * beside its list).
 */
async function expectAddress(page, want, what, { anyItem = false } = {}) {
	const ok = await page
		.waitForFunction(([w, any]) => {
			const p = new URLSearchParams(location.search);
			if (w === null) return !p.has('settings') && !p.has('item');
			return p.get('settings') === w.settings && (any || (p.get('item') ?? null) === (w.item ?? null));
		}, [want, anyItem], { timeout: 5000 })
		.then(() => true, () => false);
	const now = address(page);
	expect(ok, `${what}: the address is ${want === null ? 'without a Settings page' : `settings=${want.settings}${want.item ? `&item=${want.item}` : ''}`} (now ${now.path}?settings=${now.settings}&item=${now.item})`);
	expect(now.path === appPath(), `${what}: the path stays ${appPath()} (now ${now.path})`);
}

const settingsShown = (page) => visible(settingsNav(page)).isVisible().catch(() => false);

/**
 * Record the addresses of each document from its first byte: every one the
 * page writes, and the one the address bar holds at each frame (what a reader
 * can see). The flight recorder samples once a frame too, but from later on,
 * and a page named for less than a frame would slip past a sampler alone.
 */
async function recordAddresses(page) {
	await page.addInitScript(() => {
		const writes = [location.search];
		const frames = [location.search];
		// Each frame Settings is on screen under an address with no Settings page.
		const settingsOffAddress = [];
		// Each frame a Settings address showed the chat before Settings first opened.
		const chatBeforeSettings = [];
		let settingsOpened = false;
		Object.defineProperty(window, '__journeyAddresses', { value: { writes, frames, settingsOffAddress, chatBeforeSettings } });
		const note = () => {
			if (writes.at(-1) !== location.search) writes.push(location.search);
		};
		for (const name of ['pushState', 'replaceState']) {
			const native = history[name];
			history[name] = function (...args) {
				const result = native.apply(this, args);
				note();
				return result;
			};
		}
		addEventListener('popstate', note);
		const sample = () => {
			if (frames.at(-1) !== location.search) frames.push(location.search);
			if (!new URLSearchParams(location.search).has('settings') && document.querySelector('.settings-shell')) {
				settingsOffAddress.push(`${Math.round(performance.now())}ms ${location.search || '/'}`);
			}
			if (document.querySelector('.settings-shell')) settingsOpened = true;
			else if (!settingsOpened && new URLSearchParams(location.search).has('settings')
				&& document.querySelector('[data-ui-state="chat"]')) {
				chatBeforeSettings.push(`${Math.round(performance.now())}ms ${location.search}`);
			}
			requestAnimationFrame(sample);
		};
		requestAnimationFrame(sample);
	});
}

/**
 * Since the document loaded, no address written named another Settings page
 * than `want` (`{ settings, item }`), and no frame showed any other address.
 * An address with no Settings page may be written in passing (the entry under
 * a linked Settings page), never shown. `anyItem`: only the page is checked.
 * `from`: the address shown before the action, allowed in the frames until the
 * first frame that leaves it.
 */
async function expectOnlyAddress(page, want, what, { anyItem = false, backSteps = false, from = null } = {}) {
	const { writes, frames } = await page.evaluate(() => window.__journeyAddresses ?? { writes: [], frames: [] });
	const other = (search) => {
		const p = new URLSearchParams(search);
		return p.get('settings') !== want.settings || (!anyItem && (p.get('item') ?? null) !== (want.item ?? null));
	};
	// `backSteps`: a phone link writes the Back steps under the linked item, in
	// order, before the item's own entry: the Settings index, then its page.
	const step = (search) => {
		const p = new URLSearchParams(search);
		return backSteps && !p.has('item') && (p.get('settings') === '' || p.get('settings') === want.settings);
	};
	const wrongPage = writes.filter((search) => new URLSearchParams(search).has('settings') && other(search) && !step(search));
	expect(wrongPage.length === 0, `${what}: no address written names another Settings page (written ${JSON.stringify(writes)})`);
	const left = from === null ? 0 : frames.findIndex((search) => search !== from);
	const shown = (left < 0 ? [] : frames.slice(left)).filter(other);
	expect(shown.length === 0, `${what}: the address bar shows no other address at any frame (shown ${JSON.stringify(frames)})`);
}

/** A Settings link showed no chat (the New Chat screen) before Settings opened over it. */
async function expectNoChatBeforeSettings(page, what) {
	const { chatBeforeSettings = [] } = await page.evaluate(() => window.__journeyAddresses ?? {});
	expect(chatBeforeSettings.length === 0, `${what}: no chat shows before Settings opens (shown at ${JSON.stringify(chatBeforeSettings.slice(0, 5))})`);
}

/** Press browser Back and check it stayed in the app. */
async function back(page, origin, log, what) {
	await page.goBack();
	await page.waitForTimeout(800);
	log(`after Back (${what}): ${page.url()}`);
	expect(new URL(page.url()).origin === origin, `Back (${what}) stays in the app (now on ${page.url()})`);
}

async function openSettings(page) {
	// At phone width the places are in the drawer.
	const rail = visible(page.getByRole('navigation', { name: 'Workspace', exact: true }));
	if (!(await rail.isVisible().catch(() => false))) {
		await page.getByRole('button', { name: /^(Show sidebar|Chats|Open menu)\b/ }).first().click();
		await rail.waitFor({ timeout: 10_000 });
	}
	await openRailPlace(page, 'Settings');
	await visible(settingsNav(page)).waitFor({ timeout: 10_000 });
	await page.waitForTimeout(400);
}

/** `headed: false` when an open item's heading replaces the page's own. */
async function openCategory(page, label, { headed = true } = {}) {
	await visible(settingsNav(page).getByRole('button', { name: label, exact: true })).click();
	if (headed) await heading(page, label).waitFor({ timeout: 10_000 });
	await page.waitForTimeout(400);
}

async function openProvider(page) {
	await page.locator(`[data-settings-item="${PROVIDER}"]:visible`).first().click();
	await page.waitForTimeout(600);
}

/** Back closes Settings onto the chat it was opened over, without a Settings address and still in the app. */
async function backClosesSettings(page, origin, log, what) {
	await back(page, origin, log, what);
	await visible(settingsNav(page)).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
	expect(!(await settingsShown(page)), `Back (${what}) closes Settings`);
	await page.locator(CHAT).waitFor({ timeout: 10_000 })
		.catch(() => { throw new Error(`Back (${what}) closed Settings onto no chat`); });
	await expectAddress(page, null, 'Settings closed');
}

const desktopCases = mobileShell ? [] : [{
	name: 'address-follows-the-page',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('open Settings, then Providers and a provider');
		await openSettings(page);
		await openCategory(page, 'Providers');
		await expectAddress(page, { settings: 'providers' }, 'Providers', { anyItem: true });
		await openProvider(page);
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'a provider open');
		await mark('another page');
		await openCategory(page, 'General');
		await expectAddress(page, { settings: 'general' }, 'General');
		await mark('back to Providers, where the provider is still open');
		await openCategory(page, 'Providers', { headed: false });
		await providerPage(page).waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('the provider did not stay open beside the Providers list'); });
		// A copied link must open what is on screen, the provider included.
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'back on Providers');
		await mark('General again');
		await openCategory(page, 'General');
		await expectAddress(page, { settings: 'general' }, 'General');
		await mark('reload');
		await reload(page, mark, 'the reloaded app reopens that page');
		await heading(page, 'General').waitFor({ timeout: 30_000 });
		await expectAddress(page, { settings: 'general' }, 'after a reload');
		await mark('Back closes Settings onto the app');
		await backClosesSettings(page, origin, log, 'reloaded Settings');
	}
}, {
	name: 'link-opens-the-page',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await recordAddresses(page);
		await load(page, status, `?settings=providers&item=${encodeURIComponent(PROVIDER)}`);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('the link opened Settings on that provider');
		await providerPage(page).waitFor({ timeout: 10_000 })
			.catch(() => { throw new Error(`the link did not open ${PROVIDER}'s own page`); });
		const current = await visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })).getAttribute('aria-current');
		expect(!!current && current !== 'false', `the Settings menu marks Providers as the page (aria-current=${current})`);
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'the link');
		await expectOnlyAddress(page, { settings: 'providers', item: PROVIDER }, 'the link');
		await expectNoChatBeforeSettings(page, 'the link');
		await mark('Back closes Settings onto the app');
		await backClosesSettings(page, origin, log, 'linked Settings');
	}
}, {
	name: 'back-to-chats-while-loading',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await load(page, status, '?settings=general');
	},
	async act({ page, mark }) {
		// Hold the chat list so the reloaded app is still loading when the reader leaves.
		await holdChatList(page);
		await mark('reload onto Settings');
		await reload(page, mark, 'Back to chats before the loads finish');
		await visible(page.getByRole('button', { name: 'Back to chats', exact: true })).click({ timeout: 30_000 });
		await page.locator(CHAT).waitFor({ timeout: 10_000 })
			.catch(() => { throw new Error('Back to chats while the app loaded left no chat on screen'); });
		await expectChatListHeld(page, 'Back to chats');
		await mark('the loads finish: Settings stays closed');
		await releaseChatList(page);
		await page.waitForTimeout(1500);
		expect(!(await settingsShown(page)), 'the finished loads did not reopen Settings over Back to chats');
		await page.locator(CHAT).waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('the chat left the screen once the loads finished'); });
		await expectAddress(page, null, 'Back to chats while loading');
	}
}, {
	name: 'rail-chats-while-loading',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		// The app is left on a chat, so the rail's Chats is already the place.
		await load(page, status);
	},
	async act({ page, mark }) {
		await holdChatList(page);
		await mark('open a Settings link while the chat list loads');
		await page.goto(new URL(appPath() + '?settings=general', page.url()).href, { waitUntil: 'domcontentloaded' });
		await visible(page.getByRole('navigation', { name: 'Workspace', exact: true })
			.getByRole('button', { name: 'Chats', exact: true })).click({ timeout: 30_000 });
		await page.locator(CHAT).waitFor({ timeout: 10_000 })
			.catch(() => { throw new Error("the rail's Chats while the app loaded left no chat on screen"); });
		await expectChatListHeld(page, "the rail's Chats");
		await mark('the loads finish: Settings never opens');
		await releaseChatList(page);
		await page.waitForTimeout(1500);
		expect(!(await settingsShown(page)), "the finished loads did not open Settings over the rail's Chats");
		await page.locator(CHAT).waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('the chat left the screen once the loads finished'); });
		await expectAddress(page, null, "the rail's Chats while loading");
	}
}];

await runJourney({ name: 'settings-address', allow: DEV_INSTANCE_NOISE, cases: [...desktopCases, {
	name: 'phone-pages-have-addresses',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await recordAddresses(page);
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('open Settings: its index');
		await openSettings(page);
		await expectAddress(page, { settings: '' }, 'the Settings index');
		await mark('Providers, then a provider');
		await openCategory(page, 'Providers');
		await expectAddress(page, { settings: 'providers' }, 'Providers');
		await openProvider(page);
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'a provider open');
		await mark('reload');
		await reload(page, mark, 'the reloaded app reopens the provider and keeps its Back steps');
		await providerPage(page).waitFor({ timeout: 30_000 })
			.catch(() => { throw new Error('the reload did not reopen the provider'); });
		expect(await shell(page, 'detail').count() === 1, 'the reload stays on the provider’s page');
		await page.waitForTimeout(800);
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'after a reload');
		await expectOnlyAddress(page, { settings: 'providers', item: PROVIDER }, 'the reload');
		await back(page, origin, log, 'the provider');
		await heading(page, 'Providers').waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('Back from the reloaded provider did not show the Providers list'); });
		await expectAddress(page, { settings: 'providers' }, 'Back to Providers');
		await back(page, origin, log, 'Providers');
		await visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })).waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('Back from Providers did not show the Settings index'); });
		await expectAddress(page, { settings: '' }, 'Back to the index');
		await backClosesSettings(page, origin, log, 'the Settings index');
	}
}, {
	name: 'phone-link-builds-its-back-steps',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await recordAddresses(page);
		await load(page, status, `?settings=providers&item=${encodeURIComponent(PROVIDER)}`);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('the link opened the provider');
		await providerPage(page).waitFor({ timeout: 10_000 })
			.catch(() => { throw new Error(`the link did not open ${PROVIDER}'s own page`); });
		await page.waitForTimeout(800);
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'the link');
		await expectOnlyAddress(page, { settings: 'providers', item: PROVIDER }, 'the link', { backSteps: true });
		await expectNoChatBeforeSettings(page, 'the link');
		await mark('Back steps up through Providers and the index, then closes Settings');
		await back(page, origin, log, 'the provider');
		await heading(page, 'Providers').waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('Back from the linked provider did not show the Providers list'); });
		await expectAddress(page, { settings: 'providers' }, 'Back to Providers');
		await back(page, origin, log, 'Providers');
		await expectAddress(page, { settings: '' }, 'Back to the index');
		await backClosesSettings(page, origin, log, 'the Settings index');
	}
}] });
