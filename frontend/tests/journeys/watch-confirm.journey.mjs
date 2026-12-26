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
//   queued      a watch queued behind a started chat's request: Allow All
//               approves that request, skips the watch, and the watch's own
//               card then shows the scope headline; Deny
//   during-call a watch asked for on a call (fake voice): the voice sends the
//               caller to the card after the call and asks no yes or no; no
//               card covers the call; after hanging up the card shows the
//               scope headline; Deny
//   own-chat   Approve a watch in a new chat X: X lists it under the last
//              reply (on a phone with no text under an action); the seeded
//              chat Y neither lists nor counts it; after X is deleted, Y
//              lists it with Pause and Stop
//   deny       Deny on the daily watch creates no watch
//
// The headline checks run at desktop and phone widths on the shared UI.
// `--mobile-shell` opens the phone variants in the separately built /mobile/
// shell (npm run build, app.preview stamp, devloop up --no-vite), where the
// same prompt is docked above the composer.
import { runJourney, fakeAiTag } from './runner.mjs';
import {
	CHAT, api, chatIdByToken, expect, gotoApp, isPhone, openNewChat, pickAccess, seededChatId, slideToApprove, typeAndSend, uniq, waitChatOpen, waitTurnSettled
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { callButton, callSession, endCall, fakeVoiceLog, spokenNotes, startCall, voiceBrowser } from './lib/voice.mjs';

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
		Object.assign(ctx, { before, token });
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
	if (inMobileShell(variant)) {
		await slideToApprove(prompt(page, variant));
		await prompt(page, variant).waitFor({ state: 'detached', timeout: 30_000 });
	} else await prompt(page, variant).getByRole('button', { name: /^Approve/ }).click();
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

/** The id of the chat the parent's StartSession call started (its result names it). */
async function startedChildId(page, parentId) {
	const parent = await api(page, 'GET', `/sessions/${parentId}`);
	const started = (parent.messages ?? []).find((m) => m.tool_name === 'StartSession' && m.toolResult);
	const id = String(started?.toolResult ?? '').match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/)?.[0];
	if (!id || id === parentId) throw new Error(`no started chat in the StartSession result (${started?.toolResult})`);
	return id;
}

/** Delete a chat through the loopback owner listener (the runner deletes only chats the page made). */
async function deleteChat(origin, id) {
	const del = await fetch(`${origin}/api/v1/sessions/${encodeURIComponent(id)}`, {
		method: 'DELETE',
		headers: { Origin: origin, 'Sec-Fetch-Site': 'same-origin' }
	});
	if (!del.ok && del.status !== 404) throw new Error(`deleting chat ${id} returned ${del.status}`);
}

// The card on top of the queue (requests[0]); the child's SendMessage request.
const topHeadline = (page) => page.locator('.permission-panel .permission-headline').first();
const CHILD_ASK = /^Use SendMessage/;

/** The child's SendMessage row once it has a result (the request was answered). */
async function childAnswer(page, childId) {
	for (let attempt = 0; attempt < 40; attempt++) {
		const child = await api(page, 'GET', `/sessions/${childId}`);
		const row = (child.messages ?? []).find((m) => m.tool_name === 'SendMessage' && m.toolResult);
		if (row) return row;
		await page.waitForTimeout(500);
	}
	return null;
}

/**
 * A watch queued behind a started chat's request. The chat asks first, so the
 * child it starts asks first too and its SendMessage waits here; the chat then
 * switches to Bypass, which releases its own waiting "Use CreateWatch" but never
 * the watch's confirmation or the child's request. Allow All approves the
 * child's request and skips the watch, whose card then comes up alone with the
 * scope as its headline.
 */
