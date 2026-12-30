// Shared steps for UI journeys: finding the app's controls by role and label,
// staging a new chat, opening seeded chats, sending and waiting for a settled
// chat. Every wait reads the flight-recorder signature (data-ui-* on ChatView,
// see src/lib/utils/ui-signature.ts) rather than guessing with timeouts.
//
// Guide: tests/journeys/README.md.

import { traceNote } from './trace.mjs';

export const PROJECT = 'Dev sandbox';
export const AGENT = 'Dev agent';
/** Seeded chat titles (scripts/devloop/seed.py) by the seed's own keys. */
export const SEEDED = {
	long: 'Long transcript (seeded)',
	running: 'Tool call in progress (seeded)',
	cleared: 'Cleared chat (seeded)',
	other_project: 'Other project chat (seeded)',
	no_project: 'Quick question (seeded)',
	worktree: 'Worktree chat (seeded)'
};

let counter = 0;
/** A short token unique to this run, so a journey's messages never collide with an earlier run's. */
export const uniq = () => `${Date.now().toString(36)}${(counter++).toString(36)}`;

/** The seeded session id for a seed key (status.seed.chats). */
export function seededChatId(status, key) {
	const id = status.seed?.chats?.[key];
	if (!id) throw new Error(`the dev instance has no seeded chat "${key}" (seed: ${JSON.stringify(status.seed)})`);
	return id;
}

export const CHAT = '[data-ui-state="chat"]';

/**
 * A fake-AI scenario tag with options plus the variant's first-token latency:
 * scriptTag(variant, 'slow', { tps: 3 }) → `[script:slow tps=3 latency_ms=1500]`.
 */
export function scriptTag(variant, scenario, options = {}) {
	const opts = { ...options };
	if (variant?.throttle?.aiLatencyMs && opts.latency_ms === undefined) opts.latency_ms = variant.throttle.aiLatencyMs;
	const extra = Object.entries(opts).map(([k, v]) => ` ${k}=${v}`).join('');
	return `[script:${scenario}${extra}]`;
}

/** The slow scenario's reply: its first words and its last. */
export const SLOW_REPLY = { start: 'This reply streams slowly', end: 'switch chats and come back. Done.' };

/** The chat surface's flight-recorder signature right now. */
export function chatState(page) {
	return page.evaluate((selector) => {
		const el = document.querySelector(selector);
		if (!el) return null;
		const out = {};
		for (const attr of el.getAttributeNames()) {
			if (attr.startsWith('data-ui-')) out[attr.slice(8)] = el.getAttribute(attr);
		}
		return out;
	}, CHAT);
}

/**
 * Wait until the chat signature satisfies `want`: an object of field → value
 * (a string, a RegExp source in a RegExp, or a function body is not supported:
 * keep it declarative). Numeric minimums use `{ messagesAtLeast: n }`.
 */
export async function waitChat(page, want, { timeout = 60_000 } = {}) {
	const spec = Object.fromEntries(
		Object.entries(want).map(([k, v]) => [k, v instanceof RegExp ? { re: v.source } : v])
	);
	try {
		await page.waitForFunction(
			({ selector, spec }) => {
				const el = document.querySelector(selector);
				if (!el) return false;
				for (const [key, value] of Object.entries(spec)) {
					if (key === 'messagesAtLeast') {
						if (Number(el.getAttribute('data-ui-messages') || 0) < value) return false;
						continue;
					}
					if (key === 'messagesAtMost') {
						if (Number(el.getAttribute('data-ui-messages') || 0) > value) return false;
						continue;
					}
					const actual = el.getAttribute(`data-ui-${key}`);
					if (value && typeof value === 'object') {
						if (!new RegExp(value.re).test(actual || '')) return false;
					} else if (actual !== String(value)) return false;
				}
				return true;
			},
			{ selector: CHAT, spec },
			{ timeout, polling: 'raf' }
		);
	} catch (error) {
		const now = await chatState(page).catch(() => null);
		throw new Error(`chat never reached ${JSON.stringify(want)}; it shows ${JSON.stringify(now)} (${error.message.split('\n')[0]})`);
	}
}

/** The control that names the model, on an open chat's status line. */
const modelShown = (page) => page.getByRole('button', { name: /^Model: (?!model loading)/ })
		// A new chat keeps the model in its panel; its projects are in by then.
		.or(page.locator('.project-names [aria-pressed="true"]')).first();

/** Wait for the app's first screen: a chat with its model named, or the phone app's home. */
export async function waitApp(page) {
	const home = page.locator('[data-home-title]');
	await page.locator(CHAT).or(home).filter({ visible: true }).first().waitFor({ timeout: 90_000 });
	if (await home.isVisible()) return;
	// The model's name appears once providers have loaded: the app is hydrated.
	await modelShown(page).waitFor({ timeout: 60_000 });
}

/** Load the app (unrecorded) and wait for its first screen. */
export async function gotoApp(page, status, path = '/') {
	await page.goto(new URL(path, status.urls.ui).toString());
	await waitApp(page);
}

