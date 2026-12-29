// Journey: a reply that runs tools. The fake AI calls Bash (once, or three
// times over two rounds), then answers. The work log and its tool cards must
// build up forward: the work log never disappears once shown, no row leaves
// the page and comes back (a fold undone, a row remounted), nothing remounts, the final text lands, the Stop
// button follows the turn, and the folded log names what ran. Expanding the
// log shows one card per call, each Complete, with its command.
//
// Cases:
//   bash    [script:tool-bash]: one Bash call (echo), then the answer
//   multi   [script:tool-multi]: two parallel calls, one more, then the answer
//   claude-queue  [script:tool-queue] on Claude Code: a slow command holds back
//           the rest of its batch, whose rows say Queued until each one runs

import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, api, chatIdByToken, countUserRows, expect, openNewChat, pickAccess, pickAgent, typeAndSend, uniq, waitTurnSettled, watchRowFlicker } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { STOP_SELECTOR, expectNeverDecreases, expectStopFollowsStreaming, markTime } from './lib/timeline.mjs';

const SCENARIOS = {
	bash: {
		script: 'tool-bash',
		final: 'All done.',
		summary: /Ran 1 command/,
		cards: ['Bash: echo hello from fake ai. Complete']
	},
	multi: {
		script: 'tool-multi',
		final: 'I ran three commands',
		summary: /Ran 3 commands/,
		cards: ['Bash: pwd. Complete', 'Bash: ls -la. Complete', 'Bash: git status --short || true. Complete']
	}
};

const worklogToggle = (page) => page.getByRole('region', { name: 'Work log' }).last().getByRole('button', { name: /work details/ }).first();

function toolCase(name) {
	const scenario = SCENARIOS[name];
	return {
		name,
		async setup(ctx) {
			// A project chat, so the tools have a checkout to run in. Bypass, so
			// the cards are judged and not the approval flow: under Ask the call
			// prompts or not depending on the host's sandbox (see pickAccess).
			await openNewChat(ctx, { project: PROJECT });
			await pickAccess(ctx.page, 'Bypass');
			await ctx.page.waitForTimeout(800);
		},
		async act({ page, mark, variant, log }) {
			const token = `tok-${uniq()}`;
			await mark('send');
			const t0 = Date.now();
			const flicker = await watchRowFlicker(page);
			await typeAndSend(page, `use tools ${token} ${fakeAiTag(variant, scenario.script)}`);
			await waitTurnSettled(page, { text: scenario.final, messagesAtLeast: 2 });
			log(`turn settled ${Date.now() - t0}ms after send`);
			const back = await flicker();
			expect(back.length === 0, `rows left the page and came back while the turn ran: ${JSON.stringify(back)}`);
			expect((await countUserRows(page, token)) === 1, 'the prompt shows once');
			const toggle = worklogToggle(page);
			const label = (await toggle.getAttribute('aria-label')) || (await toggle.innerText());
			expect(scenario.summary.test(label), `the folded work log says what ran (${label})`);

			await mark('expand the work log');
			await toggle.click();
			for (const card of scenario.cards) {
				await page.getByRole('button', { name: card, exact: true }).waitFor({ timeout: 10_000 });
			}
			expect(
				(await page.getByRole('button', { name: /^Bash: / }).count()) === scenario.cards.length,
				`one card per call (${scenario.cards.length})`
			);
			await page.waitForTimeout(800);

			await mark('collapse the work log');
			await worklogToggle(page).click();
			await page.getByRole('button', { name: scenario.cards[0], exact: true }).waitFor({ state: 'hidden', timeout: 10_000 });
			await page.getByText(scenario.final, { exact: false }).last().waitFor();
			await page.waitForTimeout(800);
		},
		verify({ recording }) {
			const sent = markTime(recording, 'send');
			expectStopFollowsStreaming(recording, { from: sent });
			// Between the send and the expand click the work log, once shown, stays.
			const expandAt = markTime(recording, 'expand the work log');
			const upToExpand = { ...recording, timeline: recording.timeline.filter((e) => e.t < expandAt) };
			expectNeverDecreases(upToExpand, 'worklog', { from: sent });
		}
	};
}