const queuedCase = {
	name: 'queued',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page, status, variant, deferCleanup } = ctx;
		// The phone shell's dock answers one request at a time and has no Allow All.
		if (inMobileShell(variant)) return;
		await openNewChat(ctx);
		const before = await watchIds(page);
		const origin = `http://127.0.0.1:${status.app.local_port}`;
		deferCleanup(() => stopWatches(origin, before));
		await pickAccess(page, 'Ask first');
		const token = `queued-${uniq()}`;
		// The chat's own steps are slow, so the child's request is asked first.
		await typeAndSend(page, `queue it ${token} [script:watch-queued latency_ms=3000]`);
		const parentId = await chatIdByToken(page, token);
		await topHeadline(page).filter({ hasText: /^Start a/ }).waitFor({ timeout: 60_000 });
		await page.waitForTimeout(800);
		await page.locator('.permission-panel').first().getByRole('button', { name: /^Approve/ }).click();
		await topHeadline(page).filter({ hasText: CHILD_ASK }).waitFor({ timeout: 60_000 });
		const childId = await startedChildId(page, parentId);
		deferCleanup(() => deleteChat(origin, childId));
		// Bypass from here on: the chat's own calls no longer ask (a waiting one
		// is released); the watch's confirmation still does.
		await api(page, 'PUT', `/sessions/${parentId}/permission-mode`, { permission_mode: 'bypassPermissions' });
		await page.getByText('Allow All skips watches').waitFor({ timeout: 60_000 });
		Object.assign(ctx, { before, childId });
	},
	async act(ctx) {
		const { page, mark, log } = ctx;
		if (inMobileShell(ctx.variant)) return;
		const header = page.locator('.queue-header');
		log(`queue: ${(await header.innerText()).replace(/\s+/g, ' ')}`);
		const top = (await topHeadline(page).innerText()).trim();
		log(`top card: ${top}`);
		expect(CHILD_ASK.test(top), 'the child request is on top, the watch behind it');
		expect(/\b2\b/.test(await header.innerText()), 'the queue counts both requests');
		await page.waitForTimeout(800);
		await mark('allow all');
		await page.getByRole('button', { name: 'Allow All' }).click();
		// The queue drops to the watch alone: no header, no count, no Allow All.
		await header.waitFor({ state: 'detached', timeout: 30_000 });
		await prompt(page, ctx.variant).waitFor({ timeout: 30_000 });
		await page.waitForTimeout(800);
		expect(await page.getByRole('button', { name: 'Allow All' }).count() === 0, 'no Allow All for the watch alone');
		expect(await page.locator('.permission-panel').count() === 1, 'one card left, the watch');
		// The child's request was allowed: its call ran and has a result.
		const answered = await childAnswer(page, ctx.childId);
		log(`child call: ${String(answered?.toolResult ?? 'no result').slice(0, 160)}`);
		expect(answered && !/denied|declined/i.test(String(answered.toolResult)), 'Allow All allowed the child request');
		// The watch is still waiting and its card shows the whole scope.
		await checkPrompt(ctx, 'When a CI run on branch "main" in example/project fails, tell you about it.', 'The agent calls this "CI on main".');
		const created = (await api(page, 'GET', '/watches')).watches.filter((row) => !ctx.before.has(row.id));
		expect(created.length === 0, `Allow All created no watch (${created.length})`);
		await denyAndCheck(ctx, 'The CI watch was not set up.', false);
	}
};

/**
 * A watch asked for on a call (the fake voice provider): nothing checks what
 * the voice says, so no spoken answer decides a watch. The voice is told to
 * send the caller to the card after the call; the card is hidden while the
 * call runs, like every card (VM23), and comes up with the scope once it ends.
 */