/** The phone app (/mobile/, `--mobile-shell`): its home is the chat list, and its pages open from the menu there. */
export const inPhoneApp = (page) => new URL(page.url()).pathname.startsWith('/mobile/');

/** Phone app: go to the chat list from a chat or a page, by the Back on screen. */
export async function showPhoneHome(page) {
	const chats = page.getByRole('complementary', { name: 'Chats' });
	const back = page.getByRole('button', { name: /^Back\b/ });
	await chats.or(back).filter({ visible: true }).first().waitFor({ timeout: 90_000 });
	for (let step = 0; step < 6 && !(await chats.isVisible()); step++) {
		await back.filter({ visible: true }).first().click();
		await page.waitForTimeout(400);
	}
	await chats.waitFor({ timeout: 10_000 });
	return chats;
}

/** Phone app: "Ask anything" on home, which opens a new chat. */
export async function startPhoneChat(page) {
	await showPhoneHome(page);
	await page.locator('[data-thumb-bar="home"] .ask').click();
	await waitApp(page);
}

/**
 * Settle the service worker's first visit (unrecorded, for `setup`). In a
 * secure context (CI's loopback; a plain-HTTP dev instance has no worker) the
 * first load installs /sw.js, which claims the page and posts SW_UPDATED; the
 * app asks the server for its build on that claim (pwa.svelte.ts →
 * app-update-watch) and, on the same build, does not reload (#908,
 * first-visit.journey.mjs). A case that reloads on purpose still starts from a
 * settled worker: wait for it to control the page, then reload into a document
 * it controls from the start (no claim) and wait for the app again. No-op
 * without a worker.
 */
export async function settleServiceWorker(page, status) {
	const controlled = await page
		.evaluate(async () => {
			if (!('serviceWorker' in navigator)) return false;
			const ready = await Promise.race([
				navigator.serviceWorker.ready.then(() => true),
				new Promise((resolve) => setTimeout(() => resolve(false), 15_000))
			]);
			if (!ready) return false;
			// The claim (and the app's reaction to it) follows activation.
			const deadline = performance.now() + 5000;
			while (!navigator.serviceWorker.controller && performance.now() < deadline) {
				await new Promise((resolve) => setTimeout(resolve, 50));
			}
			return !!navigator.serviceWorker.controller;
		})
		// The app's own reload replaced the document mid-wait: a worker is there.
		.catch(() => true);
	if (!controlled) return;
	await page.reload();
	await waitApp(page);
}

/**
 * Hold the first GET of `path` (an /api/v1 path) in every later document for
 * `ms`, the way a slow network holds one of the boot's first loads: AppPage
 * reconciles the restored chat with the layout only after all of them. A
 * page-side fetch wrapper, not page.route (the built app's service worker
 * makes the requests page.route would see). `window.__journeyBootHold`
 * says when the held request started and was let go. With `releaseOnSignal`,
 * its `release()` lets the case release it after the action it must overlap;
 * `ms` remains a failure deadline, not a sleep the case must spend. Call in `setup`.
 */
