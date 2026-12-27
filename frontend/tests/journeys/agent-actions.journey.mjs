// Journey: what the always-on agent wants to do arrives as approval cards
// inside its posts, and the owner decides each one there (#2261 phase 2).
//
// Each card shows exactly what goes out (To, Subject, the whole body) with
// Approve, Edit (the body only) and Skip; a never-kind (a refund) arrives
// handed to the owner with Done and Dismiss. A strip above the composer, in
// the agent's conversation only, counts what waits and jumps to the oldest
// card with a ring. An unsure send opens with It went, It didn't go and Send
// again, which goes on the same card. A coding session's long prompt starts
// folded and opens whole. Guards: a card drawn twice, a decision that does not
// send the hash of what the card draws (an edited send that ended unsure
// included), an edit that changes anything but the body, a link or image in
// the body rendered, a decided card that still offers buttons, the strip's
// count not following or its edges off the composer's, the jump not ringing
// or focusing the card, Send again drawing a second card, a card or button
// running outside the chat at 412 and 360 px (a 200-character unbroken string
// in a body and a hand-off).
//
// The agent is simulated in the page (lib/owner-agent.mjs), its actions API
// included: decisions are answered the way the server answers them (the
// current hash required). The server side (agent_actions.decide, the
// executor pass) is covered by tests/core/test_agent_actions.py and checked
// by hand on a dev instance.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, showSidebar, waitChat, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { agentRow, deliverAgentPost, simulateOwnerAgent } from './lib/owner-agent.mjs';
import { frames, markTime } from './lib/timeline.mjs';

const DELIVERED = 'the cards arrive';
const DONE = 'all decided';
// 200 characters with no space: a card must wrap it, never run off the phone.
const UNBROKEN = `https://files.example/${'x'.repeat(178)}`;
const HOSTILE = `Thanks Dana, Friday works.\n\n![pixel](https://tracker.example/p.gif) [details](https://tracker.example/?d=secret) <img src=x onerror="alert(1)">\n\n${UNBROKEN}`;
const EDITED = 'Hi Kim,\n\nThursday at 3 works better for me. See you then.';
const PROMPT = Array.from({ length: 40 }, (_, i) => `Step ${i + 1}: open the module, run its tests and write down what changed.`).join('\n');

// A hash is 64 hex digits: a card whose post carries anything else is dropped,
// so every letter here is a hex digit.
const hash = (c) => c.repeat(64);
const ago = (hours) => new Date(Date.now() - hours * 3_600_000).toISOString();

function email(id, { summary, to, subject, body, kind = 'mail.reply', status = 'waiting', hours, letter }) {
	const card = {
		type: 'email', kind, account: 'Work mail', from: 'me@example.com', to: [to], cc: [], bcc: [],
		subject, body, in_reply_to: kind === 'mail.reply' ? { from: to, subject } : null, note: null
	};
	return action(id, { kind, summary, status, hours, letter, card, payload: { to: [to], subject, body } });
}

function action(id, { kind, summary, status, hours, letter, card, payload, rule = 'ask', decision = null }) {
	return {
		id, agent_id: 'journey-agent', code: String(1000 + letter.charCodeAt(0)), kind,
		provider: 'journey', status, summary, why: 'You asked me to answer scheduling mail for you.', rule,
		payload, payload_hash: hash(letter), original_payload: null, edited: false, post_id: `action-${id}`,
		watch_id: null, event_id: null, run_session_id: null, replaces_id: null, depends_on: null,
		decision, decided_via: decision ? 'app' : null, attempts: decision ? 1 : 0, result: null, error: null,
		task_id: null, decided_at: decision ? ago(hours) : null, executed_at: null,
		created_at: ago(hours), updated_at: ago(hours), card
	};
}

