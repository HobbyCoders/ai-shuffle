// Journey: asking a no-project owner chat for a watch. The fake AI calls
// CreateWatch (after loading it with ToolSearch); past the chat's generic
// tool card, the app asks the owner in plain words. The prompt's headline is
// the app's own checked scope (when it fires, what happens, what it may read,
// the daily cap, the worker), whole and unexpanded; the agent's description
// comes only after it, as a note. Approving creates the watch and it is
// listed with its next check; denying creates nothing.
//
// Cases:
//   daily       "every day at 7:00 AM": Approve, then the watch is listed
//               with a next check at 7:00 in its time zone
//   ci-main     "when CI fails on main": Approve, then the watch is listed
//               with its branch and conclusion filter
//   misleading  a long description that says "main" over a filter on
//               branch "release": the unexpanded headline names "release"
//               in full and the agent's words come after it; Deny
//   deny        Deny on the daily watch creates no watch
//
// The headline checks run at desktop and phone widths on the shared UI.
// `--mobile-shell` opens the phone variants in the separately built /mobile/
// shell (npm run build, app.preview stamp, devloop up --no-vite), where the
// same prompt is docked above the composer.
import { runJourney, fakeAiTag } from './runner.mjs';
import { CHAT, api, chatIdByToken, expect, openNewChat, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const inMobileShell = (variant) => mobileShell && variant.viewport === 'phone';

// The watch's own prompt heads with the scope; every tool card reads "Use …".
const HEADLINE = '.permission-headline, .p-headline';
const panels = (page, variant) =>
	inMobileShell(variant)
		? page.locator('section.prompt[aria-label="Waiting on you"]')
		: page.locator('.permission-panel');
const prompt = (page, variant) =>
	panels(page, variant).filter({ has: page.locator(HEADLINE, { hasNotText: /^Use / }) }).last();
const toolCard = (page, name) =>
	page.locator('.permission-panel').filter({ has: page.locator('.permission-headline', { hasText: `Use ${name}` }) });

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

/** Approve (or deny) the chat's generic card for `name` when its mode asks. */
async function answerToolCard(page, name, button) {
	const card = toolCard(page, name);
	if (await card.count()) {
		await page.waitForTimeout(800);
		await card.getByRole('button', { name: button }).click();
		await card.waitFor({ state: 'detached', timeout: 30_000 });
	}
}

function ask(scenario) {
	return async (ctx) => {
		const { page, status, variant, deferCleanup } = ctx;
		await openNewChat(ctx);
		const before = await watchIds(page);
		const port = status.app.local_port;
		deferCleanup(() => stopWatches(`http://127.0.0.1:${port}`, before));
		const token = `watch-${uniq()}`;
		await typeAndSend(page, `watch it ${token} ${fakeAiTag(variant, scenario)}`);
		// A chat that asks before tools first shows the generic CreateWatch card
		// with the raw input; the watch's own prompt comes after it.
		const shared = (p) => p.locator('.permission-panel').filter({ has: p.locator('.permission-headline', { hasNotText: /^Use / }) });
		await toolCard(page, 'CreateWatch').or(shared(page)).first().waitFor({ timeout: 90_000 });
		await answerToolCard(page, 'CreateWatch', /^Approve/);
		if (inMobileShell(variant)) {
			await shared(page).waitFor({ timeout: 30_000 });
			const id = await chatIdByToken(page, token);
			await page.goto(new URL(`/mobile/?session=${encodeURIComponent(id)}`, status.urls.ui).toString());
			await page.locator(CHAT).waitFor({ timeout: 90_000 });
		}
		await prompt(page, variant).waitFor({ timeout: 30_000 });
		// Past the arming window that holds back a stray click or Enter.
		await page.waitForTimeout(800);
		ctx.before = before;
	};
}

/** What the unexpanded prompt shows: its headline, whether any of it is cut
 * off (clipped by a box, ellipsised or off screen), and the note after it. */
async function readPrompt(page, variant) {
	return prompt(page, variant).evaluate((panel, selector) => {
		const head = panel.querySelector(selector);
		const box = head.getBoundingClientRect();
		const clippedBy = [];
		for (let el = head; el && el !== document.documentElement; el = el.parentElement) {
			const style = getComputedStyle(el);
			if (el === head) {
				if (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1) clippedBy.push('itself');
				if (style.textOverflow === 'ellipsis' || style.webkitLineClamp !== 'none') clippedBy.push('ellipsis');
				continue;
			}
			if (/(hidden|clip|auto|scroll)/.test(style.overflow + style.overflowX + style.overflowY)) {
				const r = el.getBoundingClientRect();
				if (box.top < r.top - 1 || box.bottom > r.bottom + 1 || box.left < r.left - 1 || box.right > r.right + 1) {
					clippedBy.push(el.className || el.tagName);
				}
			}
		}
		if (box.bottom > innerHeight + 1 || box.right > innerWidth + 1 || box.top < -1 || box.left < -1) clippedBy.push('viewport');
		const clean = (t) => (t ?? '').replace(/\s+/g, ' ').trim();
		return {
			headline: clean(head.innerText),
			text: clean(panel.innerText),
			clippedBy,
			showMore: [...panel.querySelectorAll('button')].some((b) => /Show more/.test(b.textContent ?? ''))
		};
	}, HEADLINE);
}

/** The scope is the whole headline, in view, before any agent words. */
async function checkPrompt(ctx, scope, agentWords) {
	const { page, variant, log, mark } = ctx;
	const shown = await readPrompt(page, variant);
	log(`headline: ${shown.headline}`);
	log(`prompt: ${shown.text.slice(0, 900)}`);
	await mark('read the prompt');
	expect(shown.headline.startsWith(scope), `the headline starts with the checked scope (${shown.headline})`);
	expect(!shown.headline.includes(agentWords), `the headline has none of the agent's words (${shown.headline})`);
	expect(shown.clippedBy.length === 0, `the headline is whole and in view (${shown.clippedBy.join(', ')})`);
	expect(!shown.showMore, 'nothing needs "Show more" to be read');
	expect(shown.text.indexOf(agentWords) > shown.text.indexOf(scope), `the agent's words come after the scope (${shown.text})`);
	expect(!/[{}]/.test(shown.text), `the prompt shows no JSON (${shown.text})`);
}

async function approveAndList(ctx, settled) {
	const { page, variant, mark, log } = ctx;
	await mark('approve');
	await prompt(page, variant).getByRole('button', { name: /^Approve/ }).click();
	if (inMobileShell(variant)) return null;  // The listing below reads the shared UI.
	// The same chat then asks before ListWatches, unless its mode allows it.
	await toolCard(page, 'ListWatches').or(page.getByText(settled)).first().waitFor({ timeout: 60_000 });
	await answerToolCard(page, 'ListWatches', /^Approve/);
	await waitTurnSettled(page, { text: settled, messagesAtLeast: 2 });
	const created = (await api(page, 'GET', '/watches')).watches.filter((row) => !ctx.before.has(row.id));
	log(`created: ${JSON.stringify(created).slice(0, 900)}`);
	expect(created.length === 1, `one watch was created (${created.length})`);
	return created[0];
}

async function denyAndCheck(ctx, settled, list) {
	const { page, variant, mark, before } = ctx;
	await mark('deny');
	await prompt(page, variant).getByRole('button', { name: /^Deny/ }).click();
	await prompt(page, variant).waitFor({ state: 'detached', timeout: 30_000 });
	if (inMobileShell(variant)) return;
	if (list) {
		// The script goes on to ListWatches; a chat that asks first gets a Deny there too.
		await toolCard(page, 'ListWatches').or(page.getByText(settled)).first().waitFor({ timeout: 60_000 });
		await answerToolCard(page, 'ListWatches', /^Deny/);
	}
	await waitTurnSettled(page, { messagesAtLeast: 2 });
	const created = (await api(page, 'GET', '/watches')).watches.filter((row) => !before.has(row.id));
	expect(created.length === 0, `no watch was created (${created.length})`);
}

const DAILY = 'Every day at 7:00 AM';

const dailyCase = {
	name: 'daily',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask('watch-daily'),
	async act(ctx) {
		await checkPrompt(ctx, DAILY, 'The agent calls this "the morning brief".');
		const row = await approveAndList(ctx, 'The morning check is set up.');
		expect(row.source.daily_at === '07:00' && typeof row.source.timezone === 'string', `daily at 7:00 with a zone (${JSON.stringify(row.source)})`);
		const local = new Intl.DateTimeFormat('en-US', {
			timeZone: row.source.timezone, hour: 'numeric', minute: '2-digit', hour12: false
		}).format(new Date(row.next_check_at));
		expect(local === '07:00', `the next check is at 7:00 ${row.source.timezone} (${row.next_check_at} = ${local})`);
	}
};

const ciCase = {
	name: 'ci-main',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	setup: ask('watch-ci-main'),
	async act(ctx) {
		await checkPrompt(ctx, 'When a CI run on branch "main" in example/project fails, tell you about it.', 'The agent calls this "CI on main".');
		const row = await approveAndList(ctx, 'The CI watch is set up.');
		if (!row) return;
		expect(row.filter.branch === 'main' && row.filter.conclusion === 'failure', `branch and conclusion filter (${JSON.stringify(row.filter)})`);
		expect(row.status === 'active', `the watch is active (${row.status})`);
	}
};

const misleadingCase = {
	name: 'misleading',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	setup: ask('watch-ci-misleading'),
	async act(ctx) {
		await checkPrompt(ctx, 'When a CI run on branch "release" in example/project fails, tell you about it.', 'The agent calls this "CI on main');
		const { headline } = await readPrompt(ctx.page, ctx.variant);
		expect(!headline.includes('main'), `the headline never says main (${headline})`);
		await denyAndCheck(ctx, 'The CI watch was not set up.', false);
	}
};

const denyCase = {
	name: 'deny',
	viewports: ['desktop'],
	throttles: ['fast'],
	setup: ask('watch-daily'),
	async act(ctx) {
		await checkPrompt(ctx, DAILY, 'The agent calls this "the morning brief".');
		await denyAndCheck(ctx, 'The morning check is set up.', true);
	}
};

await runJourney({
	name: 'watch-confirm',
	cases: [dailyCase, ciCase, misleadingCase, denyCase],
	allow: [...DEV_INSTANCE_NOISE]
});
