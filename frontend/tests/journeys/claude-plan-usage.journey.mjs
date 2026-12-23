// Journey: Claude plan windows after a plan change. A plan without a 5-hour
// window (Max upgraded to Ultra) makes Claude Code report the weekly window
// alone. The usage panel must drop the 5-hour reading it had, not keep its
// "% left" until that window's reset. Settings > Usage draws the same reading:
// ProviderUsageList.test.ts.
//
// The dev instance's fake `claude` posts the reports to the app's mod bridge,
// as Claude Code's mod does (`plan_usage=` tag, percent used).
import { runJourney } from './runner.mjs';
import { PROJECT, expect, gotoApp, pick, pickAccess, pickProject, scriptTag, typeAndSend, uniq, waitChat, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const CLAUDE_AGENT = 'Dev (Claude Code)';

const panel = (page) => page.getByRole('dialog', { name: 'Context and usage' });
const fiveHour = (page) => panel(page).getByText(/^97% left$/);
const weekly = (page, left) => panel(page).getByText(new RegExp(`^${left}% left$`)).first();

/** Open the usage panel with the Subscriptions group and the Claude row expanded. */
async function openPanel(page) {
	if (!(await panel(page).isVisible())) await page.locator('.usage-indicator').first().click();
	await panel(page).waitFor();
	for (const name of [/^Subscriptions/, /^Plan usage limits/]) {
		const header = panel(page).getByRole('button', { name }).first();
		await header.waitFor();
		if ((await header.getAttribute('aria-expanded')) !== 'true') await header.click();
	}
}

const upgrade = {
	name: 'upgrade',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup({ page, status }) {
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
	},
	async act({ page, mark, variant }) {
		await mark('a turn on a plan with a 5-hour window');
		await typeAndSend(page, `before ${uniq()} ${scriptTag(variant, 'default', { plan_usage: 'five_hour:3,seven_day:24' })}`);
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await openPanel(page);
		await fiveHour(page).first().waitFor({ timeout: 10_000 });
		await weekly(page, 76).waitFor({ timeout: 10_000 });
		await page.keyboard.press('Escape');

		await mark('a turn after the upgrade: the report has no 5-hour window');
		await typeAndSend(page, `after ${uniq()} ${scriptTag(variant, 'default', { plan_usage: 'seven_day:25' })}`);
		await waitTurnSettled(page, { messagesAtLeast: 4 });
		await openPanel(page);
		await weekly(page, 75).waitFor({ timeout: 10_000 });
		expect((await fiveHour(page).count()) === 0, 'the old 5-hour reading is gone from the panel');
	}
};

await runJourney({ name: 'claude-plan-usage', cases: [upgrade], allow: [...DEV_INSTANCE_NOISE] });