const duringCallCase = {
	name: 'during-call',
	viewports: ['desktop'],
	throttles: ['fast'],
	async setup(ctx) {
		const { page, status, deferCleanup } = ctx;
		if (inMobileShell(ctx.variant)) return;
		await openNewChat(ctx);
		const before = await watchIds(page);
		const origin = `http://127.0.0.1:${status.app.local_port}`;
		deferCleanup(() => stopWatches(origin, before));
		// Bypass: the chat's own CreateWatch call does not ask; its confirmation does.
		await pickAccess(page, 'Bypass');
		await typeAndSend(page, `[voice:watch-ci] call-${uniq()}`);
		await waitTurnSettled(page, { messagesAtLeast: 2 });
		await callButton(page).first().waitFor({ timeout: 30_000 });
		Object.assign(ctx, { before });
	},
	async act(ctx) {
		const { page, mark, status, log, variant } = ctx;
		if (inMobileShell(variant)) return;
		const voice = fakeVoiceLog(status);
		const seq = voice.mark();
		await mark('start the call; the caller asks for a CI watch');
		await startCall(page, { timeout: 45_000 });
		const session = await callSession(voice, seq, 'watch-ci');
		await voice.waitFor(seq, (es) => es.find((e) => e.kind === 'handoff'), 'the hand-off to the chat agent');
		const said = await voice.waitFor(seq, (es) => spokenNotes(es, session).find((e) => e.text.includes('watch is waiting')),
			'the watch line said aloud', { timeout: 90_000 });
		log(`said: ${said.text}`);
		expect(said.text.includes('approve or decline it on its card on screen after this call'), `the voice sends the caller to the card after the call (${said.text})`);
		expect(!/Approval needed/.test(said.text), 'the voice asks no yes-or-no question for a watch');
		// While the call runs: no card, no watch, and a spoken yes decides nothing.
		await page.waitForTimeout(3000);
		expect(await panels(page, variant).count() === 0, 'no permission card over the call controls');
		expect((await api(page, 'GET', '/watches')).watches.filter((row) => !ctx.before.has(row.id)).length === 0, 'no watch during the call');
		await mark('end the call');
		await endCall(page);
		// The confirmation is still pending: its card comes up with the whole scope.
		await prompt(page, variant).waitFor({ timeout: 30_000 });
		await page.waitForTimeout(800);
		await checkPrompt(ctx, 'When a CI run on branch "main" in example/project fails, tell you about it.', 'The agent calls this "CI on main".');
		await denyAndCheck(ctx, 'The CI watch is set up.', true);
	}
};

/** Open the list under the last reply (if this chat shows one) and return its toggle, or null. */
async function openInlineList(page) {
	const toggle = page.getByTestId('tasks-toggle');
	if (!(await toggle.count())) return null;
	if ((await toggle.getAttribute('aria-expanded')) !== 'true') await toggle.click();
	return toggle;
}

/**
 * Nothing in the row overlaps an action, nothing runs off screen, and the
 * time and cost are never cut short (the name and worker may truncate).
 */
async function rowLayout(row) {
	return row.evaluate((el) => {
		const box = (n) => n.getBoundingClientRect();
		const meet = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
		const actions = [...el.querySelectorAll('.row-actions button')].map(box);
		const texts = [...el.querySelectorAll('.row-name, .meta-time, .meta-cost, .meta-place')].map((n) => ({ cls: n.className, r: box(n) }));
		return {
			width: innerWidth,
			actions: actions.length,
			overlaps: texts.filter((t) => actions.some((a) => meet(a, t.r))).map((t) => t.cls),
			offscreen: [...actions, ...texts.map((t) => t.r)].some((r) => r.right > innerWidth + 0.5 || r.left < -0.5),
			cut: [...el.querySelectorAll('.meta-time, .meta-cost')].filter((n) => n.scrollWidth > n.clientWidth + 1).map((n) => n.className),
			smallestTap: Math.min(...actions.map((a) => Math.min(a.width, a.height)))
		};
	});
}

/** rowLayout at the phone's own width and again at 320px. */
async function expectPhoneRow(page, row, log, where) {
	const size = page.viewportSize();
	try {
		for (const width of [size.width, 320]) {
			await page.setViewportSize({ width, height: size.height });
			await row.scrollIntoViewIfNeeded();
			const layout = await rowLayout(row);
			log(`${where} row layout: ${JSON.stringify(layout)}`);
			expect(layout.overlaps.length === 0, `${where} at ${width}px: no text under an action (${layout.overlaps.join(', ')})`);
			expect(!layout.offscreen, `${where} at ${width}px: nothing in the row runs off screen`);
			expect(layout.cut.length === 0, `${where} at ${width}px: the time and cost are not cut short (${layout.cut.join(', ')})`);
		}
	} finally {
		await page.setViewportSize(size);
	}
}