const DECIDE_ACTIONS = [
	email('act-dana', { summary: 'Reply to Dana about Friday', to: 'dana@example.com', subject: 'Re: Friday', body: HOSTILE, hours: 4, letter: 'a' }),
	email('act-kim', { summary: 'Reply to Kim about the meeting', to: 'kim@example.com', subject: 'Re: Meeting time', body: 'Hi Kim,\n\nWednesday works.', hours: 3, letter: 'b' }),
	action('act-trash', {
		kind: 'mail.trash', summary: 'Move a newsletter to Trash', status: 'waiting', hours: 2, letter: 'c',
		card: { type: 'trash', kind: 'mail.trash', account: 'Work mail', from: 'me@example.com', message: { from: 'news@example.com', subject: 'This week in gadgets', date: 'Wed 9 Dec' }, note: null },
		payload: { message_id: 'm-1' }
	}),
	action('act-refund', {
		kind: 'money.refund', summary: 'Refund the duplicate order', status: 'handed', hours: 1, letter: 'd', rule: 'never',
		// A long unbroken key and value: the label column is capped, both wrap.
		card: { type: 'handoff', fields: { order: 'A-1042', amount: '$18.00', duplicate_order_confirmation_reference_number: UNBROKEN } },
		payload: { order: 'A-1042', amount: '$18.00' }
	})
];

// Lee's was edited before it was approved: the post still carries the
// proposal's hash ('f'), the stored row the edit's ('9'). Settling it must
// send the hash of the edited version the card draws.
const LEE_EDITED = 'Hi Lee,\n\nHere is the agenda, with the room added.';
const UNSURE_ACTIONS = [
	email('act-sam', { summary: 'Send Sam the invoice', kind: 'mail.send', to: 'sam@example.com', subject: 'Invoice 42', body: `Hi Sam,\n\nThe invoice is attached.\n\n${UNBROKEN}`, status: 'unsure', hours: 2, letter: 'e' }),
	email('act-lee', { summary: 'Send Lee the agenda', kind: 'mail.send', to: 'lee@example.com', subject: 'Agenda', body: 'Hi Lee,\n\nHere is the agenda.', status: 'unsure', hours: 1, letter: 'f' })
].map((a) => ({ ...a, decision: 'approve', decided_via: 'app', decided_at: a.created_at, attempts: 1 }))
	.map((a) => a.id !== 'act-lee' ? a : {
		...a, entry_hash: a.payload_hash, payload_hash: hash('9'), edited: true, original_payload: a.payload,
		payload: { ...a.payload, body: LEE_EDITED }, card: { ...a.card, body: LEE_EDITED }, proposed_card: a.card
	});

const SESSION_ACTIONS = [
	action('act-run', {
		kind: 'session.start', summary: 'Start a session to fix the flaky checkout test', status: 'waiting', hours: 1, letter: '8',
		card: { type: 'session.start', project: { id: 'p1', name: 'Shop site' }, prompt: PROMPT, model: 'model-x', model_label: 'Model X' },
		payload: { project_id: 'p1', prompt: PROMPT, model: 'model-x' }
	})
];

/** One post per action, as the agent posts them (with what was proposed, before any edit). */
async function deliver(page, conversation, actions) {
	for (const [i, a] of actions.entries()) {
		const entry = { action_id: a.id, code: a.code, kind: a.kind, summary: a.summary, card: a.proposed_card ?? a.card, payload_hash: a.entry_hash ?? a.payload_hash };
		const reached = await deliverAgentPost(page, conversation, { post_id: a.post_id, text: a.summary, proposed_actions: [entry] }, { seq: 1_000_000 + i });
		expect(reached > 0, 'the conversation had an open feed to deliver into');
	}
	await page.locator('[data-agent-action]').nth(actions.length - 1).waitFor({ timeout: 15_000 });
	await page.waitForFunction((n) => {
		const cards = [...document.querySelectorAll('[data-agent-action]')];
		return cards.length === n && cards.every((c) => !['loading', 'missing'].includes(c.getAttribute('data-action-status')));
	}, actions.length, { timeout: 15_000 });
}

const lastDecision = (page) => page.evaluate(() => window.__agentDecisions.at(-1));
const cardOf = (page, id) => page.locator(`[data-agent-action="${id}"]`);

async function decided(page, id, status) {
	await page.waitForFunction(([id, status]) => document.querySelector(`[data-agent-action="${id}"]`)?.getAttribute('data-action-status') === status, [id, status], { timeout: 10_000 });
	const card = cardOf(page, id);
	expect((await card.locator('.actions button').count()) === 0, `${id}: a decided card offers no buttons`);
	return ((await card.getByTestId('action-outcome').textContent()) || '').trim();
}

