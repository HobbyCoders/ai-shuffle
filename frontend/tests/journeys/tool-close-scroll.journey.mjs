// Journey: opening a row in the transcript, scrolling into it and closing it
// again leaves the chat as it was. Every bit of room the open row took is given
// back, the latest prompt is back at the top, and the row the reader pressed
// stays under their pointer.
//
// Cases:
//   settled   a finished turn shorter than the view: one tool card, then the
//             whole work log closed from its last line, scrolled to the end
//   earlier   a work log in an older turn: closing it does not jump turns
//   streaming a live turn: a fold opened and closed mid-reply goes back to
//             following the reply; once settled, closing the log from below the
//             long reply keeps the reader at the end of it
//   docked    the same mid-reply with a queued message docked under the reply,
//             over a phone's bottom safe area
//   docked-call   over a floating call dock instead (its height
//             is set by hand)
//   docked-above  docked, after scrolling up into the turn before: closing the
//             row leaves the reader there

import { runJourney } from './runner.mjs';
import { PROJECT, SEEDED, expect, homeBar, openFromSidebar, openNewChat, pickAccess, showSidebar, typeAndSend, uniq, waitChat, waitChatOpen, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const LOG = '[role="log"][aria-label="Conversation messages"]';
/** Where a resting chat puts the latest prompt: 16px under the title's strip (56px), a little more right after a send. */
const PROMPT_REST = 90;

/** What the reader sees, in px from the top of the transcript's view. */
const read = (page) => page.evaluate((selector) => {
	const log = document.querySelector(selector);
	const top = log.getBoundingClientRect().top;
	const prompt = [...log.querySelectorAll('[data-user-turn-id]')].at(-1);
	return {
		scroll: Math.round(log.scrollTop), height: log.scrollHeight, view: log.clientHeight,
		prompt: Math.round(prompt.getBoundingClientRect().top - top),
		contentEnd: Math.round(log.querySelector('.transcript-tail-spacer').getBoundingClientRect().top - top)
	};
}, LOG);
const topOf = (page, control) => control.evaluate((el, selector) =>
	Math.round(el.getBoundingClientRect().top - document.querySelector(selector).getBoundingClientRect().top), LOG);
const settle = (page) => page.waitForTimeout(500);
const workLog = (page) => page.getByRole('region', { name: 'Work log' }).last();
const openLog = (region) => region.getByRole('button', { name: /^Show work details/ });
const closeLogAtEnd = (region) => region.getByRole('button', { name: /^Hide work details/ }).last();
const card = (region, command) => region.getByRole('button', { name: `Bash: ${command}. Complete`, exact: true });

async function wheel(page, y) {
	// Beside the rows: over an open card the wheel scrolls the card's own output.
	const box = await page.locator(LOG).boundingBox();
	await page.mouse.move(box.x + box.width - 6, box.y + box.height / 2);
	await page.mouse.wheel(0, y);
	await settle(page);
}
async function press(page, control) {
	await control.click();
	await settle(page);
}

/** Open a chat again by the token in its first prompt, which names its sidebar row. */
async function reopen(page, token) {
	await (await showSidebar(page)).getByRole('group', { name: new RegExp(token) }).getByRole('button').first().click();
}

async function chatWithTallTools(ctx, { then = null } = {}) {
	const { page } = ctx;
	await openNewChat(ctx, { project: PROJECT });
	await pickAccess(page, 'Bypass');
	ctx.token = uniq();
	await typeAndSend(page, `earlier ${ctx.token} [script:long tps=2000]`);
	await waitTurnSettled(page, { messagesAtLeast: 2 });
	await typeAndSend(page, `lists ${uniq()} [script:tool-tall]`);
	await waitTurnSettled(page, { text: 'I printed three lists', messagesAtLeast: 4 });
	if (then) {
		await typeAndSend(page, `${then} ${uniq()} [script:long tps=2000]`);
		await waitTurnSettled(page, { messagesAtLeast: 6 });
	}
}

const settled = {
	name: 'settled', throttles: ['fast'],
	setup: (ctx) => chatWithTallTools(ctx),
	async act({ page, mark, log }) {
		const say = async (what) => { const at = await read(page); log(`${what}: ${JSON.stringify(at)}`); return at; };
		const region = workLog(page);
		const rest = await say('at rest');

		await mark('open and close one tool card without scrolling');
		await press(page, openLog(region));
		const logOpen = await say('work log open');
		expect(Math.abs(logOpen.scroll - rest.scroll) <= 1, `opening the log does not move the reader (${rest.scroll} -> ${logOpen.scroll})`);
		const first = card(region, 'seq 1 60');
		const pressedAt = await topOf(page, first);
		await press(page, first);
		expect(Math.abs(await topOf(page, first) - pressedAt) <= 1, 'an opened card stays where it was pressed');
		await press(page, first);
		const same = await say('card closed');
		expect(Math.abs(same.scroll - logOpen.scroll) <= 1 && Math.abs(same.height - logOpen.height) <= 1,
			`closing a card puts the chat back (${JSON.stringify(logOpen)} -> ${JSON.stringify(same)})`);

		await mark('open every card, scroll to the end, close the log from its last line');
		for (const command of ['seq 1 60', 'seq 101 160', 'seq 201 260']) await press(page, card(region, command));
		await wheel(page, 5000);
		const deep = await say('scrolled to the end');
		expect(deep.height - rest.height > 600, 'the open cards really are taller than the view');
		await press(page, closeLogAtEnd(region));
		const closed = await say('log closed');
		expect(closed.prompt >= 0 && closed.prompt <= PROMPT_REST, `the latest prompt is back at the top (${closed.prompt}px)`);
		expect(Math.abs(closed.height - rest.height) <= 1, `all the room is given back (${rest.height} -> ${closed.height})`);
	}
};

const earlier = {
	name: 'earlier', viewports: ['desktop'], throttles: ['fast'],
	setup: (ctx) => chatWithTallTools(ctx, { then: 'after' }),
	async act({ page, mark, log, token }) {
		// The last turn ran no tools, so the last work log belongs to the turn before it.
		const region = page.getByRole('region', { name: 'Work log' }).filter({ hasText: 'I printed three lists' });
		await mark('open an earlier work log and its cards');
		await openLog(region).scrollIntoViewIfNeeded();
		await settle(page);
		const before = await read(page);
		await press(page, openLog(region));
		for (const command of ['seq 1 60', 'seq 101 160', 'seq 201 260']) await press(page, card(region, command));
		const end = closeLogAtEnd(region);
		await end.scrollIntoViewIfNeeded();
		await settle(page);
		const nextTurn = page.locator('[data-user-turn-id]').last();
		const nextAt = await topOf(page, nextTurn);
		await mark('close it from its last line');
		await press(page, end);
		const after = await read(page), nextNow = await topOf(page, nextTurn);
		log(`next turn at ${nextAt} -> ${nextNow}: ${JSON.stringify(before)} -> ${JSON.stringify(after)}`);
		expect(Math.abs(nextNow - nextAt) <= 1, `what follows the log stays where it was (${nextAt} -> ${nextNow})`);
		expect(Math.abs(after.height - before.height) <= 1, `all the room is given back (${before.height} -> ${after.height})`);

		await mark('open and close it from its header without scrolling');
		await openLog(region).scrollIntoViewIfNeeded();
		await wheel(page, -150);
		const foldAt = await topOf(page, openLog(region));
		for (let i = 0; i < 2; i++) {
			await press(page, openLog(region));
			await press(page, region.getByRole('button', { name: /^Hide work details/ }).first());
		}
		const foldNow = await topOf(page, openLog(region));
		expect(Math.abs(foldNow - foldAt) <= 1, `the fold row does not creep (${foldAt} -> ${foldNow})`);
	},
	// Not recorded: the recorder flags a chat switched away from and back to.
	async verify({ page, token }) {
		await page.waitForTimeout(400);
		const left = await read(page);
		await openFromSidebar(page, SEEDED.no_project);
		await waitChatOpen(page, { messagesAtLeast: 2 });
		await reopen(page, token);
		await waitChatOpen(page, { messagesAtLeast: 6 });
		const back = await read(page);
		expect(Math.abs(back.scroll - left.scroll) <= 2, `the place after closing is the one kept (${left.scroll} -> ${back.scroll})`);
	}
};

const streaming = {
	name: 'streaming', throttles: ['fast'],
	async setup(ctx) {
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(ctx.page, 'Bypass');
	},
	async act({ page, mark, log }) {
		await mark('send a turn that runs commands, then replies slowly');
		await typeAndSend(page, `slow ${uniq()} [script:tool-tall-reply]`);
		await page.getByText('Paragraph 1 of the reply', { exact: false }).last().waitFor({ timeout: 60_000 });
		const region = workLog(page);
		await mark('open the commands and a card, scroll into them, close them');
		await press(page, openLog(region).first());
		await press(page, card(region, 'seq 1 60'));
		// Not as far as the end, which follows again, and with the card still on
		// screen: a click on one that is not jumps up to it, and that stops following.
		await wheel(page, 100);
		const pressedAt = await topOf(page, card(region, 'seq 1 60'));
		expect(pressedAt >= 0, `the card is on screen before the click (${pressedAt}px)`);
		await press(page, card(region, 'seq 1 60'));
		await press(page, region.getByRole('button', { name: /^Hide work details/ }).first());
		await waitChat(page, { streaming: 'true' });
		log(`card pressed at ${pressedAt}; closed mid-reply: ${JSON.stringify(await read(page))}`);
		await waitTurnSettled(page, { text: 'That is the end of the slow reply', messagesAtLeast: 2 });
		const done = await read(page);
		log(`settled: ${JSON.stringify(done)}`);
		expect(done.height > done.view + 200, 'the reply is taller than the view');
		const blank = done.view - done.contentEnd;
		expect(blank >= 0 && blank <= 48, `following resumed: the chat rests at the end of the reply (${blank}px under it)`);

		await mark('at the end of the long reply, open its log and close it from its last line');
		await press(page, openLog(region).first());
		await wheel(page, 9000);
		await press(page, closeLogAtEnd(region));
		const closed = await read(page), under = closed.view - closed.contentEnd;
		log(`closed under a long reply: ${JSON.stringify(closed)}`);
		expect(under >= 0 && under <= 48, `the reader is still at the end of the reply (${under}px under it)`);
		// Closing also gives back what the last turn held for its status line.
		expect(closed.height <= done.height + 1, `all the room is given back (${done.height} -> ${closed.height})`);
	}
};

/** The queued message docked under a live reply, over a home bar or `call` px of call dock. */
const dockedCase = (name, call) => ({
	name, viewports: ['phone'], throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		if (!call) await homeBar(page);
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(page, 'Bypass');
		await typeAndSend(page, `slow ${uniq()} [script:tool-tall-reply]`);
		await page.getByText('Paragraph 1 of the reply', { exact: false }).last().waitFor({ timeout: 60_000 });
		await typeAndSend(page, `queued ${uniq()}`);
		await page.locator('.pending-messages').waitFor({ timeout: 20_000 });
		if (call) await page.locator(LOG).evaluate((el, px) => el.style.setProperty('--call-dock-reserve', `${px}px`), call);
		await page.waitForTimeout(500);
	},
	async act({ page, mark, log }) {
		const following = () => page.locator(LOG).evaluate((el) => el.style.overflowAnchor === 'none');
		const region = workLog(page);
		expect(await following(), 'the chat follows the reply');
		// A click on a row that is not scrolls to it first, and that ends following.
		const rowAt = await topOf(page, openLog(region).first());
		expect(rowAt >= 0, `the row is on screen before the click (${rowAt}px)`);
		await mark('open and close the commands with a message queued');
		await press(page, openLog(region).first());
		expect(!(await following()), 'opening a row stops following');
		await press(page, region.getByRole('button', { name: /^Hide work details/ }).first());
		const padding = await page.locator('.transcript-tail-spacer').evaluate((el) => {
			const style = getComputedStyle(el.parentElement);
			return { bottom: parseFloat(style.paddingBottom), reserve: parseFloat(style.getPropertyValue('--transcript-tail-reserve').replace('calc(', '')) };
		});
		log(`closed: ${JSON.stringify({ ...(await read(page)), ...padding })}`);
		expect(padding.bottom - padding.reserve >= 33, `there is room under the reserve (${JSON.stringify(padding)})`);
		await waitChat(page, { streaming: 'true' });
		expect(await following(), 'closing it follows the reply again');
	}
});
const docked = dockedCase('docked', 0), dockedCall = dockedCase('docked-call', 205);

