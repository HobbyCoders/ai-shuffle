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
//   sheets               Model, Permissions, Context and usage and Setup: each opens
//                        from its own control, fits the screen and closes with Escape
//                        without moving the composer; a name opens its Setup page
//   line-names           a chat with a project and a branch: nothing on the line
//                        overlaps down to 320 px, and the branch shortens before
//                        the project does
//   new-chat-needs-agent several agents, none picked: Send waits and the agent
//                        word says why before any tap; pick one, send, text kept
import { fakeAiTag, runJourney } from './runner.mjs';
import {
	composer,
	countUserRows,
	expect,
	gotoApp,
	pickAgent,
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
			name: 'sheets',
			throttles: ['fast'],
			setup: openSeededChat,
			async act({ page, mark, start }) {
				const bar = page.locator('.mobile-composer-controls');
				const line = page.locator('.composer-context-line');
				const shown = page.locator('.mcp.shown');
				// The sheet's box against the screen, once its slide has finished.
				const sheetBox = () => shown.evaluate(async (sheet) => {
					await Promise.all(sheet.getAnimations().map((animation) => animation.finished.catch(() => {})));
					const r = sheet.getBoundingClientRect();
					return { left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top), bottom: Math.round(r.bottom), vw: innerWidth, vh: innerHeight };
				});
				const closeSheet = async (what) => {
					await page.keyboard.press('Escape');
					await shown.waitFor({ state: 'hidden', timeout: 5000 });
					await page.waitForTimeout(300);
					expectSameBottom(start, await composerGeometry(page), `after ${what} closed`);
				};
				const sheets = [
					['Model', bar.locator('[data-cell="model"]')],
					['Permissions', bar.locator('[data-cell="access"]')],
					['Context and usage', bar.locator('[data-cell="usage"] button').first()],
					['Setup', line.locator('[data-controls-trigger]')]
				];
				for (const [title, opener] of sheets) {
					await mark(`open ${title}`);
					await opener.tap();
					const sheet = page.getByRole('dialog', { name: title, exact: true });
					await sheet.waitFor({ timeout: 10_000 });
					expect((await shown.count()) === 1, `${title}: one sheet is open, not two`);
					const box = await sheetBox();
					expect(
						box.left >= -1 && box.right <= box.vw + 1 && box.top >= -1 && box.bottom <= box.vh + 1,
						`${title}: the sheet fits the screen (${JSON.stringify(box)})`
					);
					expect((await sheet.getByRole('heading', { name: title, exact: true, level: 2 }).count()) === 1, `${title}: the sheet says what it is`);
					expectSameBottom(start, await composerGeometry(page), `with ${title} open`);
					await closeSheet(title);
				}

				await mark('a name opens its Setup page');
				// Each name on the line is its own way in: the sheet opens on that
				// selector, and Escape leaves the whole sheet in at most two steps.
				await line.locator('.ccl-btn[data-row]').first().tap();
				const setup = page.locator('.mcp.shown[data-sheet="setup"]');
				await setup.waitFor({ timeout: 10_000 });
				for (let press = 0; press < 3 && (await setup.isVisible()); press++) {
					await page.keyboard.press('Escape');
					await setup.waitFor({ state: 'hidden', timeout: 2000 }).catch(() => {});
				}
				expect(!(await setup.isVisible()), 'Escape closes the Setup sheet opened from a name');
				await page.waitForTimeout(300);
				expectSameBottom(start, await composerGeometry(page), 'after the name sheet closed');
			}
		},
		{
			name: 'line-names',
			viewports: ['phone'],
			throttles: ['fast'],
			setup: (ctx) => openSeededChat(ctx, 'worktree'),
			async act({ page, mark }) {
				// Every box on the line in reading order, and which names are cut.
				const lineOf = () => page.evaluate(() => {
					const line = document.querySelector('.composer-context-line');
					const boxes = [...line.querySelectorAll('.ccl-tool, .ccl-btn[data-row], .ccl-setup')]
						.filter((el) => el.getClientRects().length > 0)
						.map((el) => {
							const r = el.getBoundingClientRect();
							const text = el.querySelector('.ccl-part');
							return {
								what: el.dataset.row ?? (el.classList.contains('ccl-setup') ? 'setup' : 'tool'),
								left: Math.round(r.left), right: Math.round(r.right),
								cut: text ? text.scrollWidth > text.clientWidth + 1 : false
							};
						});
					return { boxes, vw: innerWidth };
				});
				const expectOrdered = ({ boxes, vw }, where) => {
					expect(boxes.some((box) => box.what === 'project') && boxes.some((box) => box.what === 'branch'), `${where}: the line names the project and the branch (${JSON.stringify(boxes)})`);
					expect(boxes[0].left >= -1 && boxes.at(-1).right <= vw + 1, `${where}: the line fits the screen (${JSON.stringify(boxes)})`);
					for (let i = 1; i < boxes.length; i++) {
						expect(boxes[i].left >= boxes[i - 1].right - 1, `${where}: ${boxes[i - 1].what} and ${boxes[i].what} do not overlap (${JSON.stringify(boxes)})`);
					}
					const cut = (what) => boxes.find((box) => box.what === what)?.cut;
					expect(!cut('project') || cut('branch'), `${where}: the branch shortens before the project (${JSON.stringify(boxes)})`);
				};
				await mark('the line at this size');
				expectOrdered(await lineOf(), 'at this size');
				await mark('the line at 320 px');
				const size = page.viewportSize();
				await page.setViewportSize({ width: 320, height: size.height });
				await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
				expectOrdered(await lineOf(), 'at 320 px');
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
				// Send waits, and the agent word under the composer says why
				// before any tap (not a toast after one).
				await composer(page).tap();
				await page.keyboard.type(text);
				const reason = page.locator('.composer-context-line [data-agent-requirement]');
				await reason.waitFor({ timeout: 5000 });
				const said = (await reason.innerText()).trim();
				expect(said === 'Choose an agent to send', `the agent word says why Send waits (${JSON.stringify(said)})`);
				// Readable, not just in the DOM: no ellipsis, on screen, clear of
				// Setup. Then on a line squeezed narrower than any supported
				// phone (the room a long project name and a picked worker leave).
				const fitOf = () => reason.evaluate((button) => {
					const text = button.querySelector('.ccl-part');
					const r = button.getBoundingClientRect();
					const controls = document.querySelector('.composer-context-line .ccl-setup')?.getBoundingClientRect();
					return {
						clipped: text.scrollWidth > text.clientWidth + 1,
						left: Math.round(r.left), right: Math.round(r.right), vw: innerWidth,
						controlsLeft: controls ? Math.round(controls.left) : null
					};
				});
				const expectWhole = (fit, where) => expect(
					!fit.clipped && fit.left >= -1 && fit.right <= fit.vw + 1 && (fit.controlsLeft === null || fit.right <= fit.controlsLeft + 1),
					`the reason is shown whole ${where} (${JSON.stringify(fit)})`
				);
				expectWhole(await fitOf(), 'at this size');
				const size = page.viewportSize();
				await page.setViewportSize({ width: 300, height: size.height });
				await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
				expectWhole(await fitOf(), 'on a 300 px line');
				await page.setViewportSize(size);
				expect(await sendButton(page).isDisabled(), 'Send waits for an agent');
				await waitChat(page, { surface: 'new', messages: '0' });

				await mark('pick an agent and send');
				const hero = page.getByRole('region', { name: 'New chat' });
				await pickAgent(page, hero);
				expect((await reason.count()) === 0, 'the reason goes once an agent is picked');
				expect((await composer(page).innerText()).includes(token), 'the typed text is kept');
				await sendButton(page).tap();
				await waitTurnSettled(page, { text: `You said: “no agent yet ${token}`, messagesAtLeast: 2 });
				expect((await countUserRows(page, token)) === 1, 'the message shows once');
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
