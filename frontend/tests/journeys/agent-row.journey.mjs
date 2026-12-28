// Journey: the always-on agent's pinned row and its first run (#2261).
//
// When an agent exists, one row sits above the lanes with its name, its status
// and, when something waits, a count. It is not a chat row: its conversation
// is not also listed in a lane, and it offers no settle, snooze or move. It
// opens the conversation, whose empty state is the agent's greeting with three
// starters; a starter puts its words in the composer and sends nothing.
// Guards: the row missing or repeated in a lane, the count shown with nothing
// waiting, the row carrying chat actions the server would refuse, the open
// conversation offering Move or Delete (it is pinned), Rename not naming the agent, the greeting
// missing (or the plain "Conversation cleared" in its place), a starter that
// sends or leaves the composer empty, "Retire agent…" missing from the menu or
// retiring without asking, the row staying after a retire, the retired
// conversation still refusing Delete.
//
// `typed-question`: the row says "Needs you" only when the agent cannot go on
// without the owner (#2261). A reply that merely ends in a question leaves the
// row idle, the Chats badge and the tab title without a count, with the
// conversation closed and open; a question card, a waiting action and a post
// that needs an answer each say Needs you, and count once in the badge and the
// title, until they are dealt with. The same chat counts as an ordinary chat
// before the page sees the agent.
//
// `picked-agent-stays`: picking another agent in the conversation's composer and
// sending keeps it. The picker used to return to the agent the chat was created
// with as soon as the chat was read again (a reload here, and on another device).
//
// The agent is simulated in the page (lib/owner-agent.mjs): a real one would
// change every later journey on the shared instance. Its
// conversation is the seeded cleared chat, which has no messages (for
// `typed-question`, a chat the case makes). The start
// entry (Runs on menu) and a real agent are checked by hand on a dev instance.
import { runJourney } from './runner.mjs';
import {
	AGENT, PROJECT, chatIdByToken, composer, expect, expectAccess, gotoApp, openChatSetup, openNewChat, pickAccess, pickAgent, scriptTag, seededChatId, showSidebar, typeAndSend, uniq,
	waitChat, waitTurnSettled, withChatSetup
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { AGENT_NAME, agentRow, setSimulatedAgent, simulateOwnerAgent } from './lib/owner-agent.mjs';

const STARTER = 'Watch CI and tell me when main breaks';
const GREETING = `I am ${AGENT_NAME}. Tell me what to keep up with and I will get on with it. I ask before I send, post or delete anything.`;

const inLanes = (page, id) => page.evaluate((id) => !!document.querySelector(`[data-session-card="${id}"]`), id);

/** How many things the tab title says are waiting on the owner. */
const titleCount = async (page) => Number((await page.title()).match(/^\((\d+)\)/)?.[1] ?? 0);

/** Wait until the title's count is `want`, and still is a moment later. */
async function expectTitleCount(page, want, what) {
	await page.waitForFunction((want) => Number(document.title.match(/^\((\d+)\)/)?.[1] ?? 0) === want, want, { timeout: 15_000 })
		.catch(() => {});
	await page.waitForTimeout(800);
	const got = await titleCount(page);
	expect(got === want, `${what}: the tab title counts ${want}, got ${got}`);
}

/** The chats that need the owner, as the panel's headline counts them. */
const badgeCount = async (page) => {
	await showSidebar(page);
	const told = await page.locator('[data-headline]').innerText();
	return Number(told.match(/(\d+) needs? you/)?.[1] ?? 0);
};

/** Put the phone's drawer away; beside the chat on a desktop, the list stays. */
async function closeDrawer(page) {
	const scrim = page.locator('.sidebar-scrim');
	if (!(await scrim.isVisible())) return;
	const box = await scrim.boundingBox();
	await scrim.click({ position: { x: box.width - 6, y: box.height / 2 } });
	await scrim.waitFor({ state: 'hidden', timeout: 10_000 });
}

/**
 * The agent row's name for a screen reader becomes `want`, and stays. The
 * headline counts the agent once while that name says Needs you: `idleBadge` is
 * its count without the agent.
 */
async function expectRow(page, want, what, idleBadge = null) {
	const row = agentRow(await showSidebar(page));
	await row.waitFor({ timeout: 30_000 });
	await page.waitForFunction((want) => document.querySelector('[data-agent-row]')?.getAttribute('aria-label') === want, want, { timeout: 15_000 })
		.catch(() => {});
	await page.waitForTimeout(800);
	const got = await row.getAttribute('aria-label');
	expect(got === want, `${what}: the agent row says ${JSON.stringify(want)}, got ${JSON.stringify(got)}`);
	if (idleBadge !== null) {
		const badge = idleBadge + (want.includes('Needs you') ? 1 : 0);
		const counted = await badgeCount(page);
		expect(counted === badge, `${what}: the headline counts ${badge}, got ${counted}`);
	}
	return row;
}

const ASKS = 'the agent asks with a question card';

const typedQuestion = {
	name: 'typed-question',
	expectShift: [{
		step: ASKS,
		moved: /^(div\.input-slot in ChatView|span\.\S+ in MessageArea)$/,
		maxValue: 0.35,
		reason: 'the agent asks its question, not input on this page: the question tray opens above the composer, whose text now has a row of its own'
	}],
	async setup(ctx) {
		const { page, status, variant } = ctx;
		await openNewChat(ctx, { project: PROJECT });
		// Bypass: the question tool runs from a code-mode cell (see pickAccess).
		await pickAccess(page, 'Bypass');
		const token = `ask-${uniq()}`;
		await typeAndSend(page, `list ${token} ${scriptTag(variant, 'trailing-question')}`);
		await waitTurnSettled(page, { text: 'Do you want me to sort them as well?' });
		ctx.conversation = await chatIdByToken(page, token);
		// An ordinary chat that ends in a question waits on the owner.
		ctx.ordinary = await titleCount(page);
		expect(ctx.ordinary >= 1, `an ordinary chat ending in a question counts in the title, got ${ctx.ordinary}`);
		await simulateOwnerAgent(page, status, { conversationId: ctx.conversation });
		// A reload with the agent in the page, then away from its conversation.
		await gotoApp(page, status, `/?session=${encodeURIComponent(seededChatId(status, 'cleared'))}`);
		await page.getByText('Conversation cleared').first().waitFor({ timeout: 60_000 });
	},
	async act({ page, mark, variant, ordinary }) {
		const others = ordinary - 1;
		await mark('the reply ended in a question; the conversation is closed');
		const row = await expectRow(page, `${AGENT_NAME}, Idle`, 'closed, after a typed question');
		await expectTitleCount(page, others, 'closed, after a typed question');
		const badge = await badgeCount(page);

		await mark('open the conversation');
		await row.click();
		await waitTurnSettled(page, { text: 'Do you want me to sort them as well?' });
		await expectTitleCount(page, others, 'open, after a typed question');
		await expectRow(page, `${AGENT_NAME}, Idle`, 'open, after a typed question', badge);
		await closeDrawer(page);

		await mark(ASKS);
		await typeAndSend(page, `decide ${scriptTag(variant, 'ask-question')}`);
		const form = page.getByRole('form', { name: 'Answer questions' });
		await form.waitFor({ timeout: 90_000 });
		await expectTitleCount(page, others + 1, 'a question card waits');
		await expectRow(page, `${AGENT_NAME}, Needs you`, 'a question card waits', badge);

		await mark('answer it');
		await closeDrawer(page);
		await form.getByRole('radio', { name: /^Amber/ }).check();
		await form.getByRole('button', { name: 'Send answer', exact: true }).click();
		await waitTurnSettled(page, { text: 'Thanks. I received:' });
		await expectTitleCount(page, others, 'the question is answered');
		await expectRow(page, `${AGENT_NAME}, Idle`, 'the question is answered', badge);

		await mark('an action waits, then a post needs an answer');
		await setSimulatedAgent(page, { waiting_count: 2 });
		await expectRow(page, `${AGENT_NAME}, Needs you, 2 waiting for you`, 'action cards wait', badge);
		await expectTitleCount(page, others + 1, 'action cards wait');
		await setSimulatedAgent(page, { waiting_count: 0, needs_reply: true });
		await expectRow(page, `${AGENT_NAME}, Needs you`, 'a post needs an answer', badge);
		await expectTitleCount(page, others + 1, 'a post needs an answer');
		await setSimulatedAgent(page, { needs_reply: false });
		await expectRow(page, `${AGENT_NAME}, Idle`, 'nothing waits any more', badge);
		await expectTitleCount(page, others, 'nothing waits any more');
	}
};

// The seed's second agent. The chat keeps its own (fake AI) model.
const OTHER_AGENT = 'Dev (Claude Code)';

const agentChip = (page, name) => page.getByRole('button', { name: `Agent: ${name}`, exact: true });

const pickedAgentStays = {
	name: 'picked-agent-stays',
	// The saved agent is the same on a phone or a slower CPU.
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page, status, variant } = ctx;
		await openNewChat(ctx);
		const token = `agent-${uniq()}`;
		await typeAndSend(page, `hello ${token} ${scriptTag(variant, 'default')}`);
		await waitTurnSettled(page);
		ctx.conversation = await chatIdByToken(page, token);
		await simulateOwnerAgent(page, status, { conversationId: ctx.conversation });
		await gotoApp(page, status, `/?session=${encodeURIComponent(ctx.conversation)}`);
		await waitTurnSettled(page);
	},
	async act({ page, mark, variant }) {
		await mark('pick another agent');
		await withChatSetup(page, () => agentChip(page, AGENT).waitFor({ timeout: 30_000 }));
		await pickAgent(page, OTHER_AGENT);

		await mark('send with it');
		await typeAndSend(page, `again ${scriptTag(variant, 'default')}`);
		await waitTurnSettled(page, { messagesAtLeast: 4 });
		await withChatSetup(page, async () => expect(await agentChip(page, OTHER_AGENT).isVisible(), 'the picked agent is shown after the send'));
	},
	async verify({ page, status, conversation }) {
		// Read the chat again as a device that never opened it: the tab's own copy of the chat would hide what the worker saved.
		await page.evaluate(() => sessionStorage.clear());
		await gotoApp(page, status, `/?session=${encodeURIComponent(conversation)}`);
		await waitTurnSettled(page, { messagesAtLeast: 4 });
		await openChatSetup(page);
		await agentChip(page, OTHER_AGENT).waitFor({ timeout: 10_000 }).catch(() => {});
		const shown = await page.getByRole('button', { name: /^Agent: / }).first().getAttribute('aria-label');
		expect(shown === `Agent: ${OTHER_AGENT}`, `the picked agent stays after a reload, got ${JSON.stringify(shown)}`);
	}
};

