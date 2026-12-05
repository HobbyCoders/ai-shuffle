// Every Settings page has an address of its own: `?settings=<page>`, plus
// `&item=<id>` for an open item. The address bar follows the page on screen, a
// reload reopens that page, and a link to it opens it, with Back closing
// Settings onto the app. `--mobile-shell` runs the phone cases in the built
// /mobile/ bundle.
import { runJourney } from './runner.mjs';
import { CHAT, SEEDED, chatState, expect, gotoApp, openRailPlace, settleServiceWorker, sidebarRow, waitChat } from './lib/app.mjs';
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

/**
 * Back or Forward onto an entry of another document, as `reload` does: once
 * the address is `reached`, the new document's first paint ends this step.
 */
async function intoAnotherDocument(page, mark, next, reached, failure) {
	await page.waitForURL(reached, { waitUntil: 'domcontentloaded', timeout: 30_000 })
		.catch(() => { throw new Error(failure); });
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
		Object.defineProperty(window, '__journeyAddresses', { value: { writes, frames, settingsOffAddress } });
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
			requestAnimationFrame(sample);
		};
		requestAnimationFrame(sample);
	});
}

/** Start the record over from the address shown now (before an action in the same document). */
async function restartRecording(page) {
	await page.evaluate(() => {
		const { writes, frames, settingsOffAddress } = window.__journeyAddresses;
		writes.splice(0, writes.length, location.search);
		frames.splice(0, frames.length, location.search);
		settingsOffAddress.length = 0;
	});
}

/**
 * Leave Settings on a provider in this tab, then open `search` as a new
 * document in the same tab (a link or bookmark), and wait for its page.
 */
async function linkOverAProvider(page, status, search, title) {
	await recordAddresses(page);
	await load(page, status);
	await openSettings(page);
	await openCategory(page, 'Providers');
	await openProvider(page);
	await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'a provider open');
	await page.goto(new URL(appPath() + search, page.url()).href);
	// No title: the link is the index, whose list of pages shows Providers.
	await (title ? heading(page, title) : visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })))
		.waitFor({ timeout: 30_000 });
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

/**
 * Settings open on Providers, then a reload: the reloaded document shows
 * Providers and its address never names another page, not even for a frame.
 * `width`: the window width (768 puts the sidebar over the page).
 */
function reloadCase(name, width) {
	return {
		name,
		viewports: ['desktop'],
		throttles: ['fast', 'slow'],
		async setup({ page, status }) {
			if (width) await page.setViewportSize({ width, height: 900 });
			await recordAddresses(page);
			await load(page, status);
		},
		async act({ page, mark, log }) {
			const origin = new URL(page.url()).origin;
			await mark('open Settings on Providers');
			await openSettings(page);
			await openCategory(page, 'Providers');
			await expectAddress(page, { settings: 'providers' }, 'Providers', { anyItem: true });
			await mark('reload');
			await reload(page, mark, 'the reloaded app reopens Providers');
			// At 768 the Settings menu is in the closed overlay sidebar: judge by the page.
			await heading(page, 'Providers').waitFor({ timeout: 30_000 });
			await page.waitForTimeout(1000);
			await expectAddress(page, { settings: 'providers' }, 'after a reload', { anyItem: true });
			await expectOnlyAddress(page, { settings: 'providers' }, 'the reload', { anyItem: true });
			await mark('Back closes Settings onto the app');
			await backClosesSettings(page, origin, log, 'reloaded Settings');
		}
	};
}

/**
 * Settings open on a page, a reload, and Back before the reloaded app has
 * finished starting: Back closes Settings and the app does not open it again
 * from the address it loaded on.
 */