const dockedAbove = {
	name: 'docked-above', viewports: ['phone'], throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		await homeBar(page);
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(page, 'Bypass');
		await typeAndSend(page, `earlier ${uniq()} [script:long tps=2000]`);
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await typeAndSend(page, `slow ${uniq()} [script:tool-tall-reply]`);
		await page.getByText('Paragraph 1 of the reply', { exact: false }).last().waitFor({ timeout: 60_000 });
		await typeAndSend(page, `queued ${uniq()}`);
		await page.locator('.pending-messages').waitFor({ timeout: 20_000 });
	},
	async act({ page, mark, log }) {
		const region = workLog(page);
		await mark('open the commands, scroll up and close them');
		await press(page, openLog(region).first());
		await wheel(page, -120);
		const header = region.getByRole('button', { name: /^Hide work details/ }).first();
		const pressedAt = await topOf(page, header);
		await press(page, header);
		await page.waitForTimeout(1000);
		const now = await topOf(page, openLog(region).first());
		log(`pressed at ${pressedAt}, now at ${now}`);
		await waitChat(page, { streaming: 'true' });
		expect(Math.abs(now - pressedAt) <= 1, `the reader is not pulled back down (${pressedAt} -> ${now})`);
	}
};

await runJourney({ name: 'tool-close-scroll', cases: [settled, earlier, streaming, docked, dockedCall, dockedAbove], allow: [...DEV_INSTANCE_NOISE] });