// The owner answers a model switch on the regular prompt, never by typing.
// The prompt drops a pointer click in its first 300ms on screen
// (POINTER_ARM_DELAY_MS in PermissionRequest.svelte: the second half of a
// double-click must not answer a request nobody saw), so read it first, as a
// person would; a click at once was silently ignored and the prompt stayed.
const PROMPT_READ_MS = 500;
async function denyPermissionPrompt(page) {
	const deny = page.getByRole('button', { name: 'Deny', exact: true });
	await deny.waitFor({ timeout: 20_000 });
	await page.waitForTimeout(PROMPT_READ_MS);
	await deny.click();
	await deny.waitFor({ state: 'hidden', timeout: 10_000 });
}

const nativePinRetry = {
	name: 'native-pin-retry',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(ctx.page, 'Bypass');
	},
	async act({ page, mark, variant, log }) {
		const token = `native-pin-retry-${uniq()}`;
		await mark('request a specific native version, then retry its family');
		await typeAndSend(page, `${token}\nCan you use Opus version 4?\n${fakeAiTag(variant, 'tool-native-model-override')}`);
		await denyPermissionPrompt(page);
		await mark('declined the current-family substitution');
		await waitTurnSettled(page, { text: 'Native model checks complete.', messagesAtLeast: 2 });
		const parent = await api(page, 'GET', `/sessions/${await chatIdByToken(page, token)}`);
		const results = parent.messages.filter((m) => m.tool_name === 'StartSession' && m.toolResult);
		expect(results.length === 4, `three pin refusals and one denied family retry: ${JSON.stringify(results)}`);
		expect(results.every((r) => r.toolStatus === 'error'), 'no start bypassed the owner prompt');
		expect(/owner declined/.test(results[3].toolResult), 'the family retry required the owner agreement');
		expect(/current version/.test(results[0].toolResult) && /agreement/.test(results[0].toolResult), 'pin refusal explains current-family substitution');
		log('a version-pinned owner request did not silently authorize the current family');
	}
};

// Claude Code runs a batch in order. Every row used to say Running, so one slow
// command looked like several quick tools hanging.
const claudeQueue = {
	name: 'claude-queue',
	async setup(ctx) {
		await openNewChat(ctx, { project: PROJECT });
		await pickAgent(ctx.page, 'Dev (Claude Code)');
		await pickAccess(ctx.page, 'Bypass');
		await ctx.page.waitForTimeout(800);
	},
	async act({ page, mark, variant }) {
		const row = (label) => page.getByRole('button', { name: label }).waitFor({ timeout: 20_000 });
		await mark('send');
		await typeAndSend(page, `queue ${uniq()} ${fakeAiTag(variant, 'tool-queue')}`);
		await Promise.all([/python3 slow\.py\. Running$/, /README\.md\. Queued$/, /slow\. Queued$/, /NotebookEdit\. Queued$/].map(row));
		await mark('the slow command ends');
		await Promise.all([/README\.md\. Running$/, /NotebookEdit\. Queued$/].map(row));
		await waitTurnSettled(page, { text: 'The batch is done.', messagesAtLeast: 2 });
		expect((await page.getByText('Queued', { exact: true }).count()) === 0, 'nothing is left queued');
	}
};

await runJourney({
	name: 'tool-cards',
	recorder: {
		selectors: [STOP_SELECTOR, 'worklog=[role="region"][aria-label="Work log"]']
	},
	cases: [{ ...toolCase('bash'), viewports: ['desktop'], throttles: ['fast'] }, nativePinRetry, claudeQueue],
	allow: [...DEV_INSTANCE_NOISE]
});
