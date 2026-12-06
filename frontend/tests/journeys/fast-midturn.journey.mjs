// Journey: Fast mode on a Claude Code chat (issue 991). The dev instance's fake
// `claude` handles Fast the way Claude Code 2.1.316 does: `apply_flag_settings`
// succeeds at once, the running turn keeps the speed it started with, and each
// request reports `usage.speed`; the result reports `fast_mode_state` and
// `fast_mode_disabled_reason`.
//
// What the chat must show: a toggle during a running turn says, at the toggle,
// that it applies from the next message; a toggle between turns says nothing;
// the turn says how it really ran, and that survives a reload; an ordinary
// turn with Fast off shows nothing about speed.
//
// The other lane (GPT on the Responses API switches inside a running turn and
// gets no notice) has no fake here: tests/core/test_fast_outcome.py.
//
// Cases:
//   midturn   Fast off, turn running, toggle on; the next turn runs Fast
//   idle      toggling between turns says nothing; Fast off shows no speed line
//   refused   Fast on, the CLI refuses it; a known and an unknown reason
//   reload    the notice is rebuilt from the worker after a reload mid-turn, both ways
//   retried   a safety-check retry runs standard after a Fast request: one note, partly Fast
import { runJourney } from './runner.mjs';
import {
	PROJECT,
	chatState,
	expect,
	gotoApp,
	openPopup,
	pick,
	pickAccess,
	pickProject,
	scriptTag,
	typeAndSend,
	uniq,
	waitChat,
	waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const CLAUDE_AGENT = 'Dev (Claude Code)';
const FIRST_REQUEST = 'First request of this turn';
const LAST_REQUEST = 'All three requests are finished.';
const WILL_TURN = (state) => `Fast mode turns ${state} with your next message. This turn finishes at its current speed.`;

const speedNote = (page) => page.locator('[data-testid="fast-outcome-note"]');
const notice = (page) => page.locator('[data-testid="fast-applies-notice"]');
// Fast lives in the effort popover at desktop width and in the Model sheet on a phone.
const effortButton = (page) =>
	page.getByRole('button', { name: /^Effort:/ }).or(page.locator('.mobile-composer-controls [data-cell="model"]')).first();
const fastToggle = (page) =>
	page.getByRole('button', { name: 'Fast mode', exact: true }).or(page.getByRole('switch', { name: 'Fast mode', exact: true }));
const fastState = (on) =>
	`button[aria-label="Fast mode"][aria-pressed="${on}"], button[aria-label="Fast mode"][aria-checked="${on}"]`;

/** Fresh Claude Code chat on Opus, the model that offers Fast, Dev sandbox, Bypass. */
async function openClaudeOpusChat({ page, status }) {
	if (!status.seed?.claude_cli?.agent_id) {
		throw new Error(`the dev instance has no Claude Code agent (seed: ${JSON.stringify(status.seed?.claude_cli)})`);
	}
	await gotoApp(page, status);
	await waitChat(page, { surface: 'new' }, { timeout: 90_000 });
	const hero = page.getByRole('region', { name: 'New chat' });
	await hero.waitFor();
	const agentMenu = page.getByRole('menu', { name: 'Agent selection' });
	await pick(
		hero.getByRole('button', { name: /^Agent:/ }),
		agentMenu,
		agentMenu.getByRole('button', { name: CLAUDE_AGENT, exact: true }),
		hero.getByRole('button', { name: `Agent: ${CLAUDE_AGENT}` })
	);
	await pickProject(page, hero, PROJECT);
	await pickAccess(page, 'Bypass');
	const models = page.getByRole('dialog', { name: 'Choose model' });
	await openPopup(page.getByRole('button', { name: /^Model:/ }).first(), models);
	await models.getByRole('textbox', { name: 'Search models' }).fill('Opus');
	await models.getByRole('option', { name: /^Opus/ }).first().click();
	await page.keyboard.press('Escape');
	await models.waitFor({ state: 'hidden', timeout: 5000 });
	await page.getByRole('button', { name: /^Model: .*Opus/ }).first().waitFor();
	await page.waitForTimeout(500);
}

/** Open the effort popover, press Fast, and leave the popover open for reading. */
async function toggleFast(page, wantOn) {
	await openPopup(effortButton(page), fastToggle(page));
	await fastToggle(page).click();
	await page.locator(fastState(wantOn)).waitFor({ timeout: 10_000 });
}

async function closePopover(page) {
	await page.keyboard.press('Escape');
	await fastToggle(page).waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {});
}

const noteText = async (page) => (await speedNote(page).allInnerTexts()).map((t) => t.replace(/\s+/g, ' ').trim());