export async function holdBootLoad(page, path, ms, { releaseOnSignal = false } = {}) {
	await page.addInitScript(
		({ path, ms, releaseOnSignal }) => {
			const hold = (window.__journeyBootHold = { path, ms, startedAt: null, releasedAt: null });
			const original = window.fetch.bind(window);
			window.fetch = async (input, init) => {
				const method = (init?.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
				let url = '';
				try {
					url = new URL(typeof input === 'string' ? input : input.url, location.href).pathname;
				} catch {
					/* not a URL */
				}
				if (method === 'GET' && url === path && hold.startedAt === null) {
					hold.startedAt = performance.now();
					await new Promise((resolve) => {
						const timer = setTimeout(resolve, ms);
						if (releaseOnSignal) hold.release = () => { clearTimeout(timer); resolve(); };
					});
					hold.releasedAt = performance.now();
				}
				return original(input, init);
			};
		},
		{ path, ms, releaseOnSignal }
	);
}

/**
 * Open `trigger`'s popup and click `item` in it until `done` shows. The app
 * may re-render while it hydrates (stores loading in), which closes a popup
 * opened too early; retry instead of failing on that setup noise.
 */
export async function pick(trigger, popup, item, done) {
	const steps = async () => {
		for (let attempt = 0; attempt < 5; attempt++) {
			if (await done.isVisible()) return;
			try {
				if (!(await popup.isVisible())) await trigger.click();
				await item.click({ timeout: 5000 });
				await done.waitFor({ timeout: 5000 });
				return;
			} catch {
				/* retry */
			}
		}
		await done.waitFor({ timeout: 1000 });
	};
	// The new chat's agent, model and permission are in the panel.
	if (await trigger.isVisible()) await steps();
	else await withChatSetup(trigger.page(), steps);
}

/** Click a trigger until its popup shows (an early click can land before hydration). */
export async function openPopup(trigger, popup) {
	for (let attempt = 0; attempt < 3; attempt++) {
		if (await popup.isVisible()) return popup;
		await trigger.click();
		try {
			await popup.waitFor({ timeout: 10_000 });
			return popup;
		} catch {
			/* retry */
		}
	}
	throw new Error('popup never opened');
}

/** The panel behind the composer's tool button (tools and settings), open. */
export const composerPanel = (page) => page.locator('.composer-panel:not([inert])');

/** The composer's one tool button (one composer on every width; `.phone-composer` is its class). */
export const toolButton = (page) => page.locator('.phone-composer [data-tools-toggle]');

/** The new chat's own controls: its worker, worktree and branch. The rest is in the panel. */
export const newChatHero = (page) => page.getByRole('region', { name: 'New chat', exact: true });

/**
 * Open the panel behind the tool button, which holds the selectors. Does
 * nothing where there is no composer.
 * Returns whether it opened the panel, so the caller can close it again.
 */
export async function openChatSetup(page) {
	if (await composerPanel(page).isVisible()) return false;
	if (!(await toolButton(page).isVisible())) return false;
	for (let attempt = 0; attempt < 3 && !(await composerPanel(page).isVisible()); attempt++) {
		await toolButton(page).click();
		await composerPanel(page).waitFor({ timeout: 3000 }).catch(() => {});
	}
	await composerPanel(page).waitFor({ timeout: 10_000 });
	return true;
}

/** Run one of the composer's tools (`data-tool`), out of the panel. */
export async function useTool(page, tool) {
	await openChatSetup(page);
	await composerPanel(page).locator(`[data-tool="${tool}"]`).click();
}

/** The Permission list's modes, open beside the panel (over it on a phone). */
async function openAccess(page) {
	await composerPanel(page).locator('[data-setting="permissions"]').click();
	const sheet = page.locator('.mcp.shown[data-sheet="permissions"]');
	await sheet.waitFor({ timeout: 10_000 });
	return sheet;
}
const accessMode = (sheet, name, checked) => sheet.getByRole('radiogroup', { name: 'Permission' }).getByRole('radio', { name, checked });

/** Open the model picker: from an open chat's status line, or from the panel in a new chat. Returns its dialog. */
export async function openModelPicker(page) {
	// A panel that is closing still shows its own model button for a moment.
	const model = page.getByRole('button', { name: /^Model: / }).and(page.locator(':not([inert] *)')).filter({ visible: true }).first();
	const picker = page.getByRole('dialog', { name: 'Model', exact: true });
	if (await picker.isVisible()) return picker;
	if (!(await model.isVisible())) await openChatSetup(page);
	return openPopup(model, picker);
}

/** Close the panel `openChatSetup` opened. */
export async function closeChatSetup(page, opened) {
	if (!opened) return;
	// Escape closes a selector's sheet, then the panel.
	for (let press = 0; press < 4 && (await composerPanel(page).isVisible()); press++) {
		await page.keyboard.press('Escape');
		await composerPanel(page).waitFor({ state: 'hidden', timeout: 1000 }).catch(() => {});
	}
	await composerPanel(page).waitFor({ state: 'hidden', timeout: 5000 });
}

/**
 * Run `steps` against the new chat's setup controls inside the panel. Nests
 * safely; the outermost call closes it.
 */
export async function withChatSetup(page, steps) {
	const sheet = await openChatSetup(page);
	const result = await steps();
	await closeChatSetup(page, sheet);
	return result;
}

/** Pick an agent (the seed's Dev agent) in the panel of a new chat (the preview cookie cannot persist a default). */
export async function pickAgent(page, agent = AGENT) {
	const menu = page.getByRole('menu', { name: 'Agent selection' });
	const panel = composerPanel(page);
	await pick(
		panel.getByRole('button', { name: /^Agent:/ }),
		menu,
		menu.getByRole('button', { name: agent, exact: true }),
		panel.getByRole('button', { name: `Agent: ${agent}`, exact: true })
	);
}

/** A new chat's branch, under its line, once Worktree is on. */
export const worktreeBranch = (page, name = /^Worktree branch:/) => newChatHero(page).getByRole('button', { name });

/** Turn on the Worktree switch of a new chat in a project. */
export async function turnOnWorktree(page) {
	await newChatHero(page).getByRole('switch', { name: 'Worktree', exact: true, checked: false }).click();
	await worktreeBranch(page).waitFor();
}

/**
 * Make this page a user who never picked an agent: the seed saves the Dev
 * agent as the composer's pick on the server (scripts/devloop/seed.py,
 * make_dev_agent_the_default), and the preview cookie may not clear it. Only
 * that one preference is hidden from the page's reads; everything else, and
 * every write, goes to the server unchanged. Call before the page loads.
 */
export async function withoutSavedAgentPick(page) {
	// In the page, not page.route: the built app's service worker (/sw.js)
	// makes the requests page.route would see, so only a page-side wrapper of
	// fetch reliably meets them (Vite's dev server has no service worker).
	await page.addInitScript((key) => {
		const original = window.fetch.bind(window);
		const pathOf = (input) => {
			try {
				return new URL(typeof input === 'string' ? input : input.url, location.href).pathname;
			} catch {
				return '';
			}
		};
		window.fetch = async (input, init) => {
			const method = (init?.method || (typeof input === 'object' && input.method) || 'GET').toUpperCase();
			const path = pathOf(input);
			if (method === 'GET' && path === `/api/v1/preferences/${encodeURIComponent(key)}`) {
				return new Response(JSON.stringify({ detail: 'Preference not found' }), { status: 404, headers: { 'content-type': 'application/json' } });
			}
			const response = await original(input, init);
			if (method !== 'GET' || path !== '/api/v1/preferences/all' || !response.ok) return response;
			const body = await response.clone().json().catch(() => null);
			if (!body?.preferences) return response;
			delete body.preferences[key];
			if (body.versions) delete body.versions[key];
			return new Response(JSON.stringify(body), { status: response.status, headers: response.headers });
		};
	}, 'composer.profile');
}

/** The mode in use, in the panel, reads `mode`; `reselect` picks it once more. */
export async function expectAccess(page, mode, { reselect = false } = {}) {
	const name = new RegExp(`^${mode}\\b`);
	const panel = await openChatSetup(page);
	const sheet = await openAccess(page);
	await accessMode(sheet, name, true).waitFor({ timeout: 10_000 });
	// A pick closes the list, as Escape does.
	if (reselect) await accessMode(sheet, name, true).click();
	else await page.keyboard.press('Escape');
	await sheet.waitFor({ state: 'hidden', timeout: 5000 });
	await closeChatSetup(page, panel);
}

/**
 * Set the composer's tool access (Ask, Accept Edits, Bypass). A journey that
 * is not about approvals sets Bypass explicitly: Ask and Accept Edits prompt
 * before every Python cell on all platforms.
 */
export async function pickAccess(page, mode) {
	const name = new RegExp(`^${mode}\\b`, 'i');
	const panel = await openChatSetup(page);
	const sheet = await openAccess(page);
	const radio = accessMode(sheet, name);
	const already = (await radio.getAttribute('aria-checked')) === 'true';
	// A pick closes the list; Bypass asks once more first in the phone's layout.
	await radio.click();
	if (!already && /^bypass/i.test(mode) && hasPhoneLayout(page)) await sheet.getByRole('button', { name: 'Turn on Bypass' }).click();
	await sheet.waitFor({ state: 'hidden', timeout: 5000 });
	await closeChatSetup(page, panel);
	if (!already) await expectAccess(page, mode);
}

/** Approve in the phone app's docked prompt: slide the knob to the end, as a tap on the rail never answers. */
export async function slideToApprove(prompt) {
	const page = prompt.page();
	const knob = await prompt.getByRole('slider').boundingBox();
	const rail = await prompt.locator('.rail').boundingBox();
	const y = knob.y + knob.height / 2;
	await page.mouse.move(knob.x + knob.width / 2, y);
	await page.mouse.down();
	await page.mouse.move(rail.x + rail.width, y, { steps: 8 });
	await page.mouse.up();
}

/** The new chat has no project: "No project" is the one picked among the names along the top. */
export const noProjectPicked = (page) => page.locator('.project-names [data-name="No project"][aria-pressed="true"]');

/** Pick a project among the names along the top of the new chat. */
export async function pickProject(page, project = PROJECT) {
	const name = page.locator(`.project-names [data-name="${project}"]`);
	await name.click();
	await name.and(page.locator('[aria-pressed="true"]')).waitFor({ timeout: 10_000 });
}

/**
 * Fresh page on the new-session screen with the Dev agent picked (and a
 * project when given). Returns the hero region.
 */
export async function openNewChat({ page, status }, { project = null } = {}) {
	await gotoApp(page, status);
	await waitChat(page, { surface: 'new' }, { timeout: 90_000 });
	const hero = newChatHero(page);
	await hero.waitFor();
	await pickAgent(page);
	if (project) await pickProject(page, project);
	return hero;
}

export const composer = (page) => page.getByRole('textbox', { name: 'Message' });
export const sendButton = (page) => page.getByRole('button', { name: 'Send', exact: true });
export const stopButton = (page) => page.getByRole('button', { name: /^Stop/ });

/**
 * Wait until the composer's action row has shown the button labelled `label`
 * with no change to the row for as long as an arriving button ignores pointer
 * presses (ARRIVAL_GUARD_MS in composer-wrap.ts, #1632). The row keeps no
 * empty seats, so Stop, Talk and the mic slide into each other's places and a
 * press made just after one moved in is ignored as aimed at the button that
 * left. A person presses a button they have seen; a journey that presses the
 * moment a button exists must wait the same way, or its press is dropped.
 */
export async function waitSeated(page, label, { timeout = 30_000 } = {}) {
	// Each call watches afresh: the row is not watched between calls, so what an
	// earlier call saw says nothing about a button that left and came back since.
	await page.evaluate(() => { window.__seatedRow = {}; });
	await page.waitForFunction(({ label, ms }) => {
		const row = [...document.querySelectorAll('.send-cluster button')]
			.filter((b) => b.getClientRects().length).map((b) => b.getAttribute('aria-label') ?? '');
		const seen = (window.__seatedRow ??= {});
		const now = performance.now();
		if (seen.row !== row.join('|')) Object.assign(seen, { row: row.join('|'), since: now });
		return row.includes(label) && now - seen.since >= ms;
	}, { label, ms: 450 }, { polling: 'raf', timeout });
}

/**
 * What the composer area shows right now, for the case's trace: the text's
 * length and first characters (the journey's own prompt), Send's state, the
 * chat signature and any banner or alert on screen.
 */
export function composerSnapshot(page) {
	return page.evaluate((selector) => {
		const box = document.querySelector('[role="textbox"][aria-label="Message"]');
		const send = [...document.querySelectorAll('button')].find((b) => (b.getAttribute('aria-label') || b.textContent || '').trim() === 'Send');
		const chat = document.querySelector(selector);
		const text = (box?.innerText || '').trim();
		const alerts = [...document.querySelectorAll('[role="alert"], [role="status"]')]
			.map((el) => (el.innerText || '').trim().replace(/\s+/g, ' '))
			.filter(Boolean)
			.slice(0, 4)
			.map((line) => line.slice(0, 120));
		return {
			composer: box ? { chars: text.length, start: text.slice(0, 24), focused: box.contains(document.activeElement) } : null,
			send: send ? { disabled: send.disabled, ariaDisabled: send.getAttribute('aria-disabled'), title: send.getAttribute('title') } : null,
			chat: chat ? ['surface', 'session', 'composer', 'messages', 'loading', 'streaming'].map((k) => `${k}=${chat.getAttribute(`data-ui-${k}`)}`).join(' ') : null,
			alerts
		};
	}, CHAT);
}

/** Type into the composer and press its Send button. */
export async function typeAndSend(page, text) {
	// Match contenteditable.fill(): CRLF and bare CR each mean one newline.
	// Playwright would otherwise map a typed CR to Enter and submit early.
	text = text.replace(/\r\n?/g, '\n');
	const box = composer(page);
	await box.click();
	// fill() uses insertText without a keydown. After a slow focus round trip,
	// Chromium then counts the draft's immediate growth as non-input layout
	// shift (#1164). Exercise the keyboard path instead of relying on the
	// earlier pointer event's 500ms input window. Insert line breaks as literal
	// text: even Shift+Enter can accept an open command or mention completion.
	await box.press('ControlOrMeta+A');
	await box.press('Backspace');
	const typeText = async (value) => {
		const lines = value.split('\n');
		for (let i = 0; i < lines.length; i++) {
			if (i) await page.keyboard.insertText('\n');
			if (lines[i]) await box.pressSequentially(lines[i]);
		}
	};
	if (text.length > 24) {
		// Even ordinary queued prompts must not spend one CDP round trip per
		// character: CPU4 entry can otherwise outlive a scenario's reply window.
		// Type a short prefix BEFORE bulk growth, append the middle, then type
		// the final code point. Do not refill the whole draft: fill() reselects
		// through the DOM separately from insertText, so a lost selection can
		// append the prefix twice (#1242). Keep the real typed caret instead.
		// Unicode and literal newlines stay intact at both boundaries.
		const chars = Array.from(text);
		await typeText(chars.slice(0, 12).join(''));
		await page.keyboard.insertText(chars.slice(12, -1).join(''));
		await typeText(chars.slice(-1).join(''));
	} else {
		await typeText(text);
	}
	traceNote(page, `send helper: before click ${JSON.stringify(await composerSnapshot(page).catch((e) => String(e)))}`);
	await sendButton(page).click();
	traceNote(page, `send helper: after click ${JSON.stringify(await composerSnapshot(page).catch((e) => String(e)))}`);
	// A second look once the click's work has had a moment, without holding the step.
	page
		.waitForTimeout(1500)
		.then(() => composerSnapshot(page))
		.then((snap) => traceNote(page, `send helper: 1.5s after click ${JSON.stringify(snap)}`))
		.catch(() => {});
}

/** Whether this variant is a touch phone (the side panel is an overlay drawer there). */
export const isPhone = (variant) => variant.viewport !== 'desktop' && variant.viewport !== 'fold-inner';

/** Whether this page has the phone's layout, as the app decides it (phone-layout.svelte.ts). */
export const hasPhoneLayout = (page) => inPhoneApp(page) || page.viewportSize().width <= 480;

/** Show the side panel when it is hidden, or the phone app's home. On a page a docked panel holds that page's list. */
export async function showSidebar(page) {
	if (inPhoneApp(page)) return showPhoneHome(page);
	const sessions = page.getByRole('complementary', { name: 'Chats' });
	if (await sessions.isVisible()) return sessions;
	await page.locator('[data-show-panel]').click();
	await sessions.waitFor({ timeout: 10_000 });
	return sessions;
}

/** The sidebar row button for a chat title. */
export function sidebarRow(sessions, title) {
	return sessions.getByRole('group', { name: `${title} session`, exact: true }).getByRole('button').first();
}

/** The groups the panel draws for a lane: it splits Active into Working, New replies and the rest. */
const LANE_GROUPS = { active: ['working', 'fresh', 'active'] };

/** A selector for a chat's row in one lane: needs-you, active, snoozed or settled. */
export const laneCard = (lane, id) => (LANE_GROUPS[lane] ?? [lane]).map((group) => `[data-group="${group}"] [data-session-card="${id}"]`).join(', ');

/** The lane a chat's row is in, or null. */
export async function laneOf(page, id) {
	const group = await page.evaluate((id) => document.querySelector(`[data-session-card="${id}"]`)?.closest('[data-group]')?.getAttribute('data-group') ?? null, id);
	return Object.keys(LANE_GROUPS).find((lane) => LANE_GROUPS[lane].includes(group)) ?? group;
}

/** Show the list of chats: the panel, and out of a page's own list or search when it holds one. */
export async function showChatList(page) {
	const sessions = await showSidebar(page);
	const back = sessions.locator('[data-panel-back]');
	if (await back.isVisible()) {
		await back.click();
		await back.waitFor({ state: 'hidden', timeout: 10_000 });
	}
	return sessions;
}

/** Open a chat from the sidebar (opening the drawer first on a phone). */
export async function openFromSidebar(page, title) {
	const row = sidebarRow(await showChatList(page), title);
	await row.scrollIntoViewIfNeeded();
	await row.click();
}

/**
 * Open a page (Settings, Projects…) from the menu in the bar at the foot of the
 * panel, in the hidden panel's control, or on the phone app's home and pages.
 */
export async function openPlace(page, label) {
	const button = page.getByRole('button', { name: 'Open menu', exact: true }).filter({ visible: true }).first();
	if (inPhoneApp(page) && !(await button.isVisible())) await showPhoneHome(page);
	await button.click();
	const places = page.getByRole('navigation', { name: 'Places', exact: true }).filter({ visible: true });
	// A place can say a fact after its name ("Automations 1 failed", "Automations next 6:00 AM").
	await places.getByRole('button', { name: new RegExp(`^${label}( .*)?$`) }).click({ timeout: 10_000 });
}

/** Start a new chat by the words in the bar at the foot of the panel, or by the hidden panel's control. */
export async function startNewChat(page) {
	if (inPhoneApp(page)) return startPhoneChat(page);
	const ask = page.locator('[data-ask-bar] .ask').filter({ visible: true });
	if (await ask.isVisible()) await ask.click();
	else await page.locator('[data-panel-control]').getByRole('button', { name: 'New chat', exact: true }).click();
}

/** Wait for an opened chat to show its settled transcript, then hold a moment for late reloads. */
export async function waitChatOpen(page, { messagesAtLeast = 1, hold = 1500 } = {}) {
	await waitChat(page, { surface: 'active', loading: 'false', session: /^s:/, messagesAtLeast }, { timeout: 60_000 });
	if (hold) await page.waitForTimeout(hold);
}

/**
 * Wait for a reply turn to finish: not streaming, at least `messagesAtLeast`
 * transcript messages, `text` (when given) on screen. Holds a moment after,
 * because a late fold or feed restart is what sends a surface backwards.
 */
export async function waitTurnSettled(page, { messagesAtLeast = 2, text = null, timeout = 90_000, hold = 1500 } = {}) {
	if (text) {
		try {
			await page.getByText(text, { exact: false }).last().waitFor({ timeout });
		} catch (error) {
			const now = await chatState(page).catch(() => null);
			throw new Error(`reply never arrived: "${text}" not on screen after ${timeout}ms; the chat shows ${JSON.stringify(now)} (${error.message.split('\n')[0]})`);
		}
	}
	await waitChat(page, { surface: 'active', streaming: 'false', session: /^s:/, messagesAtLeast }, { timeout });
	if (hold) await page.waitForTimeout(hold);
}

/** Give the page a phone's home bar: a 34px safe area at the bottom. */
export async function homeBar(page) {
	const cdp = await page.context().newCDPSession(page);
	await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { bottom: 34, bottomMax: 34 } });
}