/** Every card, its buttons and the strip stay inside the chat at this width. */
async function checkLayout(page, where) {
	const report = await page.evaluate(() => {
		const width = document.documentElement.clientWidth;
		const out = [];
		for (const el of document.querySelectorAll('[data-agent-action], [data-agent-action] button, [data-testid="waiting-strip"]')) {
			const r = el.getBoundingClientRect();
			if (r.width && (r.left < -0.5 || r.right > width + 0.5)) out.push(`${el.tagName.toLowerCase()} ${el.textContent.trim().slice(0, 24)} [${Math.round(r.left)}, ${Math.round(r.right)}]`);
		}
		// Buttons in one card's row never sit on top of each other.
		const overlaps = [];
		for (const row of document.querySelectorAll('[data-agent-action] .actions')) {
			const rects = [...row.querySelectorAll('button')].map((b) => b.getBoundingClientRect());
			for (let i = 0; i < rects.length; i++) for (let j = i + 1; j < rects.length; j++) {
				const [a, b] = [rects[i], rects[j]];
				if (a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5) overlaps.push(row.closest('[data-agent-action]').getAttribute('data-agent-action'));
			}
		}
		return { width, scroll: document.documentElement.scrollWidth, out, overlaps };
	});
	expect(report.out.length === 0, `${where}: nothing runs outside the page, got ${JSON.stringify(report.out)}`);
	expect(report.overlaps.length === 0, `${where}: no buttons overlap, got ${JSON.stringify(report.overlaps)}`);
	expect(report.scroll <= report.width, `${where}: the page does not scroll sideways (${report.scroll} > ${report.width})`);
}

/** Two animation frames: a resize has been laid out and painted. */
const painted = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));

/** The phone variant runs at the 412 px the phone card is designed for. */
async function phoneWidth(page, variant, width = 412) {
	if (variant.viewport !== 'phone') return;
	await page.setViewportSize({ width, height: page.viewportSize().height });
	await page.waitForFunction((w) => document.documentElement.clientWidth === w, width, { timeout: 5_000 });
	await painted(page);
}

/**
 * On the phone, also at 360 px (the narrowest phone it is checked at), then
 * back. `also` runs there too, before the width is restored.
 */
async function checkNarrowest(page, variant, where, also = null) {
	if (variant.viewport !== 'phone') return;
	await phoneWidth(page, variant, 360);
	await checkLayout(page, `360px ${where}`);
	if (also) await also(`360px ${where}`);
	await phoneWidth(page, variant, 412);
}

/**
 * Scroll a card's button (its last, unless named) to the transcript's foot,
 * where "Jump to latest" floats, then on past it: the button is off every card
 * button at each stop, gone only while it would lie on one (never over a card's
 * text), and is back once the card has moved on.
 */
async function checkJumpClear(page, id, where, button = '.actions button') {
	const jump = page.locator('.jump-latest');
	const last = cardOf(page, id).locator(button).last();
	const scrollBy = (px, to = null) => page.evaluate(([px, to]) => {
		let el = document.querySelector('[data-agent-action]');
		while (el && !(el.scrollHeight > el.clientHeight && /auto|scroll/.test(getComputedStyle(el).overflowY))) el = el.parentElement;
		// The gesture first, as a reader's: until then the chat follows its end,
		// and a slow frame would take a scripted scroll back down.
		el.dispatchEvent(new WheelEvent('wheel', { deltaY: px, bubbles: true }));
		to?.scrollIntoView({ block: 'end' });
		el.scrollTop += px;
	}, [px, to]);
	await scrollBy(-60, await last.elementHandle());
	await jump.waitFor({ state: 'attached', timeout: 5_000 });
	let shown = 0;
	for (let step = 0; step < 20; step++) {
		await scrollBy(12);
		await painted(page);
		const at = await page.evaluate(() => {
			const layer = document.querySelector('.jump-latest-layer');
			if (!layer) return null;
			const j = layer.getBoundingClientRect();
			const under = [...document.querySelectorAll('[data-agent-action] button')].filter((b) => {
				const r = b.getBoundingClientRect();
				return r.left < j.right && r.right > j.left && r.top < j.bottom && r.bottom > j.top;
			}).map((b) => b.textContent.trim());
			return { under, hidden: getComputedStyle(layer).visibility === 'hidden' };
		});
		if (!at) continue;
		if (at.hidden) expect(at.under.length > 0, `${where}: Jump to latest hides only over a card button`);
		else {
			shown++;
			expect(!at.under.length, `${where}: Jump to latest covers no card button, got ${JSON.stringify(at.under)}`);
		}
	}
	expect(shown > 0, `${where}: Jump to latest shows again past the card's buttons`);
}

