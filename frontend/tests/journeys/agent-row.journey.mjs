// Journey: the always-on agent's pinned row and its first run (#2261).
//
// When an agent exists, one row sits above the lanes with its name, its status
// and, when something waits, a count. It is not a chat row: its conversation
// is not also listed in a lane, and it offers no settle, snooze or move. It
// opens the conversation, whose empty state is the agent's greeting with three
// starters; a starter puts its words in the composer and sends nothing.
// Guards: the row missing or repeated in a lane, the count shown with nothing
// waiting, the row carrying chat actions the server would refuse, the open
// conversation offering Move, Rename or Delete (it is pinned), the greeting
// missing (or the plain "Conversation cleared" in its place), a starter that
// sends or leaves the composer empty, "Retire agent…" missing from the menu or
// retiring without asking, the row staying after a retire, the retired
// conversation still refusing Delete.
//
// The agent is simulated in the page (lib/owner-agent.mjs): a real one would
// change every later journey on the shared instance. Its
// conversation is the seeded cleared chat, which has no messages. The start
// entry (Runs on menu) and a real agent are checked by hand on a dev instance.
import { runJourney } from './runner.mjs';
import { composer, expect, gotoApp, showSidebar, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { AGENT_NAME, agentRow, simulateOwnerAgent } from './lib/owner-agent.mjs';

const STARTER = 'Watch CI and tell me when main breaks';
const GREETING = `I am ${AGENT_NAME}. Tell me what to keep up with and I will get on with it. I ask before I send, post or delete anything.`;

const inLanes = (page, id) => page.evaluate((id) => !!document.querySelector(`[data-session-card="${id}"]`), id);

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
				expect(label === `${AGENT_NAME}, Idle, 2 waiting for you`, `the row says name, status and count, got ${JSON.stringify(label)}`);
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
				const access = page.getByRole('button', { name: /^Permission mode: Bypass/ }).first();
				await access.waitFor({ timeout: 10_000 });
				await access.click();
				const checked = page.getByRole('menuitemradio', { name: /^Bypass/, checked: true })
					.or(page.getByRole('radio', { name: /^Bypass/, checked: true }));
				await checked.click({ timeout: 10_000 });
				await checked.waitFor({ state: 'hidden', timeout: 5000 });
				expect(!await page.evaluate(() => window.__agentPermissionWrite), 'reselecting the default never saves Bypass on the chat');

				await mark('the open conversation offers no move, rename or delete');
				// Pinned to its worker: the runner chip is read-only, not the Move menu.
				expect((await page.getByRole('button', { name: /^Runner: / }).count()) === 0,
					'the agent conversation has no Move to another worker menu');
				await page.locator('button.title-trigger[aria-haspopup="menu"]').first().click();
				const actions = page.getByRole('menu', { name: 'Chat actions' });
				await actions.getByRole('menuitem', { name: 'Copy session ID' }).waitFor({ timeout: 10_000 });
				for (const gone of ['Rename chat', 'Delete']) {
					expect((await actions.getByRole('menuitem', { name: gone }).count()) === 0,
						`the agent conversation's menu offers no ${gone}`);
				}
				await page.keyboard.press('Escape');
				await actions.waitFor({ state: 'detached', timeout: 10_000 });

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
				await page.getByRole('button', { name: /^Permission mode: Ask first/ }).first().waitFor({ timeout: 10_000 });
				await page.locator('button.title-trigger[aria-haspopup="menu"]').first().click();
				await actions.getByRole('menuitem', { name: 'Delete' }).waitFor({ timeout: 10_000 });
				expect((await actions.getByRole('menuitem', { name: 'Retire agent…' }).count()) === 0,
					'a retired agent\'s conversation offers no Retire agent');
				await page.keyboard.press('Escape');
				await actions.waitFor({ state: 'detached', timeout: 10_000 });
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