function backDuringBootCase(name, width) {
	return {
		name,
		viewports: ['desktop'],
		throttles: ['fast', 'slow'],
		async setup({ page, status }) {
			if (width) await page.setViewportSize({ width, height: 900 });
			await recordAddresses(page);
			await load(page, status);
		},
		async act({ page, mark }) {
			await mark('open Settings on Providers');
			await openSettings(page);
			await openCategory(page, 'Providers');
			await expectAddress(page, { settings: 'providers' }, 'Providers', { anyItem: true });
			await mark('reload, then Back at once');
			await page.reload({ waitUntil: 'domcontentloaded' });
			await page.goBack({ waitUntil: 'commit' });
			await mark('the app finishes starting on the entry Back reached');
			await page.locator(CHAT).waitFor({ timeout: 30_000 })
				.catch(() => { throw new Error('Back during the reload left no chat on screen'); });
			// Long enough for the boot to finish and act on the address it loaded on.
			await page.waitForTimeout(2500);
			expect(!(await shell(page).isVisible().catch(() => false)), 'Settings stays closed after Back during the reload');
			const { settingsOffAddress } = await page.evaluate(() => window.__journeyAddresses);
			expect(settingsOffAddress.length === 0, `Settings never shows under the address Back reached (frames ${JSON.stringify(settingsOffAddress.slice(0, 5))}, ${settingsOffAddress.length} in all)`);
			await expectAddress(page, null, 'after Back during the reload');
		}
	};
}

const desktopCases = mobileShell ? [] : [reloadCase('reload-keeps-providers'), reloadCase('reload-keeps-providers-medium-width', 768),
	backDuringBootCase('back-while-the-reload-starts'), backDuringBootCase('back-while-the-reload-starts-medium-width', 768), {
	// Settings opened in another tab is the app's last saved view. A reload of
	// this tab, on its chat's entry, keeps that chat: Settings does not open
	// and no new chat starts in its place.
	name: 'reload-keeps-the-chat-under-another-tabs-settings',
	viewports: ['desktop'],
	throttles: ['fast', 'slow'],
	async setup({ page, status }) {
		await load(page, status);
		const row = sidebarRow(page.getByRole('complementary', { name: 'Chats', exact: true }), SEEDED.no_project);
		await row.waitFor({ timeout: 10_000 });
		await row.click();
		await waitChat(page, { surface: 'active', loading: 'false', session: /^s:/ }, { timeout: 30_000 });
		const other = await page.context().newPage();
		await load(other, status);
		await openSettings(other);
		await other.waitForFunction(() => JSON.parse(localStorage.getItem('ai-shuffle-layout') ?? '{}').activeView?.type === 'settings', null, { timeout: 10_000 });
		await other.close();
	},
	async act({ page, mark, log }) {
		const chat = (await chatState(page)).session;
		await mark('reload');
		await reload(page, mark, 'the same chat comes back');
		await waitChat(page, { session: chat, surface: 'active', loading: 'false' }, { timeout: 30_000 })
			.catch(async () => { throw new Error(`the reload showed ${JSON.stringify(await chatState(page))} instead of chat ${chat}`); });
		await page.waitForTimeout(1500);
		log(`after the reload: ${JSON.stringify(await chatState(page))}`);
		expect((await chatState(page)).session === chat, 'the chat stays open after the boot settles');
		expect(!(await shell(page).isVisible().catch(() => false)), 'Settings stays closed');
		await expectAddress(page, null, 'after the reload');
	}
}, {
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
		await mark('Back closes Settings onto the app');
		await backClosesSettings(page, origin, log, 'linked Settings');
	}
}, {
	// A link names exactly what shows: a page without an item opens its list,
	// though an item of that page was open in this tab before.
	name: 'list-link-opens-the-list',
	viewports: ['desktop'],
	throttles: ['fast', 'slow'],
	async setup({ page, status }) {
		await linkOverAProvider(page, status, '?settings=providers', 'Providers');
	},
	async act({ page, mark }) {
		await mark('the list link opened the Providers list');
		await page.waitForTimeout(1000);
		expect(!(await providerPage(page).isVisible().catch(() => false)), 'the list link does not reopen the provider last open');
		await expectAddress(page, { settings: 'providers' }, 'the list link');
		await expectOnlyAddress(page, { settings: 'providers' }, 'the list link');
	}
}, {
	// A Spotlight Settings hit opens Settings at that page; its entry names it
	// from the first write, before the Settings page has loaded.
	name: 'search-hit-opens-its-page',
	viewports: ['desktop'],
	throttles: ['fast', 'slow'],
	async setup({ page, status }) {
		await recordAddresses(page);
		await load(page, status);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('search for a Voice setting');
		const chats = page.getByRole('complementary', { name: 'Chats', exact: true });
		if (!await chats.isVisible()) await page.getByRole('button', { name: /^Chats(?: \(|$)|Show sidebar/ }).first().click();
		await chats.getByRole('button', { name: /^Search\b/ }).click();
		const search = page.getByRole('textbox', { name: 'Search everything', exact: true });
		await search.waitFor({ timeout: 10_000 });
		await search.fill('Voice');
		const hits = page.getByRole('dialog', { name: 'Search everything' }).getByRole('region', { name: 'Settings', exact: true }).getByRole('button');
		await hits.first().waitFor({ timeout: 8000 });
		log(`first Settings hit: ${(await hits.first().innerText()).replace(/\s+/g, ' ').trim()}`);
		await mark('pick the first Settings hit');
		await restartRecording(page);
		await hits.first().click();
		await shell(page).waitFor({ timeout: 10_000 });
		await page.waitForTimeout(1000);
		await expectAddress(page, { settings: 'voice' }, 'the search hit', { anyItem: true });
		await expectOnlyAddress(page, { settings: 'voice' }, 'the search hit', { anyItem: true, from: '' });
		await mark('Back closes Settings onto the app');
		await backClosesSettings(page, origin, log, 'Settings opened from search');
	}
}, backAcrossALink('back-across-a-page-link', '?settings=general', 'General', 2, 'desktop')];

