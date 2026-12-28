// Journey: the composer on a phone. Touch-sized screens only: the phone and
// the Fold's cover screen (the Fold's inner screen is tablet-wide and lays the
// composer out like the desktop, which the other journeys cover).
//
// Guards: focusing, typing and sending never move the composer's bottom edge
// (it may only grow upwards as text wraps), its round buttons are round and
// big enough to tap, every sheet/popover it opens fits the screen and closes
// with Escape or a tap outside without moving anything, and a send that cannot
// go out says why at once (the new-session screen without an agent).
//
// Cases:
//   type-and-send        focus, type, send in an open chat; reply settles
//   panel-settings       the panel holds the tools and every setting with its value, fits
//                        the screen; a setting's sheet opens over it and Escape steps
//                        back through both without moving the composer
//   one-control-row      attach, the tool button, the mic and one circle share the
//                        text's row under the status line: 44px targets, nothing
//                        overlaps, down to 320 px, and typing swaps the circle
//                        without moving anything
//   mic-stays            while work runs, a draft puts Stop left of the mic: the mic and
//                        the circle keep their places; tapped, the mic adds what it hears to
//                        the draft; the text has 100 px beside them, or goes above them (320 px)
//   panel-pop-out        the panel springs out of the tool button and goes back: the
//                        button, Escape, Back and a tap elsewhere; nothing else moves; a
//                        quick double tap starts nothing, and attach answers while it moves
//   menus-low-screen     with the keyboard's height gone, every row of the slash and @
//                        menus can be reached: a new chat and one under way, a long draft
//   status-line          the model, the effort and usage each open what they name
//   usage-panes          the Usage sheet's panes: named by its header, left one at a time
//   usage-narrow-window  the same sheet in a narrow desktop window, and with 200% text at 320 px
//                        by the arrow and by Back, never out of the chat; 44px targets
//   new-chat-page        the New chat page: projects along the top (tap and swipe), the
//                        words above their line and clear of the names, the branch, the
//                        panel and the keyboard; the worktree by switch and by pull; no
//                        model, effort or usage; Back closes the panel, the list, the page;
//                        and the chat starts on the picked branch in its worktree
//   new-chat-fit         the worker, the worktree and the branch stay on one row down to
//                        320 px and beside the panel on a phone on its side, long names too,
//                        and break only for 200% text; the list says a long name in full; no
//                        scrollbar comes or goes as the words grow, also in an older browser
//   new-chat-needs-agent several agents, none picked: Send waits and a note under
//                        the words says why before any tap; pick one, send, text kept
import { fakeAiTag, runJourney } from './runner.mjs';
import {
	AGENT,
	api,
	chatIdByToken,
	closeChatSetup,
	composer,
	composerPanel,
	countUserRows,
	expect,
	gotoApp,
	openChatSetup,
	openNewChat,
	pickProject,
	PROJECT,
	scriptTag,
	seededChatId,
	sendButton,
	startPhoneChat,
	stopButton,
	toolButton,
	typeAndSend,
	uniq,
	waitChat,
	waitChatOpen,
	waitSeated,
	waitTurnSettled,
	withoutSavedAgentPick
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { voiceBrowser } from './lib/voice.mjs';

const PHONE_SIZES = ['phone', 'fold-cover'];
const INPUT = 'Chat input with file drop';

/** The composer's box and its round buttons' geometry. */
const composerGeometry = (page) =>
	page.evaluate((label) => {
		const region = document.querySelector(`[aria-label="${label}"]`);
		if (!region) return null;
		const box = region.getBoundingClientRect();
		// The resting circle right of dictate is Send, or Talk when voice calls
		// are on (composerCircles): the dev instance seeds voice on.
		const visible = (name) =>
			[...region.querySelectorAll(`button[aria-label="${name}"]`)].find((el) => el.getClientRects().length > 0);
		const round = [['Send', 'Start a call in this conversation'], ['Attach files'], ['Start voice input']].map((names) => {
			const found = names.map((n) => [n, visible(n)]).find(([, el]) => el);
			const name = found ? found[0] : names.join(' or ');
			const el = found?.[1];
			if (!el) return { name, missing: true };
			const r = el.getBoundingClientRect();
			return { name, w: Math.round(r.width), h: Math.round(r.height), radius: parseFloat(getComputedStyle(el).borderTopLeftRadius) };
		});
		return { top: Math.round(box.top), bottom: Math.round(box.bottom), left: Math.round(box.left), right: Math.round(box.right), vw: innerWidth, round };
	}, INPUT);

function expectComposerFits(geometry, what) {
	expect(geometry, `${what}: the composer is on screen`);
	expect(geometry.left >= -1 && geometry.right <= geometry.vw + 1, `${what}: the composer fits the screen width (${JSON.stringify(geometry)})`);
	for (const button of geometry.round) {
		expect(!button.missing, `${what}: the ${button.name} button is there`);
		expect(Math.abs(button.w - button.h) <= 1, `${what}: ${button.name} is round, not ${button.w}×${button.h}`);
		expect(button.radius >= button.w / 2 - 1, `${what}: ${button.name} has round corners (radius ${button.radius}, width ${button.w})`);
		expect(button.w >= 32, `${what}: ${button.name} is at least 32px to tap (${button.w})`);
	}
}

function expectSameBottom(before, after, what) {
	expect(Math.abs(before.bottom - after.bottom) <= 2, `${what}: the composer's bottom edge stayed put (${before.bottom} → ${after.bottom})`);
}

/** Every control in the box's row, in reading order, the status line's words and the text. */
const rowOf = (page) => page.evaluate(() => {
	const card = document.querySelector('.phone-composer .chat-island');
	const targets = [...card.querySelectorAll('.composer-attach, .composer-tools, .voice-btn, .send-btn, .call-circle, .stop-btn')]
		.filter((el) => el.getClientRects().length > 0)
		.map((el) => {
			const r = el.getBoundingClientRect();
			return { what: el.className.split(' ')[0], left: Math.round(r.left), right: Math.round(r.right), mid: Math.round((r.top + r.bottom) / 2), w: Math.round(r.width), h: Math.round(r.height), off: el.disabled };
		})
		.sort((a, b) => a.left - b.left);
	const text = card.querySelector('.ProseMirror').getBoundingClientRect();
	const words = [...card.querySelectorAll('.composer-line .word')].map((el) => { const r = el.getBoundingClientRect(); return { left: Math.round(r.left), right: Math.round(r.right), bottom: Math.round(r.bottom), w: Math.round(r.width), h: Math.round(r.height) }; });
	return { targets, words, text: { left: Math.round(text.left), right: Math.round(text.right), bottom: Math.round(text.bottom) }, vw: innerWidth };
});

const openSeededChat = async (ctx, key = 'no_project') => {
	const { page, status } = ctx;
	// --mobile-shell runs this in the built /mobile/ app instead of the responsive one.
	await gotoApp(page, status, `${mobileShell ? '/mobile/' : '/'}?session=${encodeURIComponent(seededChatId(status, key))}`);
	await waitChatOpen(page, { messagesAtLeast: 2, hold: 1000 });
	ctx.start = await composerGeometry(page);
	expectComposerFits(ctx.start, 'at rest');
};

// --mobile-shell runs chip-survives-typing in the built /mobile/ app.
const mobileShell = process.argv.includes('--mobile-shell');

await runJourney({
	name: 'phone-composer',
	browser: voiceBrowser,
	viewports: PHONE_SIZES,
	cases: [
		{
			name: 'type-and-send',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: openSeededChat,
			async act({ page, mark, variant, start }) {
				await mark('focus the composer');
				await composer(page).tap();
				await page.waitForTimeout(500);
				expectSameBottom(start, await composerGeometry(page), 'on focus');

				await mark('type');
				const token = `tok-${uniq()}`;
				await page.keyboard.type(`a phone message ${token} that is long enough to wrap onto a second line `, { delay: 5 });
				await page.waitForTimeout(400);
				const typed = await composerGeometry(page);
				expectSameBottom(start, typed, 'while typing');
				expect(await sendButton(page).isEnabled(), 'Send is enabled once there is text');

				await mark('send');
				await page.keyboard.type(fakeAiTag(variant));
				await sendButton(page).tap();
				await waitTurnSettled(page, { text: `You said: “a phone message ${token}`, messagesAtLeast: 4 });
				expect((await countUserRows(page, token)) === 1, 'the message shows once');
				expect((await composer(page).innerText()).trim() === '', 'the composer is empty after the send');
				const after = await composerGeometry(page);
				expectSameBottom(start, after, 'after the send');
				expectComposerFits(after, 'after the send');
			}
		},
		{
			name: 'panel-settings',
			throttles: ['fast'],
			setup: (ctx) => openSeededChat(ctx, 'worktree'),
			async act({ page, mark, start }) {
				const shown = page.locator('.mcp.shown');
				const box = (locator) => locator.evaluate(async (el) => {
					await Promise.all(el.getAnimations().map((animation) => animation.finished.catch(() => {})));
					const r = el.getBoundingClientRect();
					const small = [...el.querySelectorAll('button')].filter((b) => b.getClientRects().length && b.getBoundingClientRect().height < 44).map((b) => b.innerText);
					return { left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top), bottom: Math.round(r.bottom), vw: innerWidth, vh: innerHeight, small };
				});
				const fits = (b) => b.left >= -1 && b.right <= b.vw + 1 && b.top >= -1 && b.bottom <= b.vh + 1;
				await mark('open the panel');
				await openChatSetup(page);
				const panel = await box(composerPanel(page));
				expect(fits(panel) && panel.small.length === 0, `the panel fits the screen, in 44px targets (${JSON.stringify(panel)})`);
				const names = await composerPanel(page).locator('[aria-label]').evaluateAll((all) => all.map((el) => el.getAttribute('aria-label')));
				for (const name of [/browser/, /^Permission mode: /, /^Agent: /, /^Runner: /, /^Workspace folders: /, /^Branch /, /^Worktree /, /^Away mode/]) expect(names.some((said) => name.test(said)), `the panel has ${name} (${JSON.stringify(names)})`);
				await mark('a setting opens its sheet over the panel');
				await composerPanel(page).locator('[data-setting="permissions"]').tap();
				const sheet = page.getByRole('dialog', { name: 'Permission', exact: true });
				await sheet.waitFor({ timeout: 10_000 });
				expect((await shown.count()) === 1 && fits(await box(shown)), 'one sheet is open and fits the screen');
				await page.keyboard.press('Escape');
				await shown.waitFor({ state: 'hidden', timeout: 5000 });
				expect(await composerPanel(page).isVisible(), 'Escape closes the sheet and keeps the panel');
				await closeChatSetup(page, true);
				await page.waitForTimeout(300);
				expectSameBottom(start, await composerGeometry(page), 'after the panel closed');
			}
		},
		{
			name: 'one-control-row',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => openSeededChat(ctx, 'worktree'),
			async act({ page, mark }) {
				const expectOneRow = ({ targets, words, text, vw }, where) => {
					const seen = JSON.stringify(targets);
					expect(targets[0]?.what === 'composer-attach' && targets[1]?.what === 'composer-tools', `${where}: attach, then the tool button, lead the row (${seen})`);
					expect(targets.at(-2)?.what === 'voice-btn', `${where}: the mic, then one circle, end the row (${seen})`);
					expect(targets.filter((t) => ['send-btn', 'call-circle', 'stop-btn'].includes(t.what)).length === 1, `${where}: one circle (${seen})`);
					expect(text.left >= targets[1].right && text.right <= targets.at(-2).left, `${where}: the text sits between them (${JSON.stringify(text)})`);
					expect(text.right - text.left >= 100, `${where}: the text keeps a usable width (${JSON.stringify(text)})`);
					expect(words.length >= 2 && words.every((w) => w.w >= 44 && w.h >= 44 && w.left >= 0 && w.right <= vw && w.bottom <= targets[0].mid), `${where}: the status line is above them, in 44px targets (${JSON.stringify(words)})`);
					expect(targets[0].left >= -1 && targets.at(-1).right <= vw + 1, `${where}: the row fits the screen (${seen})`);
					for (const t of targets) {
						expect(Math.abs(t.mid - targets[0].mid) <= 1, `${where}: ${t.what} is on the row (${seen})`);
						expect(t.w >= 40 && t.h >= 40, `${where}: ${t.what} is big enough to tap (${seen})`);
					}
					for (let i = 1; i < targets.length; i++) {
						expect(targets[i].left >= targets[i - 1].right - 1, `${where}: ${targets[i - 1].what} and ${targets[i].what} do not overlap (${seen})`);
					}
				};
				await mark('the row at this size');
				const rest = await rowOf(page);
				expectOneRow(rest, 'at this size');
				await mark('type a word');
				await composer(page).tap();
				await page.keyboard.type('Hi');
				await page.waitForTimeout(400);
				const typed = await rowOf(page);
				expectOneRow(typed, 'with a draft');
				expect(typed.targets.at(-1).what === 'send-btn', 'the circle is Send');
				expect(JSON.stringify(typed.targets.map((t) => t.left)) === JSON.stringify(rest.targets.map((t) => t.left)), 'the circle changed in place: nothing moved sideways');
				await composer(page).fill('');
				await mark('the row at 320 px');
				const size = page.viewportSize();
				await page.setViewportSize({ width: 320, height: size.height });
				await page.waitForTimeout(400);
				expectOneRow(await rowOf(page), 'at 320 px');
				await page.setViewportSize(size);
			}
		},
		{
			name: 'mic-stays',
			viewports: PHONE_SIZES,
			throttles: ['fast'],
			// A chat of its own: a failure here leaves no turn running in a seeded one.
			setup: async (ctx) => {
				// The speech service is a fake: it hears "on it", then ends with "on it twice".
				await ctx.page.route('**/settings/transcribe/stream/capability', (route) => route.fulfill({ json: { supported: true, model: 'fake', model_name: 'Fake', partials: true, sample_rate: 24000, reason: null, accepts_compressed: false } }));
				await ctx.page.routeWebSocket(/settings\/transcribe\/stream/, (ws) => {
					const say = (message) => ws.send(JSON.stringify({ item_id: 'one', ...message }));
					say({ type: 'ready', model: 'fake', model_name: 'Fake', partials: true, server_vad: true });
					say({ type: 'delta', text: 'on it' });
					ws.onMessage((message) => {
						if (typeof message !== 'string' || JSON.parse(message).type !== 'stop') return;
						say({ type: 'final', text: 'on it twice' });
						say({ type: 'closed' });
					});
				});
				await openNewChat(ctx);
				await typeAndSend(ctx.page, `keep working ${uniq()} ${scriptTag(ctx.variant, 'slow', { tps: 1 })}`);
				await waitChat(ctx.page, { streaming: 'true' });
				await waitSeated(ctx.page, 'Stop generating');
			},
			async act({ page, mark }) {
				const kinds = ({ targets }) => targets.slice(2).map((t) => t.what).join(' ');
				const seat = ({ targets }, fromRight) => targets.at(-fromRight).left + targets.at(-fromRight).right;
				const empty = await rowOf(page);
				expect(kinds(empty) === 'voice-btn stop-btn', `working, nothing typed: mic, Stop (${kinds(empty)})`);
				const expectDraftRow = async (where, beside) => {
					const row = await rowOf(page);
					const seen = JSON.stringify(row);
					expect(kinds(row) === 'stop-btn voice-btn send-btn', `${where}: Stop, mic, Send (${seen})`);
					expect(row.targets.slice(2).every((t) => !t.off) && row.targets.every((t, i) => t.w >= 40 && t.h >= 40 && Math.abs(t.mid - row.targets[0].mid) <= 1 && (!i || t.left >= row.targets[i - 1].right - 1)), `${where}: every button is usable, big enough, on one line and clear of the next (${seen})`);
					expect(row.text.right - row.text.left >= 100, `${where}: the text keeps a usable width (${seen})`);
					if (beside) expect(row.text.left >= row.targets[1].right && row.text.right <= row.targets[2].left, `${where}: the text is between the buttons (${seen})`);
					else expect(row.text.bottom <= row.targets[0].mid - 20, `${where}: the text is above the buttons (${seen})`);
					return row;
				};
				await mark('type while work runs');
				await composer(page).tap();
				await page.keyboard.type('Also');
				await page.waitForTimeout(400);
				const typed = await expectDraftRow('a word', true);
				expect(seat(typed, 2) === seat(empty, 2) && Math.abs(seat(typed, 1) - seat(empty, 1)) <= 1, 'the mic stayed and Send is where Stop was');
				await mark('type more than fits');
				await page.keyboard.type(' check the tests on the small screen');
				await page.waitForTimeout(400);
				expect(seat(await expectDraftRow('a longer draft', false), 2) === seat(empty, 2), 'the mic stayed');
				await mark('speak the rest');
				const long = 'Also check the tests on the small screen';
				const draft = async () => (await composer(page).innerText()).trim();
				const rows = await page.locator('.userrow').count();
				await page.getByRole('button', { name: 'Start voice input' }).tap();
				const check = page.getByRole('button', { name: 'Stop voice input' });
				await check.waitFor({ timeout: 10_000 });
				await page.waitForFunction((want) => document.querySelector('.phone-composer .ProseMirror').innerText.trim() === want, `${long} on it`, { timeout: 5000 });
				const speaking = await rowOf(page);
				expect(kinds(speaking) === 'stop-btn voice-btn send-btn' && seat(speaking, 2) === seat(empty, 2) && speaking.targets.at(-1).off, `dictating: Stop, the check, Send off (${JSON.stringify(speaking)})`);
				await check.tap();
				await page.getByRole('button', { name: 'Start voice input' }).waitFor({ timeout: 10_000 });
				await page.waitForTimeout(400);
				expect((await draft()).replace(/\s+/g, ' ') === `${long} on it twice` && (await page.locator('.userrow').count()) === rows, `the spoken words are in the draft and nothing was sent (${await draft()})`);
				expect(seat(await expectDraftRow('after speaking', false), 2) === seat(empty, 2), 'the mic stayed');
				await mark('clear it');
				await composer(page).focus();
				await page.keyboard.press('ControlOrMeta+A');
				await page.keyboard.press('Backspace');
				await page.waitForTimeout(400);
				expect(kinds(await rowOf(page)) === 'voice-btn stop-btn', 'cleared: mic, Stop');
				await mark('type at 320 px');
				const size = page.viewportSize();
				await page.setViewportSize({ width: 320, height: size.height });
				await page.waitForTimeout(400);
				await page.keyboard.type('Also');
				await page.waitForTimeout(400);
				await expectDraftRow('a word at 320 px', false);
				await page.setViewportSize(size);
				await mark('stop with the draft kept');
				await waitSeated(page, 'Stop generating');
				await stopButton(page).tap();
				await waitChat(page, { streaming: 'false' }, { timeout: 15_000 });
				await page.waitForTimeout(400);
				const idle = await rowOf(page);
				expect(kinds(idle) === 'voice-btn send-btn' && seat(idle, 2) === seat(empty, 2), 'idle with a draft: mic, Send, in the same places');
				expect((await composer(page).innerText()).trim() === 'Also', 'the draft is kept');
				await composer(page).fill('');
			}
		},
		{
			name: 'panel-pop-out',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => openSeededChat(ctx, 'worktree'),
			async act({ page, mark, start }) {
				const tray = page.locator('.composer-panel');
				const attach = page.locator('.composer-attach');
				const seat = JSON.stringify(await attach.boundingBox());
				const gone = () => tray.waitFor({ state: 'detached', timeout: 5000 });
				const expectStill = async (what) => {
					expect(JSON.stringify(await attach.boundingBox()) === seat, `${what}: attach stayed where it was`);
					expectSameBottom(start, await composerGeometry(page), what);
				};
				await mark('open the panel');
				await toolButton(page).tap();
				await tray.waitFor({ timeout: 5000 });
				await page.waitForTimeout(700);
				expect((await tray.getByRole('button', { name: /attach files/i }).count()) === 0, 'attach has its own button and is not in the panel');
				await expectStill('with the panel open');
				await mark('put it back with the button');
				await toolButton(page).tap();
				await gone();
				await expectStill('with the panel closed');
				for (const [how, act] of [
					['Escape', () => page.keyboard.press('Escape')],
					['Back', () => page.goBack()],
					['a tap elsewhere', () => page.touchscreen.tap(120, 100)]
				]) {
					await mark(`close with ${how}`);
					await toolButton(page).tap();
					await tray.waitFor({ timeout: 5000 });
					await page.waitForTimeout(500);
					await act();
					await gone();
					expect(await page.locator('.composer-line [data-line="usage"]').isVisible(), `${how}: still in the chat, with its status line`);
				}
				await mark('double tap, faster than the panel leaves the button');
				const at = await toolButton(page).boundingBox();
				const doubleTap = async (gap) => {
					const tap = () => page.touchscreen.tap(at.x + at.width / 2, at.y + at.height / 2);
					await tap();
					await page.waitForTimeout(gap);
					await tap();
					await gone();
				};
				for (const gap of [0, 30, 60]) await doubleTap(gap);
				await page.waitForTimeout(300);
				expect((await page.locator('.mcp.shown').count()) === 0 && (await toolButton(page).getAttribute('aria-expanded')) === 'false', 'a double tap opened and closed it, and started nothing');
				await mark('attach while the panel comes out and goes back');
				const clip = await attach.boundingBox();
				const tapAttach = () => Promise.all([page.waitForEvent('filechooser', { timeout: 5000 }), page.touchscreen.tap(clip.x + clip.width / 2, clip.y + clip.height / 2)]);
				await toolButton(page).tap();
				await page.waitForTimeout(40);
				await tapAttach();
				await gone();
				await toolButton(page).tap();
				await page.waitForTimeout(700);
				await toolButton(page).tap();
				await page.waitForTimeout(40);
				await tapAttach();
				await gone();
				expect((await page.locator('.mcp.shown').count()) === 0, 'attach took the tap and nothing else started');
			}
		},
		{
			name: 'status-line',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: openSeededChat,
			async act({ page, mark, start }) {
				for (const [word, title] of [['model', 'Model'], ['usage', 'Usage']]) {
					await mark(`open ${title}`);
					await page.locator(`[data-line="${word}"]`).tap();
					await page.getByRole('dialog', { name: title, exact: true }).waitFor({ timeout: 10_000 });
					await page.keyboard.press('Escape');
					await page.locator('.mcp.shown').waitFor({ state: 'hidden', timeout: 5000 });
					await page.waitForTimeout(300);
					expectSameBottom(start, await composerGeometry(page), `after ${title}`);
				}
			}
		},
		{
			name: 'usage-panes',
			throttles: ['fast'],
			setup: openSeededChat,
			async act({ page, mark, start }) {
				const sheet = (title) => page.getByRole('dialog', { name: title, exact: true });
				const enter = async (title, row, pane) => {
					await sheet(title).locator(row).first().tap();
					await sheet(pane).waitFor({ timeout: 5000 });
					await page.waitForTimeout(500);
					const seen = await page.locator('.mcp').evaluate((el) => {
						const box = el.getBoundingClientRect();
						const controls = [...el.querySelectorAll('.pane :is(button, a), .mcp-head button')].map((c) => c.getBoundingClientRect());
						return { small: controls.filter((r) => Math.round(r.height) < 44 || Math.round(r.width) < 44).length, fits: box.top >= 0 && box.bottom <= innerHeight + 1 };
					});
					expect(seen.small === 0 && seen.fits, `${pane}: 44px targets, on the screen (${JSON.stringify(seen)})`);
				};
				await page.locator('[data-line="usage"]').tap();
				await sheet('Usage').waitFor({ timeout: 10_000 });
				await page.waitForTimeout(500);

				await mark('into Context and back by the arrow');
				await enter('Usage', '[data-pane="context"]', 'Context');
				await sheet('Context').getByRole('button', { name: 'Back', exact: true }).tap();
				await sheet('Usage').waitFor({ timeout: 5000 });
				await page.waitForTimeout(500);

				await mark('two panes in, and Back out of each');
				await enter('Usage', '[data-pane="all"]', 'All accounts');
				await enter('All accounts', '.account:has-text("Claude")', /^Claude/);
				for (const left of ['All accounts', 'Usage']) {
					await page.goBack();
					await sheet(left).waitFor({ timeout: 5000 });
					await page.waitForTimeout(500);
				}
				await page.goBack();
				await page.locator('.mcp.shown').waitFor({ state: 'hidden', timeout: 5000 });
				await page.waitForTimeout(300);
				expect(await page.locator('.composer-line [data-line="usage"]').isVisible(), 'still in the chat');
				expectSameBottom(start, await composerGeometry(page), 'after Usage');
			}
		},
		{
			// A desktop browser's window at phone width: the same sheet, under a mouse.
			name: 'usage-narrow-window',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await ctx.page.setViewportSize({ width: 390, height: 844 });
				await openSeededChat(ctx);
			},
			async act({ page, mark }) {
				const sheet = (title) => page.getByRole('dialog', { name: title, exact: true });
				await page.locator('[data-line="usage"]').click();
				await sheet('Usage').waitFor({ timeout: 10_000 });
				await page.waitForTimeout(500);

				await mark('the answer with 200% text at 320 px');
				await page.setViewportSize({ width: 320, height: 740 });
				const answer = await sheet('Usage').locator('.hero .big').evaluate((el) => {
					el.style.fontSize = `${parseFloat(getComputedStyle(el).fontSize) * 2}px`;
					const said = {};
					for (const words of [null, 'Not reported', 'Balance unavailable', '$123,456,789.00 left']) {
						const span = el.querySelector('span') ?? el;
						if (words) span.textContent = words;
						const range = document.createRange();
						range.selectNodeContents(span);
						said[span.textContent.trim()] = Math.round(range.getBoundingClientRect().right - el.closest('.pane').getBoundingClientRect().right);
					}
					return said;
				});
				expect(Object.values(answer).every((past) => past <= 0), `no answer runs past the sheet's edge (${JSON.stringify(answer)})`);

				await mark('an account\'s Hide and its link');
				await page.setViewportSize({ width: 390, height: 844 });
				await sheet('Usage').locator('[data-pane="all"]').click();
				// The signed-in plan: another journey may have left the Claude API key on.
				await sheet('All accounts').locator('.account[data-pane="plan"]').click();
				const meta = sheet(/^Claude/).locator('.meta :is(a, button)');
				await meta.first().waitFor({ timeout: 5000 });
				const heights = await meta.evaluateAll((all) => all.map((el) => Math.round(el.getBoundingClientRect().height)));
				expect(heights.length === 2 && heights.every((height) => height >= 44), `both are 44px high under a mouse (${heights})`);
			}
		},
		{
			name: 'menus-low-screen',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => openNewChat(ctx, { project: PROJECT }),
			async act({ page, status, mark }) {
				const size = page.viewportSize();
				// Every row, scrolled to within the menu alone, must take a tap.
				const expectReachable = async (what) => {
					await page.locator('.autocomplete-panel .autocomplete-item').first().waitFor({ timeout: 10_000 });
					await page.waitForTimeout(500);
					const seen = await page.evaluate(() => {
						const panel = document.querySelector('.autocomplete-panel');
						const list = panel.querySelector('.autocomplete-list');
						const missed = [...panel.querySelectorAll('.autocomplete-item')].filter((row) => {
							const box = list.getBoundingClientRect();
							let r = row.getBoundingClientRect();
							list.scrollTop += r.top < box.top ? r.top - box.top : Math.max(0, r.bottom - box.bottom);
							r = row.getBoundingClientRect();
							return !row.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
						}).map((row) => row.innerText);
						const r = panel.getBoundingClientRect();
						return { missed, top: Math.round(r.top), bottom: Math.round(r.bottom), vh: innerHeight };
					});
					expect(seen.missed.length === 0 && seen.top >= 0 && seen.bottom <= seen.vh, `${what}: every row can be reached (${JSON.stringify(seen)})`);
				};
				const clear = async () => {
					await page.keyboard.press('Escape');
					await composer(page).fill('');
					await page.locator('.autocomplete-panel').waitFor({ state: 'detached', timeout: 5000 });
				};
				const menus = async (where) => {
					await composer(page).tap();
					// What a keyboard leaves of the screen.
					await page.setViewportSize({ width: size.width, height: 390 });
					for (const [what, lines] of [['/', ['/']], ['@', ['@']], ['@ after a long draft', ['one', 'two', 'three', 'four', 'five', '@']]]) {
						await mark(`${where}: ${what}`);
						for (const [i, text] of lines.entries()) {
							if (i) await page.keyboard.press('Shift+Enter');
							await page.keyboard.type(text);
						}
						await expectReachable(`${where}, ${what}`);
						await clear();
					}
					await page.setViewportSize(size);
				};
				await menus('a new chat');
				await gotoApp(page, status, `/?session=${encodeURIComponent(seededChatId(status, 'other_project'))}`);
				await waitChatOpen(page, { messagesAtLeast: 2, hold: 500 });
				await menus('a chat under way');
			}
		},
		{
			name: 'new-chat-page',
			throttles: ['fast'],
			setup: (ctx) => openNewChat(ctx, { project: PROJECT }),
			async act({ page, mark, variant }) {
				const size = page.viewportSize();
				const fork = page.getByRole('switch', { name: 'Worktree' });
				const forked = () => fork.getAttribute('aria-checked').then((on) => on === 'true');
				const picked = () => page.locator('.project-names [aria-pressed="true"]').getAttribute('data-name');
				const touch = await page.context().newCDPSession(page);
				const drag = async (from, to) => {
					await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [from] });
					for (let i = 1; i <= 8; i++) await touch.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: from.x + ((to.x - from.x) * i) / 8, y: from.y + ((to.y - from.y) * i) / 8 }] });
					await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
					await page.waitForTimeout(700);
				};
				const place = (selector) => page.locator(selector).first().evaluate((el) => { const r = el.getBoundingClientRect(); return { top: Math.round(r.top), bottom: Math.round(r.bottom), left: Math.round(r.left) }; });
				// Names, words, line, branch, then the panel or the buttons: top to bottom, none over another.
				const expectStacked = async (where, last = '.send-cluster') => {
					await page.waitForTimeout(700);
					const names = ['.project-names', '.new-page .tiptap-editor', '.fork-line', '.where', last];
					const boxes = await Promise.all(names.map(place));
					// The branch's own 44px target reaches a little up into the line's box.
					for (let i = 1; i < boxes.length; i++) expect(boxes[i].top >= boxes[i - 1].bottom - 8, `${where}: ${names[i]} is under ${names[i - 1]} (${JSON.stringify(boxes)})`);
					return boxes;
				};

				await mark('the page at rest');
				expect((await page.locator('.composer-line').count()) === 0, 'no model, effort or usage on the page');
				await expectStacked('at rest');
				await mark('long words over a low screen');
				await composer(page).tap();
				const token = `tok-${uniq()}`;
				await page.keyboard.type(`${token} ${'and one more thing to keep in mind '.repeat(9)}`);
				await page.setViewportSize({ width: size.width, height: 420 });
				await expectStacked('with the keyboard up');
				await page.setViewportSize(size);
				await composer(page).fill(`${token} ${fakeAiTag(variant)}`.trim());

				await mark('swipe to the next project and back');
				const middle = Math.round(size.height * 0.75);
				await drag({ x: size.width - 60, y: middle }, { x: 60, y: middle });
				expect((await picked()) !== PROJECT, 'a swipe left picks the next project');
				await drag({ x: 60, y: middle }, { x: size.width - 60, y: middle });
				expect((await picked()) === PROJECT, 'and a swipe right goes back');

				await mark('the worktree by pull and by switch');
				await fork.waitFor({ timeout: 10_000 });
				const line = await place('.fork-line');
				const grip = { x: line.left + 200, y: line.top + 14 };
				await drag(grip, { x: grip.x, y: grip.y - 40 });
				expect(await forked(), 'pulling the line up forks it');
				await drag(grip, { x: grip.x, y: grip.y + 40 });
				expect(!(await forked()), 'pushing it down undoes that');
				await fork.tap();
				expect(await forked(), 'the switch does the same');

				await mark('the branch list, the panel, and Back out of each');
				const list = page.getByRole('dialog', { name: 'Worktree branch' });
				await page.getByRole('button', { name: /^Worktree branch:/ }).tap();
				await list.waitFor({ timeout: 5000 });
				await page.waitForTimeout(500);
				await page.goBack();
				await list.waitFor({ state: 'detached', timeout: 5000 });
				await openChatSetup(page);
				for (const setting of ['model', 'usage', 'permissions', 'away']) expect((await composerPanel(page).locator(`[data-setting="${setting}"]`).count()) === 1, `the panel has ${setting}`);
				await expectStacked('with the panel open', '.composer-panel');
				await page.goBack();
				await composerPanel(page).waitFor({ state: 'hidden', timeout: 5000 });
				await waitChat(page, { surface: 'new' });

				await mark('start on the picked branch, in its worktree');
				await page.getByRole('button', { name: /^Worktree branch:/ }).tap();
				await list.getByRole('button', { name: /^feature\/second local/ }).tap();
				await page.getByRole('button', { name: 'Worktree branch: a new branch from feature/second' }).waitFor({ timeout: 10_000 });
				await sendButton(page).tap();
				await waitTurnSettled(page, { text: `You said: “${token}`, messagesAtLeast: 2 });
				expect((await countUserRows(page, token)) === 1, 'the message shows once');
				const stored = await api(page, 'GET', `/sessions/${await chatIdByToken(page, token)}`);
				const branch = stored.branch;
				expect(branch && !['main', 'feature/second'].includes(branch), `the chat is on a new branch (${branch})`);
			}
		},
		{
			name: 'new-chat-fit',
			viewports: ['phone'],
			throttles: ['fast'],
			async setup(ctx) {
				if (!mobileShell) return openNewChat(ctx, { project: PROJECT });
				await gotoApp(ctx.page, ctx.status, '/mobile/');
				await startPhoneChat(ctx.page);
				await pickProject(ctx.page, PROJECT);
			},
			async act({ page, mark }) {
				const size = page.viewportSize();
				const fork = page.getByRole('switch', { name: 'Worktree' });
				await fork.waitFor({ timeout: 10_000 });
				if ((await fork.getAttribute('aria-checked')) !== 'true') await fork.tap();
				const from = page.locator('.where .where-branch .where-tok > span:not(.branch-pending)');
				await from.waitFor({ timeout: 10_000 });
				const row = (worker, branch) => page.evaluate(([worker, branch]) => {
					const name = document.querySelector('.where-worker > span');
					const from = document.querySelector('.where .where-branch .where-tok > span');
					// The text nodes themselves: Svelte keeps updating them.
					name.firstChild.data = worker;
					from.firstChild.data = branch;
					const all = [...document.querySelectorAll('.where .where-tok')].map((el) => { const r = el.getBoundingClientRect(); return { top: Math.round(r.top), left: Math.round(r.left), right: Math.round(r.right), h: Math.round(r.height) }; });
					return { all, cut: [name, from].map((el) => el.scrollWidth > el.clientWidth), vw: innerWidth };
				}, [worker, branch]);
				const expectOneRow = (seen, where) => expect(seen.all.length === 3 && seen.all.every((t, i) => t.top === seen.all[0].top && t.h >= 44 && t.right <= seen.vw && (!i || t.left >= seen.all[i - 1].right + 8)), `${where}: worker, worktree and branch on one row (${JSON.stringify(seen)})`);
				await mark('where it works, on one row');
				for (const width of [412, 390, 360, 320]) {
					await page.setViewportSize({ width, height: size.height });
					await page.waitForTimeout(300);
					const usual = await row('Sandbox-PC', 'From main');
					expectOneRow(usual, `${width} px`);
					if (width >= 360) expect(!usual.cut.includes(true), `${width} px: neither name is cut (${JSON.stringify(usual)})`);
					expectOneRow(await row('workshop-desktop-two', 'From feature/a-long-branch-name'), `${width} px, long names`);
				}
				// A web window this wide is the desktop's page.
				if (mobileShell) {
					await mark('beside the panel, on its side');
					await openChatSetup(page);
					// In a lower one the panel covers the words, and its last setting can be reached.
					for (const [width, height, text] of [[412, 254, ''], [412, 280, ''], [412, 320, ''], [412, 380, ''], [320, 390, '200%']]) {
						await page.setViewportSize({ width, height });
						await page.evaluate((text) => { document.documentElement.style.fontSize = text; }, text);
						await row('workshop-desktop-two', 'From feature/a-long-branch-name');
						await page.waitForTimeout(700);
						const seen = await composerPanel(page).evaluate((panel) => {
							const inner = panel.querySelector('.inner');
							const takesTap = (setting, scroll) => {
								inner.scrollTop = scroll;
								const el = panel.querySelector(`[data-setting="${setting}"]`);
								const r = el.getBoundingClientRect();
								return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
							};
							const { top, height } = panel.getBoundingClientRect();
							const page = panel.closest('.chat-island').getBoundingClientRect();
							return { panel: Math.round(height), above: Math.round(page.top - top), first: takesTap('model', 0), last: takesTap('away', inner.scrollHeight) };
						});
						expect(seen.panel >= 120 && seen.above <= 0 && seen.first && seen.last, `${width}×${height} ${text}: the panel is open and its settings take a tap (${JSON.stringify(seen)})`);
					}
					await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
					// The second is a split screen: wider than high, and too narrow for two halves.
					for (const [width, height] of [[568, 320], [412, 420]]) {
						await page.setViewportSize({ width, height });
						await page.waitForTimeout(700);
						expectOneRow(await row('workshop-desktop-two', 'From feature/a-long-branch-name'), `${width}×${height} with the panel`);
						const [where, panel, buttons] = await page.evaluate(() => ['.where', '.composer-panel', '.send-cluster'].map((s) => { const r = document.querySelector(s).getBoundingClientRect(); return { top: Math.round(r.top), bottom: Math.round(r.bottom), left: Math.round(r.left), right: Math.round(r.right) }; }));
						expect((panel.right <= where.left || panel.top >= where.bottom - 8) && panel.bottom <= buttons.top + 8 && panel.bottom - panel.top >= 88, `${width}×${height}: the panel is clear of the row and the buttons (${JSON.stringify({ where, panel, buttons })})`);
					}
					await page.setViewportSize({ width: 360, height: size.height });
					await closeChatSetup(page, true);
				}
				await page.setViewportSize({ width: 360, height: size.height });
				await mark('a long name in the list');
				await page.getByRole('button', { name: /^Worktree branch:/ }).tap();
				const listed = page.getByRole('dialog', { name: 'Worktree branch' }).getByRole('button', { name: /^feature\/second local/ }).locator('.branch-item-name');
				await listed.waitFor({ timeout: 5000 });
				const whole = await listed.evaluate((el) => { el.firstChild.data = 'feature/checkout-permissions-for-every-worker-v2'; return el.scrollWidth <= el.clientWidth && getComputedStyle(el).whiteSpace !== 'nowrap'; });
				expect(whole, 'the list says a long branch name in full');
				await page.goBack();
				await page.getByRole('dialog', { name: 'Worktree branch' }).waitFor({ state: 'detached', timeout: 5000 });
				await mark('200% text');
				await page.setViewportSize({ width: 360, height: size.height });
				await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
				await page.waitForTimeout(300);
				const large = await row('Sandbox', 'From main');
				expect(large.all.at(-1).top > large.all[0].top && large.all.every((t) => t.right <= large.vw) && !large.cut[1], `200% text: the branch has a row of its own, uncut (${JSON.stringify(large)})`);
				await page.evaluate(() => { document.documentElement.style.fontSize = ''; });

				// This browser hides every bar, so the test reads what would draw one: a box
				// that scrolls, and the bar app.css styles for browsers without `scrollbar-width`.
				await mark('no scrollbar while the words grow');
				const seen = [];
				// Around the height where the fourth large line misses by a pixel or two.
				const measure = async (height) => {
					await page.waitForTimeout(60);
					seen.push(await page.locator('.new-page .tiptap-editor').evaluate((el, height) => ({ height, over: el.scrollHeight - el.clientHeight, bar: getComputedStyle(el, '::-webkit-scrollbar').display !== 'none', fades: el.hasAttribute('data-more'), scrolls: getComputedStyle(el).overflowY === 'auto' }), height));
				};
				await composer(page).tap();
				for (let height = mobileShell ? 459 : 500; height <= 580; height += 8) {
					await page.setViewportSize({ width: 360, height });
					await page.keyboard.press('ControlOrMeta+A');
					await page.keyboard.press('Backspace');
					await page.waitForTimeout(700);
					for (const more of ['I would like to know how the page wraps on a phone', ' and', ' what', ' we', ' can do about it when there is']) {
						await page.keyboard.type(more);
						await measure(height);
					}
				}
				await page.keyboard.type(' much more to say than fits in the room there is above the line,'.repeat(4));
				await measure(580);
				expect(!seen.some((s) => s.bar), 'an older browser draws no bar beside the words');
				const missed = seen.filter((s) => s.over > 0 && s.over <= 4);
				expect(missed.length > 0 && missed.every((s) => !s.scrolls), `a line that misses by a few pixels is nothing to scroll to (${JSON.stringify(missed)})`);
				expect(seen.filter((s) => s.over > 4).length > 0 && seen.filter((s) => s.over > 4).every((s) => s.fades && s.scrolls), 'words past their room still scroll');
				await page.setViewportSize(size);
				await page.keyboard.press('ControlOrMeta+A');
				await page.keyboard.press('Backspace');
			}
		},
		{
			name: 'new-chat-needs-agent',
			viewports: ['phone'],
			throttles: ['fast'],
			async setup({ page, status }) {
				// A user with no saved agent pick (the seed saves one for everybody).
				await withoutSavedAgentPick(page);
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
				await page.waitForTimeout(1000);
			},
			async act({ page, mark, variant }) {
				const token = `tok-${uniq()}`;
				const text = `no agent yet ${token} ${fakeAiTag(variant)}`.trim();
				await mark('type without an agent');
				// The seed has several agents, so none is picked for the user:
				// Send waits, and a note under the words says why before any tap
				// (not a toast after one).
				await composer(page).tap();
				await page.keyboard.type(text);
				const reason = page.locator('.new-chat-start [data-agent-requirement]');
				await reason.waitFor({ timeout: 5000 });
				const said = (await reason.innerText()).trim();
				expect(said === 'Choose an agent to send', `the note says why Send waits (${JSON.stringify(said)})`);
				// Readable, not just in the DOM: whole, on screen, clear of the card.
				const fit = await reason.evaluate((button) => {
					const r = button.getBoundingClientRect();
					const row = document.querySelector('.send-cluster').getBoundingClientRect();
					return { clipped: button.scrollWidth > button.clientWidth + 1, left: Math.round(r.left), right: Math.round(r.right), bottom: Math.round(r.bottom), vw: innerWidth, rowTop: Math.round(row.top) };
				});
				expect(!fit.clipped && fit.left >= -1 && fit.right <= fit.vw + 1 && fit.bottom <= fit.rowTop, `the reason is shown whole (${JSON.stringify(fit)})`);
				expect(await sendButton(page).isDisabled(), 'Send waits for an agent');
				await waitChat(page, { surface: 'new', messages: '0' });

				await mark('pick an agent and send');
				// The note opens the choice it asks for.
				await reason.tap();
				const agents = page.getByRole('menu', { name: 'Agent selection' });
				await agents.getByRole('button', { name: AGENT, exact: true }).tap({ timeout: 10_000 });
				await reason.waitFor({ state: 'detached', timeout: 5000 });
				await page.locator('.mcp.shown').waitFor({ state: 'hidden', timeout: 5000 });
				await closeChatSetup(page, true);
				expect((await composer(page).innerText()).includes(token), 'the typed text is kept');
				await sendButton(page).tap();
				await waitTurnSettled(page, { text: `You said: “no agent yet ${token}`, messagesAtLeast: 2 });
				expect((await countUserRows(page, token)) === 1, 'the message shows once');
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