/**
 * A chat lists the watches it created (#2261 follow-up). The watch is created
 * for real (CreateWatch from a new chat X, approved); X lists it, the seeded
 * chat Y neither lists nor counts it, and once X is deleted, Y lists it, so
 * it can still be paused or stopped.
 */
const ownChatCase = {
	name: 'own-chat',
	viewports: ['desktop', 'phone'],
	throttles: ['fast'],
	allow: [{
		kind: 'failed_requests', status: 404, url: /\/sessions\/[^/]+\/state$/,
		reason: 'by design: chat Y asks whether the deleted chat X still exists, and the 404 is what says it is gone (stores/watch-chats.ts)'
	}],
	setup: ask('watch-ci-main'),
	async act(ctx) {
		const { page, status, variant, mark, log } = ctx;
		const row = await approveAndList(ctx, 'The CI watch is set up.');
		if (!row) return;
		const chatX = row.creating_session_id;
		const openChat = await chatIdByToken(page, ctx.token);
		expect(openChat === chatX, `the watch was created by the open chat (${chatX}, open ${openChat})`);
		const watchRow = page.locator(`[data-row="watch:${row.id}"]`);

		await mark('chat X lists its watch');
		await page.getByTestId('tasks-toggle').waitFor({ timeout: 30_000 });
		await openInlineList(page);
		await watchRow.waitFor({ timeout: 30_000 });
		if (isPhone(variant)) await expectPhoneRow(page, watchRow, log, 'chat X');

		await mark('chat Y neither lists nor counts it');
		const listed = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/watches', { timeout: 30_000 });
		await gotoApp(page, status, `/?session=${encodeURIComponent(seededChatId(status, 'no_project'))}`);
		await listed;
		await waitChatOpen(page);
		expect(await watchRow.count() === 0, 'chat Y does not list chat X\'s watch');
		const toggle = await openInlineList(page);
		if (toggle) {
			const label = (await toggle.innerText()).replace(/\s+/g, ' ');
			const own = await page.locator('[data-row^="watch:"]').count();
			const counted = Number(label.match(/(\d+) watch/)?.[1] ?? 0);
			log(`chat Y head: ${label} (${own} watch rows)`);
			expect(counted === own, `chat Y counts only the watches it lists (${label}; ${own} rows)`);
		} else {
			log('chat Y shows no task list: no line counts the watch');
		}

		await mark('delete chat X: chat Y lists its watch');
		await deleteChat(`http://127.0.0.1:${status.app.local_port}`, chatX);
		// The deletion broadcast marks X as gone (watch-chats markDeleted), so the
		// row appears at once: well inside the 120s an "exists" answer is kept and
		// the watches poll, whatever Y had learned about X before.
		await page.getByTestId('tasks-toggle').waitFor({ timeout: 10_000 });
		await openInlineList(page);
		await watchRow.waitFor({ timeout: 10_000 });
		if (isPhone(variant)) await expectPhoneRow(page, watchRow, log, 'chat Y');
		expect(await watchRow.getByRole('button', { name: /^Pause watch/ }).count() === 1, 'the watch can still be paused from chat Y');
		expect(await watchRow.getByRole('button', { name: /^Stop watch/ }).count() === 1, 'the watch can still be stopped from chat Y');
		expect(await watchRow.getByRole('button', { name: /^Open the chat for watch/ }).count() === 1, 'the row still offers the chat it reports to');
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
	// The during-call case needs the fake microphone; the others ignore it.
	browser: voiceBrowser,
	cases: [dailyCase, ciCase, misleadingCase, queuedCase, duringCallCase, ownChatCase, denyCase],
	allow: [...DEV_INSTANCE_NOISE]
});
