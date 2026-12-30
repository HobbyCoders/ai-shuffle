// Real-browser check for the shared notification dock (#1823): every notice
// draws in one container just under the page header, centred on the chat
// column (not the window) with the sidebar open or closed and a side panel
// open, and every control takes a press exactly where it is drawn.
//
// A plain Chromium page has no window drag regions, so the desktop scenarios
// assert the geometry Electron relies on: every dock control lies clear of
// every element whose computed app-region is drag and of the native caption
// buttons, and the dock is after the top bar in document order (Electron
// applies drag and no-drag regions in that order, ignoring stacking).
//
// Run from frontend/ while the fixture is serving:
//   npx vite dev --config tests/vite.notification-dock.config.js --host 127.0.0.1 --port 5261 --strictPort
//   node tests/verify-notification-dock.mjs
// Needs browser-mcp's playwright-core (npm ci --ignore-scripts --prefix ../browser-mcp)
// and a Chrome/Chromium binary (CHROMIUM_PATH). NOTIFICATION_DOCK_FIXTURE_URL
// overrides the URL; SCREENSHOT_DIR saves a screenshot per scenario.
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { createRequire } from 'node:module';
const require = createRequire(new URL('../../browser-mcp/package.json', import.meta.url));
const { chromium } = require('playwright-core');
const browser = await chromium.launch({
	executablePath: process.env.CHROMIUM_PATH || {
		win32: 'C:/Program Files/Google/Chrome/Application/chrome.exe',
		darwin: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
	}[process.platform] || '/usr/bin/chromium',
	headless: true,
	args: ['--no-sandbox', '--disable-gpu'],
});
const base = process.env.NOTIFICATION_DOCK_FIXTURE_URL || 'http://127.0.0.1:5261/tests/notification-dock.html';
const shots = process.env.SCREENSHOT_DIR;
let passed = 0;

const scenarios = [
	{ name: 'desktop app 1440 sidebar open', query: '?desktop=1', viewport: { width: 1440, height: 900 }, minTarget: 32 },
	{ name: 'desktop app 1440 sidebar closed', query: '?desktop=1&sidebar=0', viewport: { width: 1440, height: 900 }, minTarget: 32 },
	{ name: 'desktop app 1440 side panel open', query: '?desktop=1&panel=1', viewport: { width: 1440, height: 900 }, minTarget: 32 },
	// The desktop window's minimum width.
	{ name: 'desktop app 900', query: '?desktop=1&sidebar=0', viewport: { width: 900, height: 560 }, minTarget: 32 },
	{ name: 'web 1440', query: '', viewport: { width: 1440, height: 900 }, minTarget: 32 },
	{ name: 'phone shell 390', query: '?shell=mobile', viewport: { width: 390, height: 844 }, touch: true, minTarget: 44 },
];

const measure = (page) => page.evaluate(() => {
	const box = (el) => { const r = el.getBoundingClientRect(); return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height }; };
	const region = (el) => { const cs = getComputedStyle(el); return cs.getPropertyValue('app-region') || cs.getPropertyValue('-webkit-app-region'); };
	const docks = [...document.querySelectorAll('[data-testid="notification-dock"]')];
	const dock = docks[0];
	const stack = dock?.querySelector('.dock-stack');
	const topbar = document.querySelector('.topbar');
	const surface = document.querySelector('.main-surface');
	const drags = [...document.querySelectorAll('body *')].filter((el) => region(el) === 'drag').map(box);
	const caption = document.querySelector('[data-testid="caption-buttons"]');
	const cards = [...(stack?.querySelectorAll(':scope > .dock-entry > *') ?? [])].map((el) => {
		const r = box(el);
		// Inside the card every probe lands on the card; just outside, none do.
		// Corners are rounded (up to 12px), so corner probes sit 14px in from the sides.
		const inside = [[14, 3], [r.width - 14, 3], [r.width / 2, r.height / 2], [14, r.height - 3], [r.width - 14, r.height - 3]]
			.map(([dx, dy]) => { const hit = document.elementFromPoint(r.left + dx, r.top + dy); return !!hit && el.contains(hit); });
		const above = document.elementFromPoint(r.left + r.width / 2, r.top - 2);
		const below = document.elementFromPoint(r.left + r.width / 2, r.bottom + 2);
		return { cls: String(el.className), rect: r, inside, outsideHits: [above, below].some((h) => h && el.contains(h)), animation: getComputedStyle(el).animationName };
	});
	const controls = [...(stack?.querySelectorAll('button') ?? [])].filter((el) => el.offsetParent).map((el) => {
		const r = box(el);
		const probes = [];
		for (const fx of [0.15, 0.5, 0.85]) for (const fy of [0.15, 0.5, 0.85]) {
			const hit = document.elementFromPoint(r.left + r.width * fx, r.top + r.height * fy);
			probes.push(!!hit && (hit === el || el.contains(hit)));
		}
		return { label: el.getAttribute('aria-label') ?? el.textContent.trim(), rect: r, probes, region: region(el) };
	});
	return {
		count: docks.length,
		variant: dock?.className ?? '',
		dockRegion: dock ? region(dock) : '',
		dock: dock ? box(dock) : null,
		stack: stack ? box(stack) : null,
		topbar: topbar ? box(topbar) : null,
		surface: surface ? box(surface) : null,
		afterTopbar: !!(topbar && dock && (topbar.compareDocumentPosition(dock) & Node.DOCUMENT_POSITION_FOLLOWING)),
		drags, caption: caption ? box(caption) : null, cards, controls,
	};
});