/** Every transcript row id on the page, in order (data-ui-row). */
export function rowIds(page) {
	return page.evaluate(() => [...document.querySelectorAll('[data-ui-row]')].map((el) => el.getAttribute('data-ui-row')));
}

/** Count of text nodes containing `needle` within the transcript (0 when no transcript is shown). */
export function countText(page, needle) {
	return page.evaluate((n) => {
		const area = document.querySelector('[data-ui-mount="MessageArea"]');
		if (!area) return 0;
		let count = 0;
		const walker = document.createTreeWalker(area, NodeFilter.SHOW_TEXT);
		for (let node = walker.nextNode(); node; node = walker.nextNode()) {
			if (node.textContent && node.textContent.includes(n)) count += 1;
		}
		return count;
	}, needle);
}

/**
 * Call the app's own API from the page (same origin, the preview cookie), for
 * staging in `setup` only: never to stand in for what a journey judges.
 */
export async function api(page, method, path, body) {
	const result = await page.evaluate(
		async ({ method, path, body }) => {
			const response = await fetch(`/api/v1${path}`, {
				method,
				credentials: 'include',
				headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
				body: body === undefined ? undefined : JSON.stringify(body)
			});
			const text = await response.text();
			return { status: response.status, text };
		},
		{ method, path, body }
	);
	if (result.status >= 400) throw new Error(`${method} ${path} → HTTP ${result.status}: ${result.text.slice(0, 200)}`);
	return result.text ? JSON.parse(result.text) : null;
}

