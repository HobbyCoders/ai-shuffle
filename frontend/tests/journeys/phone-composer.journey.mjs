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
//   setup-sheet          Setup opens from its word, fits the screen and closes with
//                        Escape without moving the composer
//   one-control-row      attach, the tools, Setup, the mic and one circle share one
//                        row: 44px targets, nothing overlaps, down to 320 px, and
//                        typing swaps the circle without moving anything
//   new-chat-needs-agent several agents, none picked: Send waits and a note under
//                        the words says why before any tap; pick one, send, text kept
import { fakeAiTag, runJourney } from './runner.mjs';
import {
	AGENT,
	composer,
	countUserRows,
	expect,
	gotoApp,
	seededChatId,
	sendButton,
	uniq,
	waitChat,
	waitChatOpen,
	waitTurnSettled,
	withoutSavedAgentPick
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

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
			name: 'setup-sheet',
			throttles: ['fast'],
			setup: openSeededChat,
			async act({ page, mark, start }) {
				const shown = page.locator('.mcp.shown');
				await mark('open Setup');
				await page.locator('.composer-context-line [data-controls-trigger]').tap();
				const sheet = page.getByRole('dialog', { name: 'Setup', exact: true });
				await sheet.waitFor({ timeout: 10_000 });
				expect((await shown.count()) === 1, 'one sheet is open, not two');
				// The sheet's box against the screen, once its slide has finished.
				const box = await shown.evaluate(async (el) => {
					await Promise.all(el.getAnimations().map((animation) => animation.finished.catch(() => {})));
					const r = el.getBoundingClientRect();
					return { left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top), bottom: Math.round(r.bottom), vw: innerWidth, vh: innerHeight };
				});
				expect(
					box.left >= -1 && box.right <= box.vw + 1 && box.top >= -1 && box.bottom <= box.vh + 1,
					`the sheet fits the screen (${JSON.stringify(box)})`
				);
				expect((await sheet.getByRole('heading', { name: 'Setup', exact: true, level: 2 }).count()) === 1, 'the sheet says what it is');
				expectSameBottom(start, await composerGeometry(page), 'with Setup open');
				await page.keyboard.press('Escape');
				await shown.waitFor({ state: 'hidden', timeout: 5000 });
				await page.waitForTimeout(300);
				expectSameBottom(start, await composerGeometry(page), 'after Setup closed');
			}
		},
		{
			name: 'one-control-row',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => openSeededChat(ctx, 'worktree'),
			async act({ page, mark }) {
				// Every control in the row, in reading order.
				const rowOf = () => page.evaluate(() => {
					const card = document.querySelector('.phone-composer .chat-island');
					const targets = [...card.querySelectorAll('.composer-attach, .ccl-tool, .ccl-setup, .voice-btn, .send-btn, .call-circle, .stop-btn')]
						.filter((el) => el.getClientRects().length > 0)
						.map((el) => {
							const r = el.getBoundingClientRect();
							return { what: el.className.split(' ')[0], left: Math.round(r.left), right: Math.round(r.right), mid: Math.round((r.top + r.bottom) / 2), w: Math.round(r.width), h: Math.round(r.height) };
						})
						.sort((a, b) => a.left - b.left);
					return { targets, vw: innerWidth, setup: card.querySelector('.ccl-setup')?.getAttribute('aria-label') ?? '' };
				});
				const expectOneRow = ({ targets, vw, setup }, where) => {
					const seen = JSON.stringify(targets);
					expect(targets[0]?.what === 'composer-attach', `${where}: attach leads the row (${seen})`);
					expect(targets.at(-2)?.what === 'voice-btn', `${where}: the mic, then one circle, end the row (${seen})`);
					expect(targets.filter((t) => ['send-btn', 'call-circle', 'stop-btn'].includes(t.what)).length === 1, `${where}: one circle (${seen})`);
					expect(setup.includes('branch '), `${where}: Setup's name carries the branch (${JSON.stringify(setup)})`);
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
				const rest = await rowOf();
				expectOneRow(rest, 'at this size');
				await mark('type a word');
				await composer(page).tap();
				await page.keyboard.type('Hi');
				await page.waitForTimeout(400);
				const typed = await rowOf();
				expectOneRow(typed, 'with a draft');
				expect(typed.targets.at(-1).what === 'send-btn', 'the circle is Send');
				expect(JSON.stringify(typed.targets.map((t) => t.left)) === JSON.stringify(rest.targets.map((t) => t.left)), 'the circle changed in place: nothing moved sideways');
				await composer(page).fill('');
				await mark('the row at 320 px');
				const size = page.viewportSize();
				await page.setViewportSize({ width: 320, height: size.height });
				await page.waitForTimeout(400);
				expectOneRow(await rowOf(), 'at 320 px');
				await page.setViewportSize(size);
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
					const row = document.querySelector('.composer-context-line').getBoundingClientRect();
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
				expect((await composer(page).innerText()).includes(token), 'the typed text is kept');
				await sendButton(page).tap();
				await waitTurnSettled(page, { text: `You said: “no agent yet ${token}`, messagesAtLeast: 2 });
				expect((await countUserRows(page, token)) === 1, 'the message shows once');
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