for (const s of scenarios) {
	const check = (condition, label, detail) => {
		assert.ok(condition, `[${s.name}] ${label}${detail === undefined ? '' : `: ${JSON.stringify(detail)}`}`);
		passed++;
	};
	const context = await browser.newContext({ viewport: s.viewport, isMobile: !!s.touch, hasTouch: !!s.touch, deviceScaleFactor: 1, serviceWorkers: 'block' });
	await context.route((u) => u.pathname.startsWith('/api/'), (route) => route.abort());
	const page = await context.newPage();
	const errors = [];
	page.on('pageerror', (e) => errors.push(e.message));
	await page.goto(base + s.query);
	await page.locator('.dock-entry').nth(2).waitFor();
	await page.evaluate(() => window.__dock.show('Archived 3 sessions'));
	await page.locator('.dock-entry').nth(3).waitFor();
	await page.waitForTimeout(250); // let the fade-in finish before probing
	if (shots) await page.screenshot({ path: join(shots, `dock-${s.name.replace(/\s+/g, '-')}.png`) });

	const geo = await measure(page);
	const intersects = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
	check(geo.count === 1, 'exactly one dock is drawn (the root fallback stays hidden)', geo.count);
	check(geo.variant.includes('anchored'), 'the drawn dock is the one under the header', geo.variant);
	check(geo.dockRegion === 'no-drag', 'the dock is no-drag', geo.dockRegion);
	check(geo.afterTopbar, 'the dock follows the top bar in document order');
	check(geo.dock.top >= geo.topbar.bottom, 'the dock starts below the header', { dock: geo.dock.top, header: geo.topbar.bottom });
	check(geo.dock.top - geo.topbar.bottom <= 12, 'the dock sits just under the header', { dock: geo.dock.top, header: geo.topbar.bottom });
	const stackMid = (geo.stack.left + geo.stack.right) / 2, chatMid = (geo.surface.left + geo.surface.right) / 2;
	check(Math.abs(stackMid - chatMid) <= 1, 'the stack is centred on the chat column', { stackMid, chatMid });
	check(geo.stack.left >= geo.surface.left && geo.stack.right <= geo.surface.right, 'the stack stays inside the chat column', { stack: geo.stack, surface: geo.surface });
	check(geo.cards.length === 4, 'connection, computer use and two Undo banners all render in the dock', geo.cards.map((c) => c.cls));
	for (const c of geo.cards) {
		check(c.inside.every(Boolean), `${c.cls.split(' ')[0]} takes a press anywhere it is drawn`, c.inside);
		check(!c.outsideHits, `${c.cls.split(' ')[0]} takes no press outside its drawn box`);
	}
	for (const c of geo.controls) {
		const tag = `${c.label} at ${Math.round(c.rect.left)},${Math.round(c.rect.top)}`;
		for (const d of geo.drags) check(!intersects(c.rect, d), `${tag} is clear of the window drag strip`, { control: c.rect, drag: d });
		if (geo.caption) check(!intersects(c.rect, geo.caption), `${tag} is clear of the caption buttons`, { control: c.rect, caption: geo.caption });
		check(c.probes.every(Boolean), `${tag} receives a press over its whole box`, c.probes);
		if (c.label === 'Dismiss') check(c.rect.width >= s.minTarget && c.rect.height >= s.minTarget, `${tag} hit target is at least ${s.minTarget}px`, c.rect);
	}

	const tap = async (locator) => {
		const b = await locator.boundingBox();
		if (s.touch) await page.touchscreen.tap(b.x + b.width / 2, b.y + b.height / 2);
		else await page.mouse.click(b.x + b.width / 2, b.y + b.height / 2);
	};
	// Undo at its drawn centre runs and removes that banner only.
	await tap(page.getByRole('button', { name: 'Undo' }).first());
	await page.waitForFunction(() => window.__dock.undo === 1);
	check((await page.locator('.dock-entry').count()) === 3, 'Undo runs and removes one banner');
	// Reconnect, then Stop computer use, pressed where they are drawn.
	await tap(page.getByRole('button', { name: 'Reconnect' }));
	await page.waitForFunction(() => window.__dock.reconnect === 1);
	check(true, 'Reconnect responds at its drawn position');
	// Reconnect removed the card above Stop. The moved target is guarded.
	await page.waitForTimeout(650);
	await tap(page.getByRole('button', { name: 'Stop computer use' }));
	await page.waitForSelector('[aria-label="Computer use stopped"]');
	check(true, 'Stop computer use responds at its drawn position');
	// Keyboard: Tab reaches a Dismiss and Enter closes it.
	await page.evaluate(() => document.activeElement?.blur());
	for (let i = 0; i < 40 && !(await page.evaluate(() => document.activeElement?.getAttribute('aria-label') === 'Dismiss')); i++) await page.keyboard.press('Tab');
	check(await page.evaluate(() => document.activeElement?.getAttribute('aria-label') === 'Dismiss'), 'Tab reaches a Dismiss');
	check(await page.evaluate(() => getComputedStyle(document.activeElement).outlineStyle !== 'none'), 'a focused Dismiss shows a focus ring');
	const before = await page.locator('.dock-entry').count();
	await page.keyboard.press('Enter');
	await page.waitForFunction((n) => document.querySelectorAll('.dock-entry').length === n - 1, before);
	check(true, 'Enter on Dismiss closes the banner');

	if (!s.touch) {
		// Opening and closing the sidebar and a side panel keeps the stack on the chat column.
		for (const [label, fn] of [['sidebar toggled', (o) => window.__dock.setSidebar(o)], ['side panel toggled', (o) => window.__dock.setPanel(o)]]) {
			for (const open of [true, false]) {
				await page.evaluate(`(${fn})(${open})`);
				await page.waitForTimeout(50);
				const g = await measure(page);
				const mid = (g.stack.left + g.stack.right) / 2, chat = (g.surface.left + g.surface.right) / 2;
				check(Math.abs(mid - chat) <= 1, `${label} (${open ? 'open' : 'closed'}): centred on the chat column`, { mid, chat });
			}
		}
	}

	check(errors.length === 0, 'no page errors', errors);
	await context.close();
	console.log(`ok  ${s.name}`);
}

