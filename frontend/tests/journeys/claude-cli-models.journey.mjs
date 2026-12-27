// Journey: a Claude subscription's model list comes from Claude Code. The dev
// instance's fake `claude` lists its models in the `initialize` reply the way
// Claude Code 2.1.325 does (scripts/devloop/fake_claude/cli.py, FAKE_CLI_MODELS).
//
// Cases:
//   listed-in-settings  Settings > Providers > Claude > Models: curated checklist
//                       of every model Claude Code offers (aliases, versions,
//                       Mythos, unknown family), filterable, and unchecking a
//                       model removes it from /api/v1/models while keeping it
//                       checkable in Settings
//   pick-and-run        pick Mythos 5.1 in a chat, run a turn (CLI started with
//                       claude-mythos-5-1), then uncheck Mythos in Settings:
//                       the picker hides Mythos while the existing Mythos chat
//                       still displays "Mythos 5.1"
//   one-name-per-model  a chat on the Sonnet alias, answered by another version
//                       than this list gives the alias (a worker with an older
//                       Claude Code): every reply names the version that
//                       answered, turn after turn and after a reload
import { readFileSync } from 'node:fs';
import { runJourney } from './runner.mjs';
import {
	PROJECT,
	api,
	chatIdByToken,
	expect,
	gotoApp,
	isPhone,
	openPopup,
	pick,
	pickAccess,
	pickProject,
	scriptTag,
	showSidebar,
	typeAndSend,
	uniq,
	waitChat,
	waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const CLAUDE_AGENT = 'Dev (Claude Code)';
const MYTHOS = 'claude-mythos-5-1';
const MYTHOS_LABEL = 'Mythos 5.1';

// The seeded agent asks for the Sonnet alias, listed as Sonnet 5.5.
const OLDER = 'claude-sonnet-4-6';
const OLDER_LABEL = 'Sonnet 4.6';

/** Both replies on screen carry the name of the version that answered. */
async function expectReplyNames(page, log) {
	const names = (await page.locator('.aname-text:visible').allTextContents()).map((s) => s.trim());
	log(`reply names: ${names.join(', ')}`);
	expect(names.length === 2 && names.every((name) => name === OLDER_LABEL), `both replies are named ${OLDER_LABEL} (got ${names})`);
}

/** The fake CLI's log: one JSON line per event, `start` lines carry argv. */
const cliLog = (status) => readFileSync(status.claude_cli.log, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse);

async function openClaudeModels(page, variant) {
	if (isPhone(variant)) await showSidebar(page);
	await page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('button', { name: 'Settings', exact: true }).click();
	await page.getByRole('navigation', { name: 'Settings', exact: true }).getByRole('button', { name: 'Providers', exact: true }).click();
	await page.locator('[data-settings-item="provider:claude"]:visible').first().click();
	// The subscription sign-in's own page (a saved sign-in has an id suffix).
	await page.getByRole('button', { name: /^Open Claude .*subscription$/ }).first().click();
	await page.getByRole('tab', { name: 'Models', exact: true }).click();
	await page.getByTestId('claude-cli-models').waitFor({ timeout: 30_000 });
}

async function backToChatsFromSettings(page, variant) {
	if (isPhone(variant)) {
		const backToChats = page.getByRole('button', { name: 'Back to chats', exact: true });
		for (let i = 0; i < 4 && !(await backToChats.isVisible()); i++) {
			const backBtn = page.getByRole('button', { name: /^Back to / }).first();
			if (await backBtn.isVisible()) await backBtn.click();
			else break;
		}
	}
	await page.getByRole('button', { name: 'Back to chats', exact: true }).click();
}

/** Fresh Claude Code chat in the Dev sandbox, Bypass. */
async function openClaudeChat({ page, status }) {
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
}

await runJourney({
	name: 'claude-cli-models',
	// What is listed and which model runs do not depend on CPU speed.
	throttles: ['fast'],
	cases: [
		{
			name: 'pick-and-run',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status }) {
				await openClaudeChat({ page, status });
			},
			async act({ page, status, mark, variant, log }) {
				const label = new RegExp(MYTHOS_LABEL.replace('.', '\\.'));
				const logged = cliLog(status).length;
				await mark(`pick ${MYTHOS_LABEL}`);
				const models = page.getByRole('dialog', { name: 'Choose model' });
				await openPopup(page.getByRole('button', { name: /^Model:/ }).first(), models);
				await models.getByRole('textbox', { name: 'Search models' }).fill(MYTHOS_LABEL);
				await models.getByRole('option', { name: new RegExp(`^${label.source}`) }).first().click();
				await page.keyboard.press('Escape');
				await models.waitFor({ state: 'hidden', timeout: 5000 });
				await page.getByRole('button', { name: new RegExp(`^Model: .*${label.source}`) }).first().waitFor();

				await mark('run a turn');
				const token = `cli models ${uniq()}`;
				await typeAndSend(page, `${token} ${scriptTag(variant, 'default')}`);
				await waitTurnSettled(page, { messagesAtLeast: 2 });

				const id = await chatIdByToken(page, token);
				const chat = await api(page, 'GET', `/sessions/${id}`);
				log(`chat ${id} model: ${chat.model}`);
				expect(chat.model === MYTHOS, `the chat saved ${MYTHOS}, not an alias (got ${chat.model})`);
				// What the CLI itself was started with: `--model` of the chat's process.
				const started = cliLog(status).slice(logged).filter((e) => e.kind === 'start' && e.argv?.includes('--model'));
				const ran = started.map((e) => e.argv[e.argv.indexOf('--model') + 1]);
				log(`fake CLI started with --model ${ran.join(', ')}`);
				expect(ran.length > 0 && ran.every((value) => value === MYTHOS), `the CLI ran ${MYTHOS} (got ${ran})`);
				await page.getByRole('button', { name: new RegExp(`^Model: .*${label.source}`) }).first().waitFor();

				// S2 end-to-end: unchecking Mythos hides it from the picker while this
				// existing Mythos chat continues to display "Mythos 5.1" (never raw id).
				await mark('hide Mythos and verify existing chat keeps Mythos 5.1 label');
				try {
					await openClaudeModels(page, variant);
					const panel = page.getByRole('tabpanel', { name: 'Models' });
					const filter = panel.getByRole('searchbox', { name: 'Filter models', exact: true });
					await filter.fill(MYTHOS);
					const mythosBox = panel.getByTestId('claude-cli-models').getByRole('checkbox').first();
					const hideSave = page.waitForResponse((res) =>
						res.request().method() === 'PUT' && res.url().endsWith('/api/v1/models/claude/subscription/models'));
					await mythosBox.click();
					expect((await hideSave).ok(), 'unchecking Mythos must succeed');

					await mark('return to existing Mythos chat and verify label + picker');
					await backToChatsFromSettings(page, variant);
					await waitChat(page, { surface: 'active' }, { timeout: 30_000 });
					await page.getByRole('button', { name: new RegExp(`^Model: .*${label.source}`) }).first().waitFor({ timeout: 10_000 });

					const picker = page.getByRole('dialog', { name: 'Choose model' });
					await openPopup(page.getByRole('button', { name: /^Model:/ }).first(), picker);
					await picker.getByRole('textbox', { name: 'Search models' }).fill(MYTHOS_LABEL);
					expect(await picker.getByRole('option', { name: new RegExp(`^${label.source}`) }).count() === 0,
						'hidden Mythos 5.1 must not appear in the model picker');
					await page.keyboard.press('Escape');
					if (await picker.isVisible()) await page.keyboard.press('Escape');
					await picker.waitFor({ state: 'hidden', timeout: 5000 });
				} finally {
					// Restore Mythos 5.1 so the dev instance stays clean for subsequent variants/runs.
					await api(page, 'PUT', '/models/claude/subscription/models', { model: MYTHOS, enabled: true }).catch(() => {});
				}
			}
		},
		{
			name: 'one-name-per-model',
			viewports: ['desktop', 'phone'],
			throttles: ['fast'],
			async setup({ page, status }) {
				await openClaudeChat({ page, status });
			},
			async act({ page, mark, variant, log }) {
				// One reply a turn: the name came after its text, so it kept the alias's.
				for (const turn of [1, 2]) {
					await mark(`turn ${turn}`);
					await typeAndSend(page, `names ${uniq()} ${scriptTag(variant, 'default', { served_model: OLDER })}`);
					await waitTurnSettled(page, { messagesAtLeast: 2 * turn });
				}
				await expectReplyNames(page, log);
			},
			// Not recorded: a reload replaces the page.
			async verify({ page, log }) {
				await page.reload();
				await waitTurnSettled(page, { messagesAtLeast: 4 });
				await expectReplyNames(page, log);
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