/** The id of the newest chat whose title contains `token` (a chat this run created). */
export async function chatIdByToken(page, token) {
	for (let attempt = 0; attempt < 20; attempt++) {
		const rows = await api(page, 'GET', '/sessions?limit=50');
		const row = rows.find((r) => (r.title || '').includes(token));
		if (row) return row.id;
		await page.waitForTimeout(500);
	}
	throw new Error(`no chat titled with ${token}`);
}

/**
 * How many user-message rows of the transcript contain `needle` (the fake AI
 * echoes the prompt back, so a plain text count would see the reply too).
 */
export function countUserRows(page, needle) {
	return page.evaluate(
		(n) => [...document.querySelectorAll('[data-user-turn-id]')].filter((el) => (el.textContent || '').includes(n)).length,
		needle
	);
}

/** The chat's own red error banner: the conversation log's alert. */
export const errorBanner = (page) => page.getByRole('log', { name: 'Conversation messages' }).getByRole('alert');

/**
 * The transcript's failure row a failed turn leaves in its work log: the line
 * that says what went wrong in plain words, with the provider's own text
 * folded underneath, and that contains `text` (a string or RegExp; the folded
 * text counts). A failed turn's error shows here; the banner steps aside while
 * this row says the same words (#1341), so this row, not the banner, is the
 * signal that the turn failed.
 */