// Reduced motion: cards appear without animating.
{
	const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce' });
	await context.route((u) => u.pathname.startsWith('/api/'), (route) => route.abort());
	const page = await context.newPage();
	await page.goto(base);
	await page.locator('.dock-entry').nth(2).waitFor();
	const g = await measure(page);
	assert.ok(g.cards.every((c) => c.animation === 'none'), `reduced motion: no card animation ${JSON.stringify(g.cards.map((c) => c.animation))}`);
	passed++;
	await context.close();
	console.log('ok  reduced motion');
}

// Exercise actual hit targets and routing, including a late local or peer reply.
async function paired(width, peer, host, { localFirst = false, offline = false, touch = false } = {}) {
	const page = await browser.newPage({ viewport: { width, height: 915 }, reducedMotion: 'reduce', hasTouch: touch });
	page.setDefaultTimeout(3500);
	page.setDefaultNavigationTimeout(30000);
	const commands = [];
	const common = { available: true, enabled: true, app: 'Very long application '.repeat(6), can_authorize: true };
	const chat = { ...common, active: true, remote: true, mode: 'working' };
	const local = { ...common, active: localFirst, host_session_id: 'other', mode: 'paused' };
	let release;
	const waiting = new Promise(resolve => release = resolve);
	await page.route(url => url.pathname === '/api/v1/computer-use/status', async route => {
		const scoped = new URL(route.request().url()).searchParams.has('session_id');
		if (scoped && offline) await waiting;
		else if (scoped && localFirst) await page.waitForTimeout(80);
		await route.fulfill({ json: scoped ? chat : local });
	});
	await page.route('**/api/v1/computer-use/control', route => {
		const body = route.request().postDataJSON();
		commands.push([body.session_id, body.command]);
		Object.assign(chat, { active: false, stop_reason: 'user' });
		return route.fulfill({ json: { ok: true } });
	});
	await page.route('**/api/v1/computer-use/stop', route => {
		commands.push(['local', 'stop']);
		Object.assign(local, { active: false, stop_reason: 'user' });
		return route.fulfill({ json: { stopped: 1 } });
	});
	await page.goto(`${base}?sidebar=0&computer=1&${new URLSearchParams({worker:peer,host})}`);
	const refresh = () => page.evaluate(() => window.__dock.refresh());
	const peerStop = page.getByRole('button', { name: `Stop on ${peer}`, exact: true });
	const hostStop = page.getByLabel('Computer use on this host').getByRole('button');
	return { page, refresh, commands, chat, local, peerStop, hostStop, release };
}

// The finished bar, or the panel's own heading, names the computer that stopped.
const stoppedOn = (page, name) => page.locator('aside.stopped, .summary:has(h2:text-matches("stopped|ended"))')
	.filter({ has: page.locator(`h3[aria-label="${name}"]`) }).first();

// Moving the dock for another panel is not a handoff. A later status
// refresh must not start a fresh 600 ms lockout on either Stop.
const dropped = [];
for (const rapid of [false, true]) {
	for (const touch of [true, false]) {
		const { page, chat, local, refresh, peerStop, hostStop, commands } = await paired(412, 'Desk', 'Laptop', { touch });
		await peerStop.waitFor();
		local.active = true;
		await refresh();
		await hostStop.waitFor();
		const target = touch ? peerStop : hostStop;
		const before = await target.boundingBox();
		await page.route('**/api/v1/terminal/**', r => r.fulfill({ status: 404, json: {} }));
		await page.evaluate(() => window.__dock.openPanel('terminal'));
		await page.getByRole('button', { name: 'Close side panel' }).waitFor();
		const box = await target.boundingBox();
		assert.ok(box.y > before.y);
		for (let i = 0; i < (rapid ? 4 : 1); i++) {
			await page.waitForTimeout(rapid ? 100 : 960);
			chat.mode = i % 2 ? 'paused' : 'waiting';
			await refresh();
		}
		await page.waitForTimeout(rapid ? 30 : 450);
		if (touch) await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
		else { await target.focus(); await page.keyboard.press('Enter'); }
		await page.waitForTimeout(150);
		if (!commands.length) dropped.push({ rapid, touch });
		else assert.deepEqual(commands, [[touch ? 'example' : 'local', 'stop']]);
		await page.close();
	}
}
assert.deepEqual(dropped, [], 'polls never delay Stop');
console.log('ok  first Stop by touch and Enter after delayed and rapid polls');