await runJourney({ name: 'settings-address', allow: DEV_INSTANCE_NOISE, cases: [...desktopCases, {
	name: 'phone-pages-have-addresses',
	viewports: ['phone'],
	throttles: ['fast', 'slow'],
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
		await mark('Back steps up through Providers and the index, then closes Settings');
		await back(page, origin, log, 'the provider');
		await heading(page, 'Providers').waitFor({ timeout: 5000 })
			.catch(() => { throw new Error('Back from the linked provider did not show the Providers list'); });
		await expectAddress(page, { settings: 'providers' }, 'Back to Providers');
		await back(page, origin, log, 'Providers');
		await expectAddress(page, { settings: '' }, 'Back to the index');
		await backClosesSettings(page, origin, log, 'the Settings index');
	}
}, {
	// A link opened in a tab that left Settings on a provider: the link's page
	// opens with its own Back steps, and none of the saved stack is written
	// onto the new document's history.
	name: 'phone-link-over-a-saved-stack',
	viewports: ['phone'],
	throttles: ['fast', 'slow'],
	async setup({ page, status }) {
		await linkOverAProvider(page, status, '?settings=general', 'General');
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('the link opened General');
		await page.waitForTimeout(1000);
		await expectAddress(page, { settings: 'general' }, 'the link');
		await expectOnlyAddress(page, { settings: 'general' }, 'the link', { backSteps: true });
		await mark('Back steps to the index, then closes Settings');
		await back(page, origin, log, 'General');
		await expectAddress(page, { settings: '' }, 'Back to the index');
		await backClosesSettings(page, origin, log, 'the Settings index');
	}
}, {
	// The index's own link (a bookmark of the phone index) in a tab that left
	// Settings on a provider: the index opens, not the remembered provider.
	name: 'phone-index-link-over-a-saved-stack',
	viewports: ['phone'],
	throttles: ['fast', 'slow'],
	async setup({ page, status }) {
		await linkOverAProvider(page, status, '?settings=', null);
	},
	async act({ page, mark, log }) {
		const origin = new URL(page.url()).origin;
		await mark('the link opened the index');
		await page.waitForTimeout(1000);
		expect(await providerPage(page).count() === 0, 'the index link does not reopen the provider');
		expect(await shell(page, 'detail').count() === 0, 'the index link opens no detail page');
		await expectAddress(page, { settings: '' }, 'the index link');
		await expectOnlyAddress(page, { settings: '' }, 'the index link');
		await mark('Back closes Settings in one step');
		await backClosesSettings(page, origin, log, 'the Settings index');
	}
}, backAcrossALink('phone-back-across-the-index-link', '?settings=', null, 2),
backAcrossALink('phone-back-across-a-page-link', '?settings=general', 'General', 3), {
	// A provider's link at phone width pushes the Providers list and the
	// provider together, then a link loads in the same tab. Going back straight
	// to the list's entry in the earlier document shows the list there and
	// rewrites no entry, so Forward still reaches the provider, then the link.
	name: 'phone-back-across-a-link-to-the-list',
	viewports: ['phone'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await recordAddresses(page);
		await load(page, status, `?settings=providers&item=${encodeURIComponent(PROVIDER)}`);
		await providerPage(page).waitFor({ timeout: 10_000 });
		await page.waitForTimeout(800);
		await page.goto(new URL(appPath() + '?settings=', page.url()).href);
		await visible(settingsNav(page).getByRole('button', { name: 'Providers', exact: true })).waitFor({ timeout: 30_000 });
	},
	async act({ page, mark }) {
		const entries = await page.evaluate(() => history.length);
		await mark('back to the Providers list in the earlier document');
		// Back past the index link's two entries (its chat, Settings over it)
		// and the provider's lands on the list's.
		await page.evaluate(() => history.go(-3));
		await intoAnotherDocument(page, mark, 'the earlier document shows the list',
			(url) => url.searchParams.get('settings') === 'providers' && !url.searchParams.has('item'),
			'going back 3 entries did not reach the Providers list’s entry');
		await heading(page, 'Providers').waitFor({ timeout: 30_000 })
			.catch(() => { throw new Error('Back to the list’s entry did not show the Providers list'); });
		await page.waitForTimeout(800);
		expect(await providerPage(page).count() === 0, 'Back to the list does not reopen the provider');
		await expectAddress(page, { settings: 'providers' }, 'Back to the list');
		await expectOnlyAddress(page, { settings: 'providers' }, 'Back to the list');
		expect(await page.evaluate(() => history.length) === entries, 'Back to the list adds or drops no history entry');
		await mark('Forward reaches the provider, then the link');
		await page.evaluate(() => history.forward());
		await page.waitForURL((url) => url.searchParams.has('item'), { timeout: 30_000 })
			.catch(() => { throw new Error('Forward from the list did not reach the provider’s entry'); });
		await providerPage(page).waitFor({ timeout: 30_000 })
			.catch(() => { throw new Error('Forward to the provider’s entry did not show the provider'); });
		await page.waitForTimeout(800);
		await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'Forward to the provider');
		await page.evaluate(() => history.go(2));
		await intoAnotherDocument(page, mark, 'the link’s document loads',
			(url) => url.searchParams.get('settings') === '',
			'Forward from the provider did not reach the index link’s entry');
		await visible(settingsNav(page)).waitFor({ timeout: 30_000 });
		await page.waitForTimeout(800);
	}
}] });