/** The strip sits in the composer's column, edge to edge with it. */
async function checkStripEdges(page, where) {
	const edges = await page.evaluate(() => {
		const strip = document.querySelector('[data-testid="waiting-strip"]').getBoundingClientRect();
		const composer = document.querySelector('.chat-input-container').getBoundingClientRect();
		return { strip: [strip.left, strip.right], composer: [composer.left, composer.right] };
	});
	expect(Math.abs(edges.strip[0] - edges.composer[0]) <= 1 && Math.abs(edges.strip[1] - edges.composer[1]) <= 1,
		`${where}: the strip lines up with the composer, got ${JSON.stringify(edges)}`);
}

async function openConversation(ctx, actions) {
	const { page, status } = ctx;
	ctx.conversation = await simulateOwnerAgent(page, status, { conversation: 'other_project', actions });
	await gotoApp(page, status);
	await waitChat(page, { surface: 'new' });
	const sessions = await showSidebar(page);
	await agentRow(sessions).click();
	await waitChatOpen(page);
}

await runJourney({
	name: 'agent-actions',
	recorder: { selectors: ['cards=[data-agent-action]', 'strip=[data-testid="waiting-strip"]'] },
	cases: [
		{
			name: 'decide-each-card',
			setup: (ctx) => openConversation(ctx, DECIDE_ACTIONS),
			async act({ page, variant, mark, conversation }) {
				await phoneWidth(page, variant);
				await mark(DELIVERED);
				await deliver(page, conversation, DECIDE_ACTIONS);
				const strip = page.getByTestId('waiting-strip');
				await page.waitForFunction(() => document.querySelector('[data-testid="waiting-strip"]')?.getAttribute('data-waiting-count') === '4', null, { timeout: 10_000 });
				await checkLayout(page, `${variant.viewport} waiting`);
				await checkStripEdges(page, `${variant.viewport} waiting`);
				// At 360 px as well, before going back to 412.
				await checkNarrowest(page, variant, 'waiting', (where) => checkStripEdges(page, where));

				await checkJumpClear(page, 'act-dana', `${variant.viewport} waiting`);

				// The body is the agent's (maybe copied from mail): plain text only.
				const body = cardOf(page, 'act-dana').getByTestId('action-body');
				expect((await body.locator('*').count()) === 0, 'no element (image, link) rendered from the body');
				expect(((await body.textContent()) || '').includes('<img src=x'), 'the body shows as written');
				const env = ((await cardOf(page, 'act-dana').locator('.env').textContent()) || '').replace(/\s+/g, ' ');
				expect(env.includes('dana@example.com') && env.includes('Re: Friday'), `the envelope shows To and Subject, got ${JSON.stringify(env)}`);

				// The strip jumps to the oldest waiting card, with a ring.
				await cardOf(page, 'act-refund').scrollIntoViewIfNeeded();
				await strip.getByRole('button', { name: /^Show the oldest waiting card: Reply to Dana/ }).click();
				// The ring lasts two seconds from the click: checked at once.
				const landed = await cardOf(page, 'act-dana').evaluate((el) => ({ ring: el.getAnimations().length > 0, focused: document.activeElement === el }));
				expect(landed.ring, 'the jumped-to card rings');
				expect(landed.focused, 'focus moves to the jumped-to card');
				await page.waitForFunction(() => {
					const r = document.querySelector('[data-agent-action="act-dana"]').getBoundingClientRect();
					return r.top >= 0 && r.top < innerHeight - 40;
				}, null, { timeout: 5_000 });

				// Approve sends the hash of what the card showed.
				await cardOf(page, 'act-dana').getByRole('button', { name: 'Approve and send' }).click();
				const sent = await decided(page, 'act-dana', 'done');
				expect(sent.startsWith('Sent exactly as approved'), `approved: got ${JSON.stringify(sent)}`);
				const approve = await lastDecision(page);
				expect(approve.decision === 'approve' && approve.expected_hash === hash('a') && approve.edited_payload === null && !!approve.request_id,
					`the approval carries the shown hash, got ${JSON.stringify(approve)}`);
				await page.waitForFunction(() => document.querySelector('[data-testid="waiting-strip"]')?.getAttribute('data-waiting-count') === '3', null, { timeout: 10_000 });

				// Edit changes the body only, and approves against the original's hash.
				const kim = cardOf(page, 'act-kim');
				await kim.getByRole('button', { name: 'Edit' }).click();
				await kim.getByTestId('action-edit-body').fill(EDITED);
				await checkLayout(page, `${variant.viewport} editing`);
				await kim.getByRole('button', { name: 'Approve and send' }).click();
				const edited = await decided(page, 'act-kim', 'done');
				expect(edited.startsWith('Sent with your edits'), `edited: got ${JSON.stringify(edited)}`);
				const edit = await lastDecision(page);
				expect(edit.expected_hash === hash('b') && edit.edited_payload?.body === EDITED
					&& JSON.stringify(edit.edited_payload.to) === JSON.stringify(['kim@example.com']) && edit.edited_payload.subject === 'Re: Meeting time',
				`the edit changes the body only, got ${JSON.stringify(edit)}`);
				// The decided card opens to what went: the edited body.
				await kim.getByTestId('action-outcome').click();
				expect(((await kim.getByTestId('action-body').textContent()) || '') === EDITED, 'the opened card shows the body that went');

				await cardOf(page, 'act-trash').getByRole('button', { name: 'Skip' }).click();
				expect((await decided(page, 'act-trash', 'skipped')).startsWith('Skipped'), 'skipped');

				const refund = cardOf(page, 'act-refund');
				expect(((await refund.textContent()) || '').includes('Yours to do'), 'a never-kind is handed to the owner');
				await refund.getByRole('button', { name: 'Done' }).click();
				expect((await decided(page, 'act-refund', 'done')).startsWith('Done by you'), 'the hand-off is done');
				await strip.waitFor({ state: 'detached', timeout: 10_000 });
				await mark(DONE);

				expect((await page.locator('[data-agent-action]').count()) === 4, 'each card shows once');
				await checkLayout(page, `${variant.viewport} decided`);
				if (variant.viewport === 'phone') {
					await phoneWidth(page, variant, 360);
					await checkLayout(page, '360px decided');
				}
			},
			verify({ recording }) {
				// Once all four show, none leaves or doubles while they are decided.
				const from = markTime(recording, DELIVERED);
				const to = markTime(recording, DONE);
				const shown = frames(recording).filter(({ t }) => t >= from && t <= to);
				const first = shown.findIndex(({ state }) => Number(state.cards) === 4);
				expect(first >= 0, 'a frame showed all four cards');
				const off = shown.slice(first).find(({ state }) => Number(state.cards) !== 4);
				if (off) throw new Error(`the card count went to ${off.state.cards} at ${off.t}ms after all four showed`);
			}
		},
		{
			// An unsure send: the owner checks Sent and settles it, or sends it
			// again on the same card.
			name: 'settle-unsure',
			setup: (ctx) => openConversation(ctx, UNSURE_ACTIONS),
			async act({ page, variant, conversation }) {
				await phoneWidth(page, variant);
				await deliver(page, conversation, UNSURE_ACTIONS);
				const sam = cardOf(page, 'act-sam');
				const outcome = ((await sam.getByTestId('action-outcome').textContent()) || '').trim();
				expect(outcome.startsWith('Could not tell whether this was sent: check Sent'), `unsure: got ${JSON.stringify(outcome)}`);
				expect((await sam.getByTestId('action-outcome').getAttribute('aria-expanded')) === 'true', 'an unsure card opens by itself');
				expect(((await sam.getByTestId('action-body').textContent()) || '').includes('The invoice is attached.'), 'it shows what went');
				expect(((await sam.getByTestId('resend-warning').textContent()) || '').includes('second time'), 'Send again warns it can send twice');
				await checkLayout(page, `${variant.viewport} unsure`);
				await checkNarrowest(page, variant, 'unsure');
				// Lee's: on a phone Sam's line is above the foot already at the top.
				await checkJumpClear(page, 'act-lee', `${variant.viewport} unsure`, '.line');

				// Edited, then unsure: it draws the edit, and settles with the edit's hash.
				const lee = cardOf(page, 'act-lee');
				expect(((await lee.getByTestId('action-body').textContent()) || '') === LEE_EDITED, 'the edited unsure card shows the body that went');
				await lee.getByRole('button', { name: 'It went' }).click();
				await page.waitForFunction(() => document.querySelector('[data-agent-action="act-lee"]')?.getAttribute('data-action-status') === 'done', null, { timeout: 10_000 });
				const went = await lastDecision(page);
				expect(went.decision === 'done' && went.expected_hash === hash('9'), `It went settles it with the drawn hash, got ${JSON.stringify(went)}`);

				await sam.getByRole('button', { name: 'Send again' }).click();
				await page.waitForFunction(() => document.querySelector('[data-agent-action="act-sam"]')?.getAttribute('data-action-status') === 'approved', null, { timeout: 10_000 });
				const resend = await lastDecision(page);
				expect(resend.decision === 'send_again' &&resend.expected_hash === hash('e') && !!resend.request_id && resend.expected_attempts === 1,
					`Send again resends with the shown hash and attempt count, got ${JSON.stringify(resend)}`);
				expect(((await sam.getByTestId('action-outcome').textContent()) || '').includes('Sending again'), 'the same card says it is sending again');
				expect((await sam.getByRole('button', { name: 'Send again' }).count()) === 0, 'Send again is gone once pressed');
				expect((await page.locator('[data-agent-action="act-sam"]').count()) === 1, 'no second card');
				await checkLayout(page, `${variant.viewport} settled`);
			}
		},
		{
			// A coding session to start: project, model and the whole prompt,
			// folded when long and opened whole, with nothing to edit.
			name: 'start-session',
			setup: (ctx) => openConversation(ctx, SESSION_ACTIONS),
			async act({ page, variant, conversation }) {
				await phoneWidth(page, variant);
				await deliver(page, conversation, SESSION_ACTIONS);
				const run = cardOf(page, 'act-run');
				const env = ((await run.locator('.env').first().textContent()) || '').replace(/\s+/g, ' ');
				expect(env.includes('Shop site') && env.includes('Model X'), `the card names the project and model, got ${JSON.stringify(env)}`);
				expect((await run.getByRole('button', { name: 'Edit' }).count()) === 0, 'nothing on a session card is editable');
				const body = run.getByTestId('action-body');
				const folded = await body.evaluate((el) => ({ folded: el.classList.contains('folded'), clipped: el.scrollHeight > el.clientHeight + 1, text: el.textContent }));
				expect(folded.folded && folded.clipped, `a long prompt starts folded, got ${JSON.stringify({ ...folded, text: undefined })}`);
				expect(folded.text === PROMPT, 'folded, never cut: the whole prompt is in the card');
				const unfold = run.getByTestId('action-unfold');
				expect(((await unfold.textContent()) || '').includes(`Show the whole prompt (${PROMPT.length.toLocaleString('en-US')} characters)`), 'the button says how long it is');
				await checkLayout(page, `${variant.viewport} session folded`);
				await checkJumpClear(page, 'act-run', `${variant.viewport} session folded`, '.unfold');
				await unfold.click();
				const opened = await body.evaluate((el) => ({ folded: el.classList.contains('folded'), clipped: el.scrollHeight > el.clientHeight + 1 }));
				expect(!opened.folded && !opened.clipped, `opened, the whole prompt shows, got ${JSON.stringify(opened)}`);
				expect(((await unfold.textContent()) || '').trim() === 'Show less', 'and it can fold again');
				await checkLayout(page, `${variant.viewport} session unfolded`);
				await checkNarrowest(page, variant, 'session unfolded');
				await run.getByRole('button', { name: 'Approve and start' }).click();
				const started = await decided(page, 'act-run', 'done');
				expect(started.startsWith('Started exactly as approved'), `started: got ${JSON.stringify(started)}`);
				expect((await lastDecision(page)).expected_hash === hash('8'), 'it starts against the hash it showed');
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