// Render each real header. Body services are unnecessary for hit-testing.
for (const width of [412, 206, 860]) {
	for (const two of [false, true]) {
		const { page, peerStop, hostStop, commands } = await paired(width, 'Desk', 'Laptop', { localFirst: two });
		await page.route('**/api/v1/**', r => r.request().url().includes('/computer-use/') ? r.fallback() : r.fulfill({ status: 404, json: {} }));
		await page.routeWebSocket('**/api/**', () => {});
		await peerStop.waitFor();
		if (two) await hostStop.waitFor();
		const close = page.getByRole('button', { name: 'Close side panel' });
		const stops = two ? [peerStop, hostStop] : [peerStop];
		const centre = async button => button.evaluate(el => {
			const b = el.getBoundingClientRect();
			const x = b.left + b.width / 2, y = b.top + b.height / 2;
			if (!el.contains(document.elementFromPoint(x, y))) throw new Error(`Covered: ${el.ariaLabel} at ${x},${y}`);
			return { x, y };
		});
		for (const view of ['browser', 'terminal', 'changes', 'artifact', 'computer']) {
			for (const expanded of width === 860 ? [false, true] : [false]) {
				const tag = `${view} at ${width}px, expanded=${expanded}, two=${two}`;
				const resting = await Promise.all(stops.map(centre));
				await page.evaluate(([v, full]) => window.__dock.openPanel(v, full), [view, expanded]);
				await close.waitFor();
				const point = await centre(close);
				for (const button of stops) await centre(button);
				for (const old of resting) assert.equal(await close.evaluate((el, p) => el.contains(document.elementFromPoint(p.x, p.y)), old), false, tag);
				await page.mouse.click(point.x, point.y);
				await close.waitFor({ state: 'detached' });
				await peerStop.waitFor();
				for (const button of stops) {
					await centre(button);
					assert.equal(await button.evaluate((el, p) => el.contains(document.elementFromPoint(p.x, p.y)), point), false, tag);
				}
				assert.deepEqual(commands, [], tag);
			}
		}
		await page.unrouteAll({ behavior: 'wait' });
		await page.close();
	}
	console.log(`ok  Close and Stop on every side panel at ${width}px`);
}

// A position-only shift can go unnoticed until the user acts. A late first
// click or Enter must still work, even after an unrelated dock resize.
const missed = [];
for (const panel of [false, true]) {
	const { page, peerStop, local, refresh } = await paired(1440, 'Desk', 'Laptop');
	const sent = [];
	await page.route('**/api/v1/computer-use/control', route => {
		sent.push(route.request().postDataJSON().command);
		return route.fulfill({ json: { ok: true } });
	});
	if (panel) await page.getByText('Show desktop').click();
	await peerStop.waitFor();
	for (const key of ['click', 'Enter']) {
		for (const change of ['sidebar', 'panel', 'resize']) {
			await page.evaluate(() => { window.__dock.setPanel(false); window.__dock.setSidebar(false); });
			await page.setViewportSize({ width: 1440, height: 915 });
			await page.waitForTimeout(100);
			const before = await peerStop.boundingBox();
			if (change === 'resize') await page.setViewportSize({ width: 1660, height: 915 });
			else await page.evaluate(side => side ? window.__dock.setSidebar(true) : window.__dock.setPanel(true), change === 'sidebar');
			await page.waitForTimeout(3000);
			if (!panel || change === 'resize') assert.notEqual((await peerStop.boundingBox()).x, before.x);
			if (change === 'resize') { local.active = true; await refresh(); }
			sent.length = 0;
			if (key === 'Enter') await peerStop.press(key);
			else await peerStop.click();
			await page.waitForTimeout(150);
			if (sent.length !== 1 || sent[0] !== 'stop') missed.push({ panel, change, key, sent: [...sent] });
		}
	}
	if (panel) {
		sent.length = 0;
		await page.getByRole('button', { name: 'Close side panel' }).click();
		await page.getByText('Show desktop').waitFor();
		assert.equal(await peerStop.getAttribute('aria-disabled'), 'true');
		await peerStop.press('Enter');
		await page.waitForTimeout(150);
		assert.deepEqual(sent, [], 'the newly moved banner Stop was guarded');
	}
	await page.close();
}
assert.deepEqual(missed, [], 'first Stop after a three-second-old shift');
console.log('ok  first click and Enter after sidebar, side panel and window changes');

const prefix = 'Shared desktop display name '.repeat(5);
// The viewport stays desktop-sized even when the sidebar and a tool leave
// one very narrow chat column. Measure the actual dock, including its gutters.
for (const width of [220, 160, 206, 300, 480, 640]) {
	const viewport = width === 220 ? 860 : width + 640;
	const { page, chat, local, refresh, peerStop, hostStop } = await paired(viewport, prefix + 'A', prefix + 'B');
	await peerStop.waitFor();
	await page.routeWebSocket('**/api/**', () => {});
	await page.evaluate(w => {
		window.__dock.setSidebar(true);
		window.__dock.openPanel('browser', false, w === 220 ? 420 : 320);
	}, width);
	await page.getByRole('button', { name: 'Close side panel' }).waitFor();
	await page.waitForFunction(w => document.querySelector('.notification-dock')?.clientWidth === w, width);
	await page.evaluate(() => document.fonts.ready);
	const boxes = [];
	for (const two of [false, true]) {
		local.active = two;
		for (const mode of ['working', 'waiting', 'borrowing', 'foreground', 'paused', 'call', 'approved']) {
			for (const state of [chat, local]) Object.assign(state, { mode, voice_control: mode === 'call', approved_task: mode === 'approved' });
			await refresh();
			if (two) await hostStop.waitFor();
			const tag = `${width}px ${mode} two=${two}`;
			const stops = await page.locator('.cu-stop').evaluateAll(buttons => buttons.map(button => {
				const card = button.closest('aside');
				const b = card.getBoundingClientRect(), s = button.getBoundingClientRect();
				// The dots are a film strip, clipped to its own box.
					const escapes = [...card.querySelectorAll(':not(canvas)')].filter(el => [...el.getClientRects()].some(r =>
					r.left < b.left || r.top < b.top || r.right > b.right || r.bottom > b.bottom ||
					(!el.contains(button) && !button.contains(el) && r.right > s.left && r.left < s.right && r.bottom > s.top && r.top < s.bottom)
				));
				if (escapes.length) throw new Error('Escaped block or covered Stop: ' + escapes.map(el => el.className));
				for (const el of card.querySelectorAll('.cu-mode, .cu-hint, .worker-heading, button')) {
						// Words for a screen reader, and the fold button where the bar has no room for it.
						if (getComputedStyle(el).clipPath !== 'none' || (el.matches('.cu-mark') && b.width <= 240)) continue;
					// Beside a very long name the hint ends in an ellipsis; its title has it all.
					const cut = el.scrollWidth > el.clientWidth && !(el.matches('.cu-hint') && el.title === el.textContent);
					if (!el.clientWidth || !el.clientHeight || el.scrollHeight > el.clientHeight || cut) throw new Error('Clipped: ' + el.className);
				}
				if (!button.contains(document.elementFromPoint(s.x + s.width / 2, s.y + s.height / 2))) throw new Error('Stop covered');
				return s.toJSON();
			}));
			assert.equal(stops.length, two ? 2 : 1, tag);
			stops.forEach((box, i) => assert.deepEqual(box, boxes[i] ??= box, tag));
			if (shots && mode === 'working') await page.screenshot({ path: join(shots, `dock-${width}-${stops.length}.png`) });
		}
	}
	await page.close();
	console.log(`ok  stable Stop and unclipped labels in ${width}px dock`);
}