/**
 * A provider open, then a link loaded in the same tab: going back straight to
 * the provider's entry in the earlier document (the Back button's history
 * menu: `steps` entries, past the link's own Back steps and the entry it opened
 * on) shows the provider there again, not the link's page, and the reloaded
 * document's address never names another page.
 */
function backAcrossALink(name, search, title, steps, viewport = 'phone') {
	return {
		name,
		viewports: [viewport],
		throttles: ['fast'],
		async setup({ page, status }) {
			await linkOverAProvider(page, status, search, title);
		},
		async act({ page, mark }) {
			await mark('back to the provider in the earlier document');
			await page.evaluate((n) => history.go(-n), steps);
			await intoAnotherDocument(page, mark, 'the earlier document shows the provider',
				(url) => url.searchParams.has('item'),
				`going back ${steps} entries did not reach the provider’s entry`);
			await providerPage(page).waitFor({ timeout: 30_000 })
				.catch(() => { throw new Error('Back to the provider’s entry did not show the provider'); });
			await page.waitForTimeout(800);
			if (viewport === 'phone') expect(await shell(page, 'detail').count() === 1, 'Back shows the provider’s own page');
			await expectAddress(page, { settings: 'providers', item: PROVIDER }, 'Back to the provider');
			await expectOnlyAddress(page, { settings: 'providers', item: PROVIDER }, 'Back to the provider');
		}
	};
}