export function errorRow(page, text) {
	return page.getByRole('log', { name: 'Conversation messages' })
		.getByRole('region', { name: 'Work log' })
		.getByTestId('provider-failure')
		.filter({ hasText: text });
}

/**
 * The same failure rows for a per-frame probe inside the page, where locators
 * do not reach: every element `ERROR_ROW_PROBE.rows` selects is one. Pass it
 * into `page.evaluate` and use `document.querySelectorAll(p.rows)`.
 */
export const ERROR_ROW_PROBE = { rows: '[role="log"][aria-label="Conversation messages"] section[aria-label="Work log"] [data-testid="provider-failure"]' };

/**
 * Watch, on every painted frame, how many visible elements of the transcript
 * area show `needle` as their own text (the error banner and the transcript's
 * Error rows both count; a collapsed row's hidden detail does not). Returns a function that
 * stops the watch and resolves `{ frames, max, last }`.
 */
export async function watchVisibleCopies(page, needle) {
	await page.evaluate((n) => {
		const watch = (window.__visibleCopies = { running: true, frames: 0, max: 0, last: 0 });
		const visible = (el) => {
			if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
			const r = el.getBoundingClientRect();
			return r.width > 0 && r.height > 0;
		};
		const count = () => {
			const owners = new Set();
			// MessageArea holds both the banner and the transcript rows.
			const area = document.querySelector('[data-ui-mount="MessageArea"]');
			if (!area) return 0;
			const walker = document.createTreeWalker(area, NodeFilter.SHOW_TEXT);
			for (let node = walker.nextNode(); node; node = walker.nextNode()) {
				if (node.textContent?.includes(n) && node.parentElement && visible(node.parentElement)) owners.add(node.parentElement);
			}
			return owners.size;
		};
		const sample = () => {
			if (!watch.running) return;
			watch.last = count();
			watch.max = Math.max(watch.max, watch.last);
			watch.frames += 1;
			requestAnimationFrame(sample);
		};
		requestAnimationFrame(sample);
	}, needle);
	return () => page.evaluate(() => {
		const watch = window.__visibleCopies;
		watch.running = false;
		return { frames: watch.frames, max: watch.max, last: watch.last };
	});
}