for (const width of [206, 412, 860, 1440]) {
	for (const [peer, host] of [['Dev worker', 'Office'], [prefix + 'A', prefix + 'B'], ['X'.repeat(120)+'1', 'X'.repeat(120)+'2']]) {
		const { page, refresh, local, peerStop, hostStop } = await paired(width, peer, host);
		for (const panel of [false, true]) {
			if (panel) await page.getByText('Show desktop').click();
			await peerStop.waitFor();
			const first = await peerStop.boundingBox();
			local.active = true;
			await refresh();
			await hostStop.waitFor();
			assert.deepEqual(await peerStop.boundingBox(), first);
			assert.equal(await hostStop.getAttribute('aria-label'), `Stop on ${host}`);
			const headings = page.locator('.worker-heading');
			const names = await headings.allInnerTexts();
			assert.equal(names.length, 2);
			assert.notEqual(names[0], names[1]);
			assert.deepEqual(await headings.evaluateAll(items => items.map(x => x.title)), [peer,host]);
			assert.ok(names[0].endsWith(peer.slice(-1)) && names[1].endsWith(host.slice(-1)));
			assert.equal((await peerStop.innerText()).trim(), 'Stop');
			assert.equal((await hostStop.innerText()).trim(), 'Stop');
			const modes = page.locator('.cu-mode, .mode');
			assert.equal(await modes.count(), 2);
			assert.ok(await modes.evaluateAll(items => items.every(el => el.scrollHeight <= el.clientHeight &&
				el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().bottom <= innerHeight)));
			assert.match(await modes.first().innerText(), /^Working/);
			assert.match(await modes.last().innerText(), /paused/);
			local.active = false;
			await refresh();
			await hostStop.waitFor({state:'detached'});
			assert.deepEqual(await peerStop.boundingBox(), first);
			await page.getByLabel('Dismiss computer use status').click();
		}
		await page.close();
	}
	console.log(`ok  worker headings and modes at ${width}px`);
}

// A local Stop cannot wait on a dead peer. After the bounded initial wait
// the local card owns its spot even when the delayed reply finally arrives.
{
	const { page, hostStop, peerStop, release } = await paired(412, 'Desk', 'Laptop', { localFirst: true, offline: true });
	await hostStop.waitFor({ timeout: 1200 });
	const first = await hostStop.boundingBox();
	release();
	await peerStop.waitFor();
	assert.deepEqual(await hostStop.boundingBox(), first);
	assert.ok((await peerStop.boundingBox()).y > first.y);
	await page.close();
}

for (const panel of [false, true]) {
	for (const keyboard of [false, true]) {
		const { page, commands, chat, local, refresh, peerStop, hostStop } = await paired(412, 'Desk', 'Laptop', { localFirst: keyboard });
		await peerStop.waitFor();
		local.active = true;
		await refresh();
		await hostStop.waitFor();
		assert.ok((await peerStop.boundingBox()).y < (await hostStop.boundingBox()).y);
		if (panel) {
			await page.getByText('Show desktop').click();
			await page.locator('.controls .stop').waitFor();
			assert.equal(await peerStop.getAttribute('aria-disabled'), 'true');
			assert.equal(await hostStop.getAttribute('aria-disabled'), 'true');
			await peerStop.press('Enter');
			await page.waitForTimeout(650);
			assert.deepEqual(commands, [], 'the newly moved panel Stop was guarded');
		}
		for (const upper of [true, false]) {
			const target = upper ? peerStop : hostStop;
			const survivor = upper ? hostStop : peerStop;
			const before = await survivor.boundingBox();
			const box = await target.boundingBox();
			if (keyboard) await target.focus();
			const press = () => keyboard ? page.keyboard.press('Enter') : page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
			commands.length = 0;
			await press();
			for (const gap of [90, 200, 450, 1250]) {
				await page.waitForTimeout(gap);
				await press();
				assert.deepEqual(await survivor.boundingBox(), before);
			}
			await stoppedOn(page, upper ? 'Desk' : 'Laptop').waitFor();
			assert.deepEqual(commands, [[upper ? 'example' : 'local', 'stop']]);
			Object.assign(chat, { active: true, stop_reason: null });
			Object.assign(local, { active: true, stop_reason: null });
			await refresh();
			await target.waitFor();
		}
		const box = await hostStop.boundingBox();
		await hostStop.hover();
		if (keyboard) await hostStop.focus();
		Object.assign(chat, { active: false, stop_reason: 'completed' });
		await refresh();
		await stoppedOn(page, 'Desk').waitFor();
		assert.deepEqual(await hostStop.boundingBox(), box);
		if (!panel) {
			if (keyboard) await page.mouse.move(1, 1);
			await page.waitForTimeout(5100);
			assert.deepEqual(await hostStop.boundingBox(), box, 'hover or focus keeps the slot');
			await page.mouse.move(1, 1);
			await hostStop.evaluate(el => el.blur());
			await stoppedOn(page, 'Desk').waitFor({ state: 'detached' });
			commands.length = 0;
			assert.equal(await hostStop.getAttribute('aria-disabled'), 'true');
			await hostStop.press('Enter');
			await page.waitForTimeout(650);
			assert.deepEqual(commands, [], 'the moved Stop is guarded');
		}
		commands.length = 0;
		await hostStop.click();
		await hostStop.waitFor({ state: 'detached' });
		assert.deepEqual(commands, [['local', 'stop']]);
		await page.close();
	}
	console.log(`ok  Stop retries and keyboard isolation: ${panel ? 'panel' : 'banner'}`);
}

