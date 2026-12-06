// Journey: a tool call that needs the person's approval. The chat runs
// under Ask first, so the fake AI's `[script:tool-bash]` call (Bash, or one
// run_python cell on the native engine's code mode) stops at the approval
// prompt. The prompt must say in plain words what will run, with the exact
// input readable before approving, the safety note outside the code, and no
// raw tool id. Approving runs the call and the turn finishes.
//
// Cases:
//   approve   the prompt names the call plainly and shows its code, with
//             focus on the prompt; Approve runs it and the reply lands
//   deny      Deny declines it and the prompt closes
//
// Hosted journeys run the shared desktop UI at desktop and phone widths (the
// modal prompt). `--mobile-shell` opens the phone variants in the separately
// built /mobile/ shell (npm run build, app.preview stamp, devloop up
// --no-vite), where the same request is docked above the composer.
import { runJourney, fakeAiTag } from './runner.mjs';
import { PROJECT, CHAT, chatIdByToken, expect, openNewChat, pickAccess, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const inMobileShell = (variant) => mobileShell && variant.viewport === 'phone';

const prompt = (page, variant) =>
	inMobileShell(variant)
		? page.locator('section.prompt[aria-label="Waiting on you"]').last()
		: page.locator('.permission-panel').last();

/** Ask through the shared UI; then (mobile shell) reopen the chat there. */
async function ask(ctx) {
	const { page, status, variant } = ctx;
	await openNewChat(ctx, { project: PROJECT });
	await pickAccess(page, 'Ask first');
	await page.waitForTimeout(600);
	const token = `approve-${uniq()}`;
	await typeAndSend(page, `run it ${token} ${fakeAiTag(variant, 'tool-bash')}`);
	if (inMobileShell(variant)) {
		await page.locator('.permission-headline').waitFor({ timeout: 90_000 });
		const id = await chatIdByToken(page, token);
		await page.goto(new URL(`/mobile/?session=${encodeURIComponent(id)}`, status.urls.ui).toString());
		await page.locator(CHAT).waitFor({ timeout: 90_000 });
	}
	await prompt(page, variant).locator('.permission-headline, .p-headline').waitFor({ timeout: 90_000 });
	// Past the arming window that holds back a stray click or Enter.
	await page.waitForTimeout(800);
	return token;
}

async function readPrompt(page, variant) {
	return prompt(page, variant).evaluate((el) => ({
		text: el.innerText,
		headline: el.querySelector('.permission-headline, .p-headline')?.textContent?.trim() ?? '',
		code: [...el.querySelectorAll('pre')].map((p) => p.textContent ?? ''),
		openCode: [...el.querySelectorAll('pre')].filter((p) => !p.closest('details:not([open])')).map((p) => p.textContent ?? ''),
		note: el.querySelector('.permission-note, .p-note')?.textContent?.trim() ?? '',
		focused: el.contains(document.activeElement)
	}));
}

/** What the prompt must say for the fake AI's one call, Bash or a Python cell. */
function checkPrompt(shown) {
	expect(!/\brun_python\b/.test(shown.text), `the prompt shows no raw tool id (${shown.text})`);
	if (shown.headline.startsWith('Run Python code')) {
		expect(shown.openCode.some((c) => c.includes("Bash(command='echo hello from fake ai')")), `the cell's code is shown open (${JSON.stringify(shown.openCode)})`);
		expect(shown.code.every((c) => !/security boundary|Review the code/.test(c)), 'the safety note is not inside the code block');
		expect(/Review the code/.test(shown.note), `the safety note is shown beside the code (${shown.note})`);
	} else {
		expect(shown.headline === 'Run a shell command: echo hello from fake ai', `the headline says what will run (${shown.headline})`);
		expect(shown.code.some((c) => c.includes('echo hello from fake ai')), 'the exact command is under it');
	}
}

const approveCase = {
	name: 'approve',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask,
	async act({ page, variant, mark, log }) {
		const shown = await readPrompt(page, variant);
		log(`prompt: ${JSON.stringify(shown).slice(0, 900)}`);
		await mark('read the prompt');
		checkPrompt(shown);
		if (!inMobileShell(variant)) expect(shown.focused, 'focus is on the prompt');
		await mark('approve');
		const approve = inMobileShell(variant)
			? prompt(page, variant).locator('button.rail-end.approve')
			: prompt(page, variant).getByRole('button', { name: /^Approve/ });
		await approve.click();
		await waitTurnSettled(page, { text: 'All done.', messagesAtLeast: 2 });
		expect((await page.locator('.permission-panel, .p-headline').count()) === 0, 'the prompt closed');
	}
};

const denyCase = {
	name: 'deny',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask,
	async act({ page, variant, mark }) {
		checkPrompt(await readPrompt(page, variant));
		await mark('deny');
		const deny = inMobileShell(variant)
			? prompt(page, variant).locator('button.rail-end.deny')
			: prompt(page, variant).getByRole('button', { name: /^Deny/ });
		await deny.click();
		await page.locator('.permission-panel, .p-headline').first().waitFor({ state: 'detached', timeout: 30_000 });
		await mark('the prompt closed');
	}
};

await runJourney({
	name: 'approval-prompt',
	cases: [approveCase, denyCase],
	allow: [...DEV_INSTANCE_NOISE]
});
