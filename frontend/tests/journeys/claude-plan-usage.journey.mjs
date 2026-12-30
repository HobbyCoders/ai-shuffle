// Journey: Claude plan windows after a plan change. A plan without a 5-hour
// window (Max upgraded to Ultra) makes Claude Code report the weekly window
// alone. The usage panel must drop the 5-hour reading it had, not keep its
// "% left" until that window's reset. Settings > Usage draws the same reading:
// ProviderUsageList.test.ts.
//
// The dev instance's fake `claude` posts the reports to the app's mod bridge,
// as Claude Code's mod does (`plan_usage=` tag, percent used).
import { runJourney } from './runner.mjs';
import { PROJECT, expect, gotoApp, pickAccess, pickAgent, pickProject, scriptTag, typeAndSend, uniq, waitChat, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const CLAUDE_AGENT = 'Dev (Claude Code)';

const panel = (page) => page.getByRole('dialog', { name: 'Usage', exact: true });
const fiveHour = (page) => panel(page).getByText(/^97% left$/);
const weekly = (page, left) => panel(page).getByText(new RegExp(`^${left}% left$`)).first();

/**
 * Open the Claude plan's own page in the usage panel: one row per window it
 * reports. Through All accounts, which lists it whichever model the chat is on.
 */
async function openPlan(page) {
	await page.locator('.composer-line [data-line="usage"]').click();
	await panel(page).getByRole('button', { name: /^All accounts/ }).click();
	// Not by its name: a Claude API key can be listed beside the plan.
	await panel(page).locator('.account[data-pane="plan"]').click();
	await panel(page).getByRole('meter', { name: 'Weekly (all models)' }).waitFor();
}

const upgrade = {
	name: 'upgrade',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
		await gotoApp(page, status);
		await waitChat(page, { surface: 'new' }, { timeout: 90_000 });
		await pickAgent(page, CLAUDE_AGENT);
		await pickProject(page, PROJECT);
		await pickAccess(page, 'Bypass');
	},
	async act({ page, mark, variant }) {
		await mark('a turn on a plan with a 5-hour window');
		await typeAndSend(page, `before ${uniq()} ${scriptTag(variant, 'default', { plan_usage: 'five_hour:3,seven_day:24' })}`);
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await openPlan(page);
		await fiveHour(page).first().waitFor({ timeout: 10_000 });
		await weekly(page, 76).waitFor({ timeout: 10_000 });
		await panel(page).getByRole('meter', { name: '5-hour limit' }).waitFor();
		await page.keyboard.press('Escape');

		await mark('a turn after the upgrade: the report has no 5-hour window');
		await typeAndSend(page, `after ${uniq()} ${scriptTag(variant, 'default', { plan_usage: 'seven_day:25' })}`);
		await waitTurnSettled(page, { messagesAtLeast: 4 });
		await openPlan(page);
		await weekly(page, 75).waitFor({ timeout: 10_000 });
		expect((await fiveHour(page).count()) === 0, 'the old 5-hour reading is gone from the panel');
	}
};

await runJourney({ name: 'claude-plan-usage', cases: [upgrade], allow: [...DEV_INSTANCE_NOISE] });