// The mouse may already be resting on Stop when the next poll arrives.
// Browser zoom changes the CSS viewport and device pixel ratio together.
// Use the same physical window at 100% and 200%, including a 206 CSS px phone.
for (const [width, height] of [[412, 915], [860, 840], [1440, 900]]) {
	for (const zoom of [1, 2]) {
		const page = await browser.newPage({
			viewport: { width: width / zoom, height: Math.floor(height / zoom) }, deviceScaleFactor: zoom
		});
		const status = { available: true, enabled: true, active: true, remote: true, mode: 'paused' };
		await page.route(url => url.pathname === '/api/v1/computer-use/status', route => {
			const scoped = new URL(route.request().url()).searchParams.has('session_id');
			return route.fulfill({ json: scoped ? status : { ...status, remote: false, active: false } });
		});
		await page.route('**/api/v1/computer-use/control', route => route.fulfill({ json: { ok: true } }));
		const worker = 'Long display name '.repeat(5).trim();
		await page.goto(`${base}?sidebar=0&computer=1&worker=${encodeURIComponent(worker)}`);
		const banner = page.getByLabel('Computer use controls', { exact: true });
		const stop = banner.getByRole('button', { name: `Stop on ${worker}`, exact: true });
		await stop.waitFor();
		await page.evaluate(() => document.fonts.ready);
		const box = await stop.boundingBox();
		const initial = await banner.boundingBox();
		for (const mode of ['waiting', 'borrowing', 'working', 'call', 'paused', 'working']) {
			Object.assign(status, { mode, voice_control: mode === 'call', app: 'Long app name '.repeat(8) });
			await page.evaluate(() => window.__dock.refresh());
			assert.deepEqual(await stop.boundingBox(), box, `${mode}: Stop moved at ${width}px, ${zoom}x`);
			assert.deepEqual(await banner.boundingBox(), initial);
			const open = await banner.getByRole('button', { name: 'Show desktop' }).boundingBox();
			assert.ok(open.x + open.width <= box.x || open.x >= box.x + box.width || open.y >= box.y + box.height);
			assert.ok(open.x + open.width <= initial.x + initial.width);
		}
		const response = page.waitForResponse('**/api/v1/computer-use/control', { timeout: 3000 });
		await page.mouse.click(box.x + 5, box.y + box.height / 2);
		assert.equal((await response).request().postDataJSON().command, 'stop');
		await page.close();
		console.log(`ok  computer use: banner Stop at ${width}px, ${zoom}x`);
	}
}

