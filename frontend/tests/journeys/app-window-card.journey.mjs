// Journey: the page is one card beside the sidebar in the desktop app's window
// (a test-only preload stand-in) and in a browser. A chat has no bar across the
// top: its title lies in the transcript and small on its edge, and the empty
// strip there moves the window.
// The card's left edge has to stay in sight with the list open; with the list
// away the page fills the window, and the control that brings it back floats on
// it. On a page the card's blank strip drags the window too, never the list's
// own controls.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, openNewChat, openPlace, pickProject, seededChatId, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const card = (page) => page.evaluate(() => {
	const box = (el) => { const r = el.getBoundingClientRect(); return { left: r.left, right: r.right, top: r.top, bottom: r.bottom }; };
	const hex = (color) => {
		const ctx = Object.assign(document.createElement('canvas'), { width: 1, height: 1 }).getContext('2d');
		ctx.fillStyle = color;
		ctx.fillRect(0, 0, 1, 1);
		return `#${[...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map((v) => v.toString(16).padStart(2, '0')).join('')}`;
	};
	const panel = document.querySelector('.main-panel'), content = panel.querySelector(':scope > .main-content');
	return {
		panel: box(panel), content: box(content), bars: panel.querySelectorAll(':scope > .topbar').length, slot: box(document.querySelector('.sidebar-slot')),
		surface: hex(getComputedStyle(panel).backgroundColor),
		buttons: window.__titleBar?.background ?? null,
		corner: parseFloat(getComputedStyle(panel).borderTopLeftRadius),
		inner: parseFloat(getComputedStyle(content).borderTopLeftRadius),
		width: window.innerWidth, height: window.innerHeight
	};
});

function expectOneCard(now, what) {
	const seen = `${what}: ${JSON.stringify(now)}`;
	expect(now.bars === 0 && now.content.top - now.panel.top <= 1, `the chat starts at the card's top edge, without a bar (${seen})`);
	expect(now.inner === 0, `no second card inside it (${seen})`);
	if (now.slot.right > 0) expect(now.panel.left >= now.slot.right + 1, `the card's hairline is clear of the sidebar (${seen})`);
}

/** What a press at a point does in the app's frameless window:
 *  'drag' or 'no-drag'. Electron takes the regions in document order, whatever is
 *  drawn on top, so the last one there wins. A browser page has no such window. */
const pressRegion = (page, point) => page.evaluate(({ x, y }) => {
	let region = 'no-drag';
	const take = (style, box) => {
		const own = style.getPropertyValue('-webkit-app-region');
		if ((own === 'drag' || own === 'no-drag') && x >= box.left && x < box.left + box.width && y >= box.top && y < box.top + box.height) region = own;
	};
	for (const el of document.body.querySelectorAll('*')) {
		const box = el.getBoundingClientRect();
		take(getComputedStyle(el), box);
		const before = getComputedStyle(el, '::before');
		if (before.content !== 'none') take(before, { left: box.left, top: box.top, width: parseFloat(before.width), height: parseFloat(before.height) });
	}
	return region;
}, point);
const pressOn = async (page, locator) => {
	const { x, y, width, height } = await locator.boundingBox();
	return pressRegion(page, { x: x + width / 2, y: y + height / 2 });
};

/** The desktop app's window, as far as a page can tell. */
const inDesktopApp = (page) => page.addInitScript(() => {
	const none = () => () => {};
	window.shuffleDesktop = {
		platform: 'win32', version: 'test',
		window: { getState: async () => ({ maximized: false, fullscreen: false, focused: true }), onStateChange: none, setTitleBarTheme(theme) { window.__titleBar = theme; } },
		shell: { onCommand: none },
		updates: { getState: async () => ({ phase: 'idle' }), onState: none }
	};
});
const openLong = async ({ page, status }) => {
	await gotoApp(page, status, `/?session=${encodeURIComponent(seededChatId(status, 'long'))}`);
	await waitChatOpen(page, { messagesAtLeast: 50, hold: 800 });
};
const press = async (page, name) => {
	await page.getByRole('button', { name, exact: true }).filter({ visible: true }).first().click();
	await page.locator('.card-sliding').waitFor({ state: 'detached' });
};

