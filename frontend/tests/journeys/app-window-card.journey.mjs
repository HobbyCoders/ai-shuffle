// Journey: the page is one card beside the sidebar in the desktop app's window
// (a test-only preload stand-in) and in a browser. A chat has no bar across the
// top: its title lies in the transcript and small on its edge. In the desktop app
// the window's header bar over it is empty but for the window's own buttons, and
// moves the window: what a page or a side panel has starts under it.
// The card's left edge has to stay in sight with the list open; with the list
// away the page fills the window, and the control that brings it back floats on
// it. On a page the card's blank strip drags the window too, never the list's
// own controls.
import { runJourney } from './runner.mjs';
import { composer, expect, gotoApp, openNewChat, openPlace, pickProject, seededChatId, uniq, useTool, waitChatOpen } from './lib/app.mjs';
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

/** The window's header bar over the page holds the window's own buttons and nothing
 *  of the page (text scrolls under it), and it drags the window along its whole length. */
async function expectClearHeaderBar(page, what) {
	const bar = await page.evaluate(() => {
		const main = document.querySelector('.main-panel'), { left, right } = main.getBoundingClientRect();
		const height = document.querySelector('.edge-drag').getBoundingClientRect().height;
		const inIt = [...main.querySelectorAll('button, a[href], input, textarea, select, [role="button"], h1, h2, h3')].filter((el) => {
			const box = el.getBoundingClientRect();
			if (!box.height || !box.width || box.top >= height || box.bottom <= 0 || el.closest('.msg-scroll') || !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return false;
			// Not one its own list has scrolled out of view (the turn rail's).
			const seen = document.elementFromPoint(box.left + box.width / 2, (Math.max(0, box.top) + Math.min(height, box.bottom)) / 2);
			return el.contains(seen);
		});
		return { left, right, height, inIt: inIt.map((el) => el.getAttribute('aria-label') || el.textContent.trim()) };
	});
	expect(bar.height > 0 && bar.inIt.length === 0, `the header bar holds nothing of the page (${what}: ${JSON.stringify(bar)})`);
	// From past the hidden list's control, which stands at its start.
	for (const at of [0.35, 0.6, 0.95]) for (const y of [20, bar.height - 2]) {
		const x = bar.left + (bar.right - bar.left) * at;
		expect(await pressRegion(page, { x, y }) === 'drag', `the header bar drags the window at ${Math.round(x)}, ${y} (${what})`);
	}
}

/** The desktop app's window, as far as a page can tell. */
const inDesktopApp = (page) => page.addInitScript(() => {
	const none = () => () => {};
	window.shuffleDesktop = {
		platform: 'win32', version: 'test',
		window: { getState: async () => ({ maximized: false, fullscreen: false, focused: true }), onStateChange(tell) { window.__windowState = tell; return () => {}; }, setTitleBarTheme(theme) { window.__titleBar = theme; } },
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
				await expectClearHeaderBar(page, 'a chat scrolled to its end');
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
			// The title changes hands on its way under the top edge, and that edge
			// follows the window in and out of fullscreen, where there is no header bar.
			name: 'desktop-app-title',
			async setup(ctx) {
				await inDesktopApp(ctx.page);
				await openLong(ctx);
				await press(ctx.page, 'Hide sidebar');
			},
			async act({ page, mark }) {
				const edge = () => page.evaluate(() => {
					const box = (selector) => document.querySelector(selector).getBoundingClientRect();
					const room = parseFloat(getComputedStyle(document.querySelector('.main-content')).getPropertyValue('--chat-top-room'));
					return { room, solid: room - 16, large: box('.chat-head-title').bottom, small: document.querySelector('.edge-title').classList.contains('on'), smallBottom: box('.edge-title').bottom };
				});
				const settled = async (fullscreen) => {
					await page.evaluate((fullscreen) => window.__windowState({ maximized: !fullscreen, fullscreen, focused: true }), fullscreen);
					await page.waitForTimeout(400);
					return edge();
				};
				await mark('fullscreen and back, at one width');
				const windowed = await edge(), full = await settled(true), back = await settled(false);
				expect(full.room < windowed.room && back.room === windowed.room, `the top edge follows the header bar (${JSON.stringify({ windowed, full, back })})`);
				expect(back.smallBottom <= back.room, `the small title lies on the solid edge (${JSON.stringify(back)})`);
				await mark('from the first message down');
				const log = page.getByRole('log', { name: 'Conversation messages' });
				await log.hover();
				await page.waitForFunction(() => {
					const view = document.querySelector('.msg-scroll');
					view.scrollTop = 0;
					return !document.querySelector('.chat-head').classList.contains('unseen') && !document.querySelector('.edge-title').classList.contains('on');
				}, null, { polling: 200, timeout: 30_000 });
				for (let at = 0; at < 180; at += 12) {
					await page.mouse.wheel(0, 12);
					await page.waitForTimeout(120);
					const now = await edge();
					expect(now.small || now.large > now.solid, `a title is on screen ${at + 12}px down (${JSON.stringify(now)})`);
				}
				expect((await edge()).small, 'the small title has taken over');
			}
		},
		{
			// The names of the projects start under the header bar, at any width and
			// with the list away, and every one takes its press.
			name: 'desktop-app-new-chat',
			allow: [
				{ kind: 'failed_requests', status: 507, url: /\/upload(\?|$)/, reason: 'the case refuses the upload itself, to get its notice' },
				{ kind: 'errors', message: /(Upload|paste).*No room left/i, reason: 'the same refused upload, logged' },
				{ kind: 'failed_requests', status: 503, url: /\/api\/v1\/sessions(\?|$)/, reason: 'the case refuses the new chat itself, to get its error' }
			],
			async setup(ctx) {
				await inDesktopApp(ctx.page);
				await openNewChat(ctx);
			},
			async act({ page, mark }) {
				const names = page.locator('.project-names');
				const expectNames = async (what) => {
					await names.locator('[aria-pressed="true"]').waitFor();
					await names.getByRole('button', { name: 'More projects', exact: true }).waitFor();
					await expectClearHeaderBar(page, what);
					for (const control of await names.getByRole('button').filter({ visible: true }).all()) {
						const region = await pressOn(page, control);
						expect(region === 'no-drag', `"${await control.innerText()}" takes its press (${what}: ${region})`);
					}
				};
				await expectNames('list open');
				await mark('pick a project');
				await pickProject(page);
				await mark('a call that cannot start, in the smallest window');
				const size = page.viewportSize(), notices = page.locator('.page-notices');
				const dismiss = notices.getByRole('button', { name: 'Dismiss' });
				await page.setViewportSize({ width: 900, height: 700 });
				await page.route(/\/api\/v1\/sessions(\?|$)/, (route) => route.request().method() === 'POST' ? route.fulfill({ status: 503, json: { detail: 'No worker for it' } }) : route.fallback());
				await page.getByRole('button', { name: /^(Start a call|Talk to)/ }).click();
				await notices.getByText('No worker for it').waitFor();
				await expectNames('with the chat\'s error');
				await dismiss.click();
				await notices.getByText('No worker for it').waitFor({ state: 'detached' });
				await mark('a long paste that cannot be attached');
				await page.route(/\/upload(\?|$)/, (route) => route.fulfill({ status: 507, json: { detail: 'No room left' } }));
				await composer(page).evaluate((box) => {
					const clipboardData = new DataTransfer();
					clipboardData.setData('text/plain', 'a line of a long log\n'.repeat(2000));
					box.dispatchEvent(new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true }));
				});
				await notices.getByText('pasted inline').waitFor();
				const words = await page.locator('.tiptap-editor').boundingBox(), over = await notices.boundingBox();
				expect(words.y >= over.y + over.height && words.height > 40, `the words start under the notice (${JSON.stringify({ words, over })})`);
				await dismiss.click();
				const box = composer(page);
				const write = async (lines) => {
					await box.press('ControlOrMeta+a');
					await box.press('Backspace');
					for (const [at, line] of lines.entries()) {
						if (at) await box.press('Shift+Enter');
						await box.pressSequentially(line);
					}
				};
				await mark('a file menu over a draft');
				await write(['Short line', 'file @src/']);
				await page.locator('.autocomplete-breadcrumb').getByRole('button', { name: '@' }).click({ trial: true });
				await expectClearHeaderBar(page, 'file menu');
				await page.keyboard.press('Escape');
				await mark('a notice over a draft that just fitted');
				await write(Array(6).fill('sixteen letters.'));
				const hidden = () => page.locator('.tiptap-editor').evaluate((el) => el.scrollHeight > el.clientHeight + 4 && getComputedStyle(el).overflowY === 'hidden');
				expect(!(await hidden()), 'the draft fits, or scrolls');
				await page.locator('.chat-input-container input[type="file"]').first().setInputFiles({ name: 'note.txt', mimeType: 'text/plain', buffer: Buffer.from('note') });
				await notices.getByText('Upload failed').waitFor();
				await page.waitForTimeout(300);
				expect(!(await hidden()), 'with less room the draft scrolls');
				await dismiss.click();
				await write([]);
				await page.setViewportSize(size);
				await mark('put the list away');
				await press(page, 'Hide sidebar');
				await expectNames('list away');
				await mark('the smallest window');
				await page.setViewportSize({ width: 900, height: 700 });
				await expectNames('smallest window');
				await mark('a file that cannot be attached');
				await page.locator('.chat-input-container input[type="file"]').first().setInputFiles({ name: 'note.txt', mimeType: 'text/plain', buffer: Buffer.from('note') });
				const notice = page.locator('.page-notices .banner').first();
				await notice.getByRole('button', { name: /dismiss/i }).click({ trial: true });
				await expectNames('with a notice');
				const { y } = await notice.boundingBox(), row = await names.boundingBox();
				expect(y >= row.y + row.height, `the notice lies under the names (${y}, ${JSON.stringify(row)})`);
				await notice.getByRole('button', { name: /dismiss/i }).click();
				await notice.waitFor({ state: 'detached' });
			}
		},
		{
			// A panel's Close beside the window's own closes the app by mistake.
			name: 'desktop-app-side-panel',
			async setup(ctx) {
				await inDesktopApp(ctx.page);
				await gotoApp(ctx.page, ctx.status, `/?session=${encodeURIComponent(seededChatId(ctx.status, 'worktree'))}`);
				await waitChatOpen(ctx.page, { hold: 800 });
			},
			async act({ page, mark }) {
				const panel = page.getByRole('complementary', { name: 'Session side panel' });
				const button = (name) => panel.getByRole('button', { name, exact: true });
				// In place and not on its way in: a press would land on it.
				const settled = (name) => button(name).click({ trial: true });
				await mark('open the browser panel');
				await useTool(page, 'browser');
				await settled('Close side panel');
				await expectClearHeaderBar(page, 'panel beside the chat');
				await mark('an alert, then full width');
				const file = `note-${uniq()}.txt`;
				await page.locator('.chat-input-container input[type="file"]').first().setInputFiles({ name: file, mimeType: 'text/plain', buffer: Buffer.from('note') });
				const box = composer(page);
				await box.getByText(file).waitFor();
				await box.press('End');
				const alert = page.getByRole('region', { name: 'Alerts' }).getByText(/^Removed /);
				for (let i = 0; i < 3 && !(await alert.isVisible()); i++) { await box.press('Backspace'); await page.waitForTimeout(150); }
				await button('Expand side panel').click();
				await settled('Restore side panel');
				const top = (await page.locator('.notification-dock .dock-entry').first().boundingBox()).y, close = await button('Close side panel').boundingBox();
				expect(top >= close.y + close.height, `an alert leaves the panel's Close free (${top}, ${JSON.stringify(close)})`);
				await expectClearHeaderBar(page, 'panel over the chat');
				for (const name of ['Restore side panel', 'Close side panel']) expect(await pressOn(page, button(name)) === 'no-drag', `"${name}" takes its press`);
				await mark('beside the chat again');
				// The width is remembered on the device.
				await button('Restore side panel').click();
				await button('Expand side panel').waitFor();
				await mark('close it');
				await button('Close side panel').click();
				await panel.waitFor({ state: 'detached' });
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