// Two computers at once: nothing the upper one does may move the lower Stop.
// Esc arms only while the agent borrows the mouse; a turn can end while folded.
// Names: short, too long but unlike each other, and alike once shortened.
for (const [width, zoom] of [[412, 1], [412, 2], [600, 2], [860, 1], [1440, 1]])
for (const names of [{}, { worker: 'Office-A-Desktop-Upstairs', host: 'Laptop' },
	{ worker: 'Shared desktop display A in the office', host: 'Shared desktop display B in the office' }]) {
	const page = await browser.newPage({ viewport: { width: width / zoom, height: Math.floor(915 / zoom) }, deviceScaleFactor: zoom });
	const status = { available: true, enabled: true, active: true, remote: true, mode: 'working', overlay_available: false };
	const host = { ...status, remote: false, overlay_available: true, host_session_id: 'other', chat_title: 'Invoices' };
	let fail = false;
	await page.route(url => url.pathname === '/api/v1/computer-use/status', route =>
		fail ? route.fulfill({ status: 503, json: {} })
			: route.fulfill({ json: new URL(route.request().url()).searchParams.has('session_id') ? status : host }));
	await page.goto(`${base}?sidebar=0&computer=1&${new URLSearchParams(names)}`);
	const upper = page.getByLabel('Computer use controls', { exact: true });
	const lower = page.getByLabel('Computer use on this host').getByRole('button');
	await lower.waitFor();
	await page.evaluate(() => document.fonts.ready);
	const at = `${width}px, ${zoom}x, ${names.worker || 'Desk'}`;
	const show = async changes => {
		Object.assign(status, changes);
		await page.evaluate(() => window.__dock.refresh());
	};
	const modes = async (where, own) => {
		await show({ overlay_available: false });
		const box = await lower.boundingBox(), mine = own && await own.boundingBox();
		const still = async what => {
			assert.deepEqual(await lower.boundingBox(), box, `${where}: ${what} moved the lower Stop at ${at}`);
			if (own) assert.deepEqual(await own.boundingBox(), mine, `${where}: ${what} moved its own Stop at ${at}`);
		};
		for (const mode of ['waiting', 'borrowing', 'working', 'paused', 'foreground', 'working']) {
			await show({ mode, escape_available: ['borrowing', 'foreground'].includes(mode), app: 'Long app name '.repeat(8) });
			await still(mode);
		}
		await show({ overlay_available: true });
		await still('the overlay coming back');
		for (const on of [true, false]) {
			await page.evaluate(on => window.__dock.setSound(on), on);
			await page.waitForTimeout(50);
			await still(`the sound button ${on ? 'appearing' : 'leaving'}`);
		}
		if (own) {
			fail = true;
			for (let i = 0; i < 4; i++) await show({});
			await still('a lost connection');
			fail = false;
			await show({});
		}
		return box;
	};
	await modes('banner', upper.getByRole('button', { name: /^Stop/ }));
	await page.evaluate(() => window.__dock.setSound(true));
	await page.waitForTimeout(50);
	assert.deepEqual(await upper.evaluate(bar => {
		const edge = bar.getBoundingClientRect();
		return [...bar.querySelectorAll('button')].filter(b => {
			const r = b.getBoundingClientRect();
			return r.width && (r.left < edge.left || r.right > edge.right || r.bottom > edge.bottom);
		}).map(b => b.ariaLabel);
	}), [], `the sound button fits at ${at}`);
	await page.evaluate(() => window.__dock.setSound(false));
	// The narrowest bar drops its dots, and folding with them.
	const fold = upper.getByRole('button', { name: 'Hide computer use message' });
	if (await fold.isVisible()) await fold.click();
	else assert.ok(width / zoom < 240, `the bar folds at ${at}`);
	const folded = await modes('folded', upper.getByRole('button', { name: /^Stop/ }));
	if (width === 860) { // folded while wide, then squeezed by the sidebar and a panel
		await page.evaluate(() => window.__dock.setSound(true));
		await page.setViewportSize({ width: 190, height: 915 });
		await page.waitForTimeout(50);
		const boxes = () => upper.evaluate(bar => [bar, ...bar.querySelectorAll('button, .worker-heading')].map(b => {
			const r = b.getBoundingClientRect();
			return [r.left, r.top, r.right, r.bottom].map(Math.round);
		}));
		const [bar, ...parts] = await boxes();
		assert.equal(parts.length, 4, 'the fold control, name, PC sound and Stop');
		parts.forEach(([l, t, r, b], i) => {
			assert.ok(r - l > 20 && b - t > 10 && l >= bar[0] && r <= bar[2] && b <= bar[3], `squeezed: part ${i} fits`);
			parts.slice(i + 1).forEach(([l2, t2, r2, b2]) =>
				assert.ok(r <= l2 || r2 <= l || b <= t2 || b2 <= t, `squeezed: part ${i} is covered`));
		});
		await page.evaluate(() => window.__dock.setSound(false));
		await page.waitForTimeout(50);
		assert.deepEqual((await boxes()).at(-1), parts.at(-1), 'squeezed: the sound button leaving moved Stop');
		await page.setViewportSize({ width, height: 915 });
		await page.waitForTimeout(50);
	}
	await show({ active: false, stop_reason: 'completed' });
	await page.getByText('The turn ended').waitFor();
	assert.deepEqual(await lower.boundingBox(), folded, `a folded bar's end moved the lower Stop at ${at}`);

	await show({ active: true, stop_reason: null, mode: 'working' });
	await page.evaluate(() => window.__dock.openPanel('computer'));
	await page.getByRole('region', { name: 'Computer use', exact: true }).waitFor();
	const inPanel = await modes('panel');
	await show({ active: false, stop_reason: 'completed' });
	assert.deepEqual(await lower.boundingBox(), inPanel, `the turn's end moved the panel's lower Stop at ${at}`);
	await page.close();
	console.log(`ok  computer use: two computers at ${at}`);
}