await runJourney({
	name: 'app-window-card',
	allow: DEV_INSTANCE_NOISE,
	viewports: ['desktop'],
	throttles: ['fast'],
	cases: [
		{
			name: 'desktop-app',
			async setup(ctx) {
				await inDesktopApp(ctx.page);
				await openLong(ctx);
			},
			async act({ page, mark }) {
				const open = await card(page);
				expectOneCard(open, 'list open');
				expect(open.corner > 0, `the card has its corner beside the list (${open.corner})`);
				expect(open.panel.top === 0 && open.panel.right >= open.width && open.panel.bottom === open.height, `the card runs to the window's edges (${JSON.stringify(open.panel)})`);
				expect(open.buttons === open.surface, `the window buttons take the card's colour (${open.buttons}, ${open.surface})`);
				// Opened at its end, so the small title lies on the top edge.
				const title = page.locator('.edge-title').getByRole('button').first();
				await title.waitFor();
				expect(await pressOn(page, title) === 'no-drag', 'the small title takes its press');
				const blank = () => pressRegion(page, { x: open.panel.left + 60, y: 6 });
				expect(await blank() === 'drag', "the chat's empty top strip drags the window");
				await mark('put the list away');
				await press(page, 'Hide sidebar');
				expect(await pressOn(page, page.getByRole('button', { name: 'Show sidebar', exact: true }).filter({ visible: true }).first()) === 'no-drag', 'the button that brings the list back takes its press');
				const away = await card(page);
				expectOneCard(away, 'list away');
				expect(away.corner === 0, `the page meets the window in one straight edge (${away.corner})`);
				await mark('bring the list back');
				await press(page, 'Show sidebar');
				expectOneCard(await card(page), 'list back');
			}
		},
		{
			// The project names lie in the strip the window is dragged by: a press
			// on one has to reach it, at any width and with the list away.
			name: 'desktop-app-new-chat',
			async setup(ctx) {
				await inDesktopApp(ctx.page);
				await openNewChat(ctx);
			},
			async act({ page, mark }) {
				const names = page.locator('.project-names');
				const expectNamesTakePresses = async (what) => {
					await names.locator('[aria-pressed="true"]').waitFor();
					const band = await page.locator('.edge-drag').boundingBox();
					const box = await names.boundingBox();
					expect(box.y < band.y + band.height, `the names lie in the window's strip (${what})`);
					const controls = names.getByRole('button').filter({ visible: true });
					expect(await controls.count() >= 3, `the projects and More are there (${what})`);
					for (const control of await controls.all()) {
						const region = await pressOn(page, control);
						expect(region === 'no-drag', `"${await control.innerText()}" takes its press (${what}: ${region})`);
					}
					expect(await pressRegion(page, { x: band.x + band.width - 40, y: 20 }) === 'drag', `the strip beside the names still drags the window (${what})`);
				};
				await expectNamesTakePresses('list open');
				await mark('pick a project');
				await pickProject(page);
				await mark('put the list away');
				await press(page, 'Hide sidebar');
				await expectNamesTakePresses('list away');
				await mark('the smallest window, with its own buttons over the corner');
				// Chromium reports their width only in a frameless window; Windows draws 138px.
				await page.evaluate(() => document.documentElement.style.setProperty('--titlebar-right', '138px'));
				await page.setViewportSize({ width: 900, height: 700 });
				// Without a project there is no Git pill, whose room would do for both.
				await pickProject(page, 'No project');
				await expectNamesTakePresses('smallest window');
				const row = await names.boundingBox();
				expect(row.x + row.width <= 900 - 138, `the row ends before the window's own buttons (${row.x + row.width})`);
			}
		},
		{
			name: 'desktop-app-page',
			async setup(ctx) {
				await inDesktopApp(ctx.page);
				await openLong(ctx);
			},
			async act({ page, mark }) {
				const card = page.locator('.main-panel.no-bar'), reopen = page.locator('[data-show-panel]');
				// The page's own list, in the panel.
				const header = page.getByRole('complementary', { name: 'Chats' }).locator('.view-panel > .panel-header').filter({ visible: true });
				const blankStrip = async () => {
					const { x, width } = await card.boundingBox();
					return pressRegion(page, { x: x + width / 2, y: 20 });
				};
				await mark('open Files');
				await openPlace(page, 'Files');
				await header.waitFor();
				expect(await blankStrip() === 'drag', 'the blank strip drags the window');
				await mark('put the list away');
				await press(page, 'Hide sidebar');
				await reopen.waitFor();
				expect(await pressOn(page, reopen) === 'no-drag', 'the button that brings the list back takes its press');
				expect(await blankStrip() === 'drag', 'the blank strip drags the window with the list away too');
				await mark('bring the list back in a narrow window');
				await page.setViewportSize({ width: 780, height: 700 });
				await reopen.click();
				// A window without room for it floats the chats; the page keeps its list.
				const control = page.getByRole('complementary', { name: 'Chats' }).locator('.p-head').getByRole('button').last();
				await control.waitFor();
				// The list slides in over the page.
				await page.waitForFunction(([el, card]) => el.getBoundingClientRect().left > card.getBoundingClientRect().left,
					[await control.elementHandle(), await card.elementHandle()]);
				expect(await pressOn(page, control) === 'no-drag', "the floating list's header takes its presses");
				expect(await blankStrip() === 'no-drag', 'nothing under the floating list drags the window');
			}
		},
		{
			name: 'browser',
			setup: openLong,
			async act({ page, mark }) {
				expectOneCard(await card(page), 'list open');
				await mark('put the list away');
				await press(page, 'Hide sidebar');
				expectOneCard(await card(page), 'list away');
			}
		}
	]
});