await runJourney({
	name: 'agent-row',
	recorder: { selectors: ['agentrow=[data-agent-row]', 'greeting=[data-agent-greeting]'] },
	cases: [
		{
			name: 'open-and-start',
			async setup(ctx) {
				const { page, status } = ctx;
				ctx.conversation = await simulateOwnerAgent(page, status, { conversation: 'cleared', waiting: 2 });
				await gotoApp(page, status);
				await waitChat(page, { surface: 'new' });
			},
			async act({ page, mark, conversation }) {
				await mark('find the agent row');
				const sessions = await showSidebar(page);
				const row = agentRow(sessions);
				await row.waitFor({ timeout: 30_000 });
				const label = await row.getAttribute('aria-label');
				expect(label === `${AGENT_NAME}, Needs you, 2 waiting for you`, `the row says name, status and count, got ${JSON.stringify(label)}`);
				expect(!(await inLanes(page, conversation)), 'the agent conversation is not also a lane row');
				// A chat row's actions (settle, snooze, its menu) are not offered on the agent's row.
				expect((await row.locator('xpath=..').getByRole('button', { name: /^(Settle|Snooze|More|Chat actions)/ }).count()) === 0,
					'the agent row offers no chat actions');

				await mark('open the agent conversation');
				await row.click();
				const greeting = page.locator('[data-agent-greeting]');
				await greeting.waitFor({ timeout: 30_000 });
				const said = (await greeting.locator('p').first().textContent())?.trim();
				expect(said === GREETING, `the greeting is in the agent's voice, got ${JSON.stringify(said)}`);
				expect((await page.getByText('Conversation cleared').count()) === 0, 'the greeting replaces the cleared-chat notice');
				await waitChat(page, { messagesAtMost: 0 });

				// The agent has no saved mode. Show the default for the owner's next request.
				await expectAccess(page, 'Bypass', { reselect: true });
				expect(!await page.evaluate(() => window.__agentPermissionWrite), 'reselecting the default never saves Bypass on the chat');

				await mark('the open conversation offers no move or delete');
				// Pinned to its worker: the runner chip is read-only, not the Move menu.
				await withChatSetup(page, async () => {
					await page.locator('.ctx-chip.readonly[title^="Runs on"]').waitFor({ timeout: 10_000 });
					expect((await page.getByRole('button', { name: /^Runner: / }).count()) === 0,
						'the agent conversation has no Move to another worker menu');
				});
				await page.locator('button.title-trigger[aria-haspopup="menu"]').first().click();
				const actions = page.getByRole('menu', { name: 'Chat actions' });
				await actions.getByRole('menuitem', { name: 'Copy session ID' }).waitFor({ timeout: 10_000 });
				for (const gone of ['Rename chat', 'Delete']) { // "Rename…" names the agent instead.
					expect((await actions.getByRole('menuitem', { name: gone }).count()) === 0,
						`the agent conversation's menu offers no ${gone}`);
				}

				await mark('rename the agent');
				await actions.getByRole('menuitem', { name: 'Rename…' }).click();
				const field = page.getByRole('textbox', { name: 'Rename agent' });
				await field.fill('Juno');
				await field.press('Enter');
				await page.locator('button.title-trigger').filter({ hasText: 'Juno' }).waitFor({ timeout: 10_000 });
				// The row too, where it is beside the chat (a phone's list is closed).
				await page.waitForFunction(() => document.querySelector('[data-agent-greeting] p')?.textContent?.startsWith('I am Juno.')
					&& (document.querySelector('[data-agent-row]')?.getAttribute('aria-label') ?? 'Juno, ').startsWith('Juno, '), null, { timeout: 10_000 });

				await mark('pick a starter');
				await page.getByRole('group', { name: 'Ways to start' }).getByRole('button', { name: STARTER }).click();
				await composer(page).filter({ hasText: STARTER }).first().waitFor({ timeout: 10_000 });
				await page.waitForTimeout(1500);
				expect(((await composer(page).first().textContent()) || '').includes(STARTER), 'the starter stays in the composer');
				await waitChat(page, { messagesAtMost: 0, streaming: 'false' });

				await mark('retire the agent from the title menu');
				await page.locator('button.title-trigger[aria-haspopup="menu"]').first().click();
				await actions.getByRole('menuitem', { name: 'Retire agent…' }).click();
				const confirm = page.getByRole('dialog', { name: 'Retire agent' });
				await confirm.waitFor({ timeout: 10_000 });
				const told = (await confirm.textContent()) || '';
				for (const words of ['its duties stop running', 'ordinary chat', 'Runs on']) {
					expect(told.includes(words), `the confirmation says ${JSON.stringify(words)}, got ${JSON.stringify(told)}`);
				}
				await confirm.getByRole('button', { name: 'Retire agent' }).click();
				await row.waitFor({ state: 'detached', timeout: 15_000 });

				await mark('the conversation is now an ordinary chat');
				await expectAccess(page, 'Ask first');
				await page.locator('button.title-trigger[aria-haspopup="menu"]').first().click();
				await actions.getByRole('menuitem', { name: 'Delete' }).waitFor({ timeout: 10_000 });
				expect((await actions.getByRole('menuitem', { name: 'Retire agent…' }).count()) === 0,
					'a retired agent\'s conversation offers no Retire agent');
				await page.keyboard.press('Escape');
				await actions.waitFor({ state: 'detached', timeout: 10_000 });
			}
		},
		typedQuestion,
		pickedAgentStays
	],
	allow: [...DEV_INSTANCE_NOISE]
});