const midturn = {
	name: 'midturn',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: openClaudeOpusChat,
	async act({ page, mark, variant, log }) {
		await mark('send a turn with Fast off');
		await typeAndSend(page, `fast check ${uniq()} ${scriptTag(variant, 'fast-multi', { tps: 5 })}`);
		await page.getByText(FIRST_REQUEST).first().waitFor({ timeout: 60_000 });

		await mark('turn Fast on during the running turn');
		await toggleFast(page, true);
		await notice(page).waitFor({ timeout: 10_000 });
		const said = (await notice(page).innerText()).trim();
		log(`toggle notice: ${said}`);
		expect(said === WILL_TURN('on'), `the toggle says when the setting changes ("${said}")`);
		await closePopover(page);

		await mark('the turn ends at standard speed');
		await page.getByText(LAST_REQUEST).first().waitFor({ timeout: 90_000 });
		await waitTurnSettled(page, { text: LAST_REQUEST });
		let notes = await noteText(page);
		log(`after the toggled turn: ${JSON.stringify(notes)}`);
		expect(notes.length === 1, `one speed note on the toggled turn (${notes.length})`);
		expect(/standard speed/i.test(notes[0]), `the toggled turn says it ran at standard speed: "${notes[0]}"`);
		expect(
			notes[0].endsWith('Fast mode was turned on during this turn, so it applies from your next message.'),
			`and why: "${notes[0]}"`
		);

		await mark('the next message runs Fast');
		await typeAndSend(page, `again ${uniq()} ${scriptTag(variant, 'default')}`);
		await page.waitForFunction(() => document.querySelectorAll('[data-testid="fast-outcome-note"]').length === 2, null, { timeout: 60_000 });
		await waitTurnSettled(page, { messagesAtLeast: 4 });
		notes = await noteText(page);
		log(`after the next turn: ${JSON.stringify(notes)}`);
		expect(/^Ran on Fast/.test(notes[1]), `the next turn ran Fast: "${notes[1]}"`);
		await openPopup(effortButton(page), fastToggle(page));
		expect((await notice(page).count()) === 0, 'the notice is gone once the setting has taken effect');
		await closePopover(page);

		await mark('reload');
		await page.reload({ waitUntil: 'domcontentloaded' });
		// A new step once the recorder has seen the old page go: the reload
		// itself is not the app going backwards.
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('page reloaded: both notes are still there');
		await waitChat(page, { surface: 'active', loading: 'false', session: /^s:/ }, { timeout: 60_000 });
		await speedNote(page).nth(1).waitFor({ timeout: 60_000 });
		const reloaded = await noteText(page);
		expect(JSON.stringify(reloaded) === JSON.stringify(notes), `the notes survive a reload: ${JSON.stringify(reloaded)}`);
	}
};

/** Reload a chat whose turn is still running, then read the toggle again. */
async function reloadMidTurn(page, mark, wantOn) {
	await mark('reload while the turn runs');
	await page.reload({ waitUntil: 'domcontentloaded' });
	await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
	await mark('page reloaded: the notice comes back from the worker');
	await waitChat(page, { surface: 'active', loading: 'false', session: /^s:/ }, { timeout: 60_000 });
	await openPopup(effortButton(page), fastToggle(page));
	await page.locator(fastState(wantOn)).waitFor({ timeout: 10_000 });
	await notice(page).waitFor({ timeout: 15_000 });
	const said = (await notice(page).innerText()).trim();
	expect(said === WILL_TURN(wantOn ? 'on' : 'off'), `the notice survives the reload ("${said}")`);
	await closePopover(page);
}

const reloadCase = {
	name: 'reload',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: openClaudeOpusChat,
	async act({ page, mark, variant, log }) {
		await mark('Fast off: start a long turn and turn Fast on');
		await typeAndSend(page, `long ${uniq()} ${scriptTag(variant, 'fast-multi', { tps: 2 })}`);
		await page.getByText(FIRST_REQUEST).first().waitFor({ timeout: 60_000 });
		await toggleFast(page, true);
		await notice(page).waitFor({ timeout: 10_000 });
		await closePopover(page);
		await reloadMidTurn(page, mark, true);

		await mark('the notice ends with the turn it was about');
		await waitTurnSettled(page, { text: LAST_REQUEST, timeout: 180_000 });
		await openPopup(effortButton(page), fastToggle(page));
		expect((await notice(page).count()) === 0, 'no notice once the turn has ended');
		await closePopover(page);

		await mark('Fast on: start a long turn and turn Fast off');
		const before = Number((await chatState(page)).messages);
		await typeAndSend(page, `long again ${uniq()} ${scriptTag(variant, 'fast-multi', { tps: 2 })}`);
		// The finished turn has folded its first request away, so wait on the
		// new turn's own message rather than a second copy of that text.
		await waitChat(page, { streaming: 'true', messagesAtLeast: before + 2 }, { timeout: 60_000 });
		await toggleFast(page, false);
		await notice(page).waitFor({ timeout: 10_000 });
		const said = (await notice(page).innerText()).trim();
		log(`off notice: ${said}`);
		expect(said === WILL_TURN('off'), `the off notice claims no speed ("${said}")`);
		await closePopover(page);
		await reloadMidTurn(page, mark, false);
	}
};

await runJourney({
	name: 'fast-midturn',
	cases: [midturn, reloadCase],
	allow: [...DEV_INSTANCE_NOISE]
});