/**
 * Watch, on every painted frame, how many times `needle` shows as a user's
 * message: transcript user rows plus queued (pending) bubbles. Returns a
 * function that resolves the highest count seen so far. A message that is
 * both queued and delivered at once, or delivered twice, counts 2.
 */
export async function watchUserText(page, needle) {
	const key = `w${Math.random().toString(36).slice(2)}`;
	await page.evaluate(
		({ key, needle }) => {
			const watch = (window.__journeyWatch ||= {});
			const state = (watch[key] = { max: 0, at: 0, running: true });
			const started = performance.now();
			const tick = () => {
				if (!state.running) return;
				const rows = [...document.querySelectorAll('[data-user-turn-id], .pending-messages [role="article"]')];
				const count = rows.filter((el) => (el.textContent || '').includes(needle)).length;
				if (count > state.max) {
					state.max = count;
					state.at = Math.round(performance.now() - started);
				}
				requestAnimationFrame(tick);
			};
			requestAnimationFrame(tick);
		},
		{ key, needle }
	);
	return async () =>
		page.evaluate((key) => {
			const state = window.__journeyWatch?.[key];
			if (!state) return { max: -1, at: 0 };
			state.running = false;
			return { max: state.max, at: state.at };
		}, key);
}

const TRANSCRIPT = '[role="log"][aria-label="Conversation messages"]';