// Check actual hit targets (not just screenshots), including both banner slots.
for (const [width, height] of [[412, 915], [860, 840], [1440, 900]]) {
	const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce' });
	const status = { available: true, enabled: true, active: true, mode: 'working', app: 'Notes',
		can_authorize: true, control_id: 'current', can_front: true };
	let other = false;
	let hostMode = 'working';
	const commands = [];
	let delay = 0;
	await page.route(url => url.pathname === '/api/v1/computer-use/status', route => {
		const scoped = new URL(route.request().url()).searchParams.has('session_id');
		return route.fulfill({ json: scoped ? status : { ...status, remote: false, mode: hostMode, host_session_id: other ? 'other' : 'example' } });
	});
	await page.route('**/api/v1/computer-use/control', async route => {
		const command = route.request().postDataJSON().command;
		commands.push(command);
		if (command === 'pause' || command === 'resume') {
			await new Promise(resolve => setTimeout(resolve, delay));
			status.mode = command === 'pause' ? 'paused' : 'working';
		}
		return route.fulfill({ status: command === 'front' ? 409 : 200, json: { ok: command !== 'front' } });
	});
	await page.goto(`${base}?sidebar=0&computer=1`);
	const refresh = async changes => {
		Object.assign(status, changes);
		await page.evaluate(() => window.__dock.refresh());
	};
	const banner = page.getByLabel('Computer use controls', { exact: true });
	const bannerStop = banner.getByRole('button', { name: /^Stop/ });
	await bannerStop.waitFor();
	await page.evaluate(() => document.fonts.ready);
	const first = await bannerStop.boundingBox();
	other = true;
	await refresh({ app: 'A very long application name '.repeat(8), mode: 'waiting' });
	await page.getByLabel('Computer use on this host').waitFor();
	assert.deepEqual(await bannerStop.boundingBox(), first);
	const localStop = page.getByLabel('Computer use on this host').getByRole('button');
	const second = await localStop.boundingBox();
	await refresh({ app: 'Notes', mode: 'working' });
	assert.deepEqual(await localStop.boundingBox(), second);
	other = false;
	await refresh({});
	await banner.getByText('Show desktop').click();
	const panel = page.getByRole('region', { name: 'Computer use', exact: true });
	const stop = panel.getByRole('button', { name: 'Stop', exact: true });
	const primary = panel.getByRole('button', { name: /Take over|Hand back/ });
	await stop.waitFor();
	const target = await stop.boundingBox();
	const takeover = await primary.boundingBox();
	await panel.getByText('Bring window to front').click();
	await panel.getByRole('alert').waitFor();
	for (const mode of ['paused', 'borrowing', 'foreground', 'working', 'waiting']) {
		await refresh({ mode, can_front: false, app: 'Very long name '.repeat(10) });
		assert.deepEqual(await stop.boundingBox(), target, `${width} Stop moved in ${mode}`);
		assert.deepEqual(await primary.boundingBox(), takeover, `${width} primary moved in ${mode}`);
	}
	await panel.getByText('Use the mouse now').waitFor();
	// Show desktop moved Stop out of the dock; only that move is guarded.
	await page.waitForTimeout(650);
	const response = page.waitForResponse('**/api/v1/computer-use/control');
	await page.mouse.click(target.x + target.width / 2, target.y + target.height / 2);
	assert.equal((await response).request().postDataJSON().command, 'stop');
	assert.deepEqual(commands, ['front', 'stop']);
	if (width === 412) {
		const press = () => page.mouse.click(takeover.x + takeover.width / 2, takeover.y + takeover.height / 2);
		const ready = () => panel.locator('.primary[aria-disabled="false"]').waitFor({ timeout: 3000 });
		for (delay of [0, 300, 1000]) {
			for (const gap of [10, 90, 200, 450]) {
				commands.length = 0;
				await ready();
				await press();
				await page.waitForTimeout(gap);
				await press();
				await page.waitForFunction(() => document.querySelector('.primary')?.innerText.trim() === 'Hand back');
				if (gap < delay) {
					await page.waitForTimeout(200);
					await press(); // fresh guard after a slow response
				}
				await ready();
				assert.equal(await primary.evaluate(el => el === document.activeElement), true);
				assert.equal(status.mode, 'paused');
				assert.deepEqual(commands, ['pause'], `Take over: ${gap}ms gap, ${delay}ms response`);
				await press();
				await page.waitForTimeout(gap);
				await press();
				await panel.getByText('Take over').waitFor();
				await ready();
				assert.equal(status.mode, 'working');
				assert.deepEqual(commands, ['pause', 'resume'], `Hand back: ${gap}ms gap, ${delay}ms response`);
			}
		}
		delay = 0;
		for (const key of ['Enter', 'Space']) {
			commands.length = 0;
			await primary.focus();
			await page.keyboard.down(key);
			if (key === 'Space') await page.keyboard.up(key);
			await panel.getByText('Hand back').waitFor();
			await page.keyboard.down(key);
			await ready();
			await page.keyboard.down(key); // auto-repeat after the guard expires
			await page.keyboard.up(key);
			await refresh({});
			assert.deepEqual(commands, ['pause'], `held ${key}`);
			assert.equal(status.mode, 'paused');
			await primary.click();
			await panel.getByText('Take over').waitFor();
			await ready();
		}
	}
	other = true;
	const host = panel.getByLabel('Computer use on this host');
	const peerStop = panel.getByRole('button', { name: 'Stop on Desk' });
	const hostStop = host.getByRole('button', { name: 'Stop on Laptop' });
	const stops = [];
	await page.route('**/api/v1/computer-use/stop', route => {
		stops.push('local');
		return route.fulfill({ json: { stopped: 1 } });
	});
	let previous;
	for (hostMode of ['working', 'paused']) {
		const mode = hostMode === 'working' ? 'paused' : 'working';
		await refresh({ mode, remote: true, app: 'Notes' });
		await hostStop.waitFor({ timeout: 3000 });
		assert.deepEqual(await peerStop.boundingBox(), target);
		assert.deepEqual(await primary.boundingBox(), takeover);
		const box = await hostStop.boundingBox();
		if (previous) assert.deepEqual(box, previous);
		previous = box;
		const local = await host.boundingBox();
		const remote = await panel.locator('.mode').boundingBox();
		assert.ok(local.y >= remote.y + remote.height && target.y >= local.y + local.height);
		assert.match(await host.innerText(), hostMode === 'paused' ? /paused/ : /Working/);
		assert.match(await panel.locator('.mode').innerText(), mode === 'paused' ? /paused/ : /Working/);
		const peerRequest = page.waitForRequest('**/api/v1/computer-use/control');
		await peerStop.click();
		const body = (await peerRequest).postDataJSON();
		assert.equal(body.command, 'stop');
		assert.equal(body.session_id, 'example');
		const hostRequest = page.waitForResponse('**/api/v1/computer-use/stop');
		await hostStop.click();
		await hostRequest;
		await hostStop.waitFor({ state: 'detached' });
	}
	assert.deepEqual(stops, ['local', 'local']);
	other = false;
	await refresh({ voice_control: true, remote: false });
	assert.deepEqual(await stop.boundingBox(), target);
	await page.close();
	console.log(`ok  computer use: fixed controls at ${width}px`);
}

await browser.close();
console.log(`notification dock: ${passed} checks passed`);
