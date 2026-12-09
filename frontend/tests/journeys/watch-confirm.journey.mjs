// Journey: asking a no-project owner chat for a watch. The fake AI calls
// CreateWatch (after loading it with ToolSearch); past the chat's generic
// tool card, the app asks the owner one plain sentence (what is checked,
// when, what happens, what it may read, the daily cap) with no JSON in it.
// Approving creates the watch and it is listed with its next check; denying
// creates nothing.
//
// Cases:
//   daily      "every day at 7:00 AM": Approve, then the watch is listed
//              with a next check at 7:00 in its time zone
//   ci-main    "when CI fails on main": Approve, then the watch is listed
//              with its branch and conclusion filter
//   deny       Deny on the daily watch creates no watch
import { runJourney, fakeAiTag } from './runner.mjs';
import { api, expect, openNewChat, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

// The watch's own confirmation carries its sentence as the card description;
// the generic tool card before it has none.
const SENTENCE = '.enrichment-description-text';
const confirmCard = (page) => page.locator('.permission-panel', { has: page.locator(SENTENCE) }).last();
const prompt = confirmCard;

async function watchIds(page) {
	return new Set((await api(page, 'GET', '/watches')).watches.map((row) => row.id));
}

/** Stop what this case created, through the loopback owner listener. */
async function stopWatches(origin, before) {
	const read = await fetch(`${origin}/api/v1/watches`);
	if (!read.ok) throw new Error(`listing watches returned ${read.status}`);
	for (const row of (await read.json()).watches) {
		if (before.has(row.id) || row.status === 'stopped') continue;
		const stop = await fetch(`${origin}/api/v1/watches/${row.id}`, {
			method: 'PATCH',
			headers: { Origin: origin, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json' },
			body: JSON.stringify({ status: 'stopped' })
		});
		if (!stop.ok) throw new Error(`stopping watch ${row.id} returned ${stop.status}`);
	}
}

function ask(scenario) {
	return async (ctx) => {
		const { page, status, variant, deferCleanup } = ctx;
		await openNewChat(ctx);
		const before = await watchIds(page);
		const port = status.app.local_port;
		deferCleanup(() => stopWatches(`http://127.0.0.1:${port}`, before));
		await typeAndSend(page, `watch it ${uniq()} ${fakeAiTag(variant, scenario)}`);
		// A chat that asks before tools first shows the generic tool card with
		// the raw input; the watch's own plain sentence comes after it.
		const toolCard = page.locator('.permission-panel', { hasNot: page.locator(SENTENCE) });
		await toolCard.or(confirmCard(page)).first().waitFor({ timeout: 90_000 });
		if (await toolCard.count()) {
			await page.waitForTimeout(800);
			await toolCard.getByRole('button', { name: /^Approve/ }).click();
		}
		await confirmCard(page).waitFor({ timeout: 30_000 });
		// Past the arming window that holds back a stray click or Enter.
		await page.waitForTimeout(800);
		ctx.before = before;
	};
}

/** The sentence the owner reads, expanded past its "Show more" cut. */
async function readPrompt(page) {
	const more = prompt(page).getByRole('button', { name: 'Show more' });
	if (await more.count()) await more.click();
	return prompt(page).locator(SENTENCE).evaluate((el) => el.innerText.replace(/\s+/g, ' ').trim());
}

async function approveAndList(ctx, sentence, settled) {
	const { page, mark, log } = ctx;
	const text = await readPrompt(page);
	log(`prompt: ${text.slice(0, 900)}`);
	await mark('read the prompt');
	expect(text.includes(sentence), `the prompt says it plainly (${text})`);
	expect(!/[{}]/.test(text), `the prompt shows no JSON (${text})`);
	await mark('approve');
	await prompt(page).getByRole('button', { name: /^Approve/ }).click();
	// The same chat then asks before ListWatches, unless its mode allows it.
	const listCard = page.locator('.permission-panel', { hasText: 'Use ListWatches' });
	await listCard.or(page.getByText(settled)).first().waitFor({ timeout: 60_000 });
	if (await listCard.count()) {
		await page.waitForTimeout(800);
		await listCard.getByRole('button', { name: /^Approve/ }).click();
	}
	await waitTurnSettled(page, { text: settled, messagesAtLeast: 2 });
	const created = (await api(page, 'GET', '/watches')).watches.filter((row) => !ctx.before.has(row.id));
	log(`created: ${JSON.stringify(created).slice(0, 900)}`);
	expect(created.length === 1, `one watch was created (${created.length})`);
	return created[0];
}

const dailyCase = {
	name: 'daily',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask('watch-daily'),
	async act(ctx) {
		const row = await approveAndList(ctx, 'Check "the morning brief" every day at 7:00 AM', 'The morning check is set up.');
		expect(row.source.daily_at === '07:00' && typeof row.source.timezone === 'string', `daily at 7:00 with a zone (${JSON.stringify(row.source)})`);
		const local = new Intl.DateTimeFormat('en-US', {
			timeZone: row.source.timezone, hour: 'numeric', minute: '2-digit', hour12: false
		}).format(new Date(row.next_check_at));
		expect(local === '07:00', `the next check is at 7:00 ${row.source.timezone} (${row.next_check_at} = ${local})`);
	}
};

const ciCase = {
	name: 'ci-main',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask('watch-ci-main'),
	async act(ctx) {
		const row = await approveAndList(ctx, 'Check "CI on main" when a CI run on branch "main" in example/project fails', 'The CI watch is set up.');
		expect(row.filter.branch === 'main' && row.filter.conclusion === 'failure', `branch and conclusion filter (${JSON.stringify(row.filter)})`);
		expect(row.status === 'active', `the watch is active (${row.status})`);
	}
};

const denyCase = {
	name: 'deny',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask('watch-daily'),
	async act({ page, mark, before }) {
		expect((await readPrompt(page)).includes('Check "the morning brief" every day at 7:00 AM'), 'the prompt is the daily sentence');
		await mark('deny');
		await prompt(page).getByRole('button', { name: /^Deny/ }).click();
		await prompt(page).waitFor({ state: 'detached', timeout: 30_000 });
		// The script goes on to ListWatches; a chat that asks first gets a Deny there too.
		const listCard = page.locator('.permission-panel', { hasText: 'Use ListWatches' });
		await listCard.or(page.getByText('The morning check is set up.')).first().waitFor({ timeout: 60_000 });
		if (await listCard.count()) {
			await page.waitForTimeout(800);
			await listCard.getByRole('button', { name: /^Deny/ }).click();
		}
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		const created = (await api(page, 'GET', '/watches')).watches.filter((row) => !before.has(row.id));
		expect(created.length === 0, `no watch was created (${created.length})`);
	}
};

await runJourney({
	name: 'watch-confirm',
	cases: [dailyCase, ciCase, denyCase],
	allow: [...DEV_INSTANCE_NOISE]
});