/**
 * Where the transcript is scrolled: { top, max, atBottom, firstRow, lastRow }
 * with the ids (data-ui-row) of the first and last rows on screen.
 */
export function transcriptScroll(page) {
	return page.evaluate((selector) => {
		const log = document.querySelector(selector);
		if (!log) return null;
		const box = log.getBoundingClientRect();
		const onScreen = [...log.querySelectorAll('[data-ui-row]')].filter((el) => {
			if (el.parentElement?.closest('[data-ui-row]')) return false; // top-level rows only
			const r = el.getBoundingClientRect();
			return r.bottom > box.top + 1 && r.top < box.bottom - 1 && r.height > 0;
		});
		const max = log.scrollHeight - log.clientHeight;
		return {
			top: Math.round(log.scrollTop),
			max: Math.round(max),
			atBottom: max - log.scrollTop <= 48,
			firstRow: onScreen[0]?.getAttribute('data-ui-row') ?? null,
			lastRow: onScreen[onScreen.length - 1]?.getAttribute('data-ui-row') ?? null
		};
	}, TRANSCRIPT);
}

/** Scroll the transcript to a fraction of its height (0 top, 1 bottom) the way a reader would (wheel). */
export async function scrollTranscriptTo(page, fraction) {
	const log = page.locator(TRANSCRIPT);
	await log.hover();
	for (let i = 0; i < 40; i++) {
		const now = await transcriptScroll(page);
		const target = Math.round(now.max * fraction);
		const delta = target - now.top;
		if (Math.abs(delta) < 200) break;
		await page.mouse.wheel(0, Math.sign(delta) * Math.min(Math.abs(delta), 2400));
		await page.waitForTimeout(60);
	}
	await page.waitForTimeout(400);
}

/**
 * Watch every painted frame for a transcript row (data-ui-row id) that leaves
 * the page and comes back: a row remounting or a fold undone, which the mount
 * markers do not see. Rows folding away for good (a settled work log) are
 * fine. Returns a function that stops the watch and resolves the list of
 * [{ id, goneAt, backAt }] (ms since the watch started).
 */
export async function watchRowFlicker(page) {
	const key = `f${Math.random().toString(36).slice(2)}`;
	await page.evaluate((key) => {
		const watch = (window.__journeyWatch ||= {});
		const state = (watch[key] = { running: true, gone: new Map(), seen: new Set(), back: [] });
		const started = performance.now();
		const tick = () => {
			if (!state.running) return;
			const now = Math.round(performance.now() - started);
			const present = new Set([...document.querySelectorAll('[data-ui-row]')].map((el) => el.getAttribute('data-ui-row')));
			for (const id of state.seen) {
				if (!present.has(id) && !state.gone.has(id)) state.gone.set(id, now);
			}
			for (const id of present) {
				if (state.gone.has(id)) {
					state.back.push({ id: id.slice(0, 12), goneAt: state.gone.get(id), backAt: now });
					state.gone.delete(id);
				}
				state.seen.add(id);
			}
			requestAnimationFrame(tick);
		};
		requestAnimationFrame(tick);
	}, key);
	return () =>
		page.evaluate((key) => {
			const state = window.__journeyWatch?.[key];
			if (!state) return [];
			state.running = false;
			return state.back;
		}, key);
}

/**
 * Wait until the address bar reads `search` (`'?settings=mcp'`), then for the
 * frame after. The flight recorder reads the address once a frame, so a step
 * that ends on an address change waits here before the next step's mark;
 * otherwise the change lands inside the next step and reads as a move back.
 */
export async function waitAddress(page, search, { timeout = 5000 } = {}) {
	await page.waitForURL(url => new URL(url).search === search, { timeout });
	await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
}

/** Throw with a readable message (journeys fail by throwing; the runner reports it). */
export function expect(condition, message) {
	if (!condition) throw new Error(`expectation failed: ${message}`);
}
