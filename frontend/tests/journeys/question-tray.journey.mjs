// Journey: the agent asks a question (AskUser, the tool the native engine
// uses for the question tray) and the user answers or skips it. The fake AI's
// `[script:ask-question]` asks one question and `[script:ask-questions]` two in
// one request; the answer the app queues for the agent wakes the scenario,
// whose reply quotes exactly what it received ("User skipped this question."
// for a skip). Every case ends with the tray gone and the turn settled, and
// every send closes the tray on the tap, while the server's ack is held back
// (#891).
//
// Cases:
//   answer         one question: pick an option and send it
//   skip           one question: Skip sends at once and closes the tray
//   answer-two     two questions: the transcript step waits on the reader,
//                  a pick moves to the next question, the tray reads at body
//                  size, and the answer shows as question and answer pairs
//   skip-two       two questions: Skip moves to the next open one, undo
//                  works, and skipping the last open one sends the batch
//   skip-offline   while the socket is down Skip is disabled and sends
//                  nothing; once it is back Skip sends
//   relay-offline  two questions: a pick and a written answer are sent, the
//                  delivery fails (relay_offline ack) and the question comes
//                  back with both; sending again reaches the agent (#899)
//   relay-offline-typed  mobile shell only: the dock's typed answer comes
//                  back the same way (#899)
//
// Hosted journeys build only the shared desktop UI and run it at desktop and
// phone widths. `--mobile-shell` opens the phone variants in the separately
// built production /mobile/ shell (npm run build, app.preview stamp,
// devloop up --no-vite). There one question is answered by a tap on the
// prompt dock, which has its own Skip: `answer`, `skip` and `skip-offline`
// use the dock's controls.
import { runJourney } from './runner.mjs';
import { PROJECT, CHAT, chatIdByToken, expect, openNewChat, pickAccess, scriptTag, typeAndSend, uniq, waitChat, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const inMobileShell = (variant) => mobileShell && variant.viewport === 'phone';

const COLOUR = 'Which colour should the banner use?';
const POSITION = 'Where should the banner go?';
const SKIPPED = 'User skipped this question.';
const REPLY = 'Thanks. I received:';

// Counts the user_question_response frames the page sends, and can drop the
// socket and hold reconnects off (the app's own retry then fails until let go).
// `holdAcks` keeps the server's user_question_response_ack frames from the app
// until released, so a case can see the tray close on the tap alone (#891).
// `failAnswers` swallows that many answer frames and replies to each with the
// ack a relay delivery failure sends (`relay_offline`): the owning install is
// unreachable, so the question must come back with the user's draft (#899).
const SOCKET_PROBE = () => {
	const probe = (window.__journeySocket = { sockets: [], blocked: false, responses: 0, holdAcks: false, held: [], failAnswers: 0, failed: 0 });
	const Real = window.WebSocket;
	class Probed extends Real {
		constructor(url, protocols) {
			// Leave Vite's HMR socket alone: closing it makes the dev client reload the page.
			const hmr = [protocols].flat().includes('vite-hmr');
			super(probe.blocked && !hmr ? 'ws://127.0.0.1:9/' : url, protocols);
			if (!hmr) probe.sockets.push(this);
		}
		send(data) {
			if (typeof data === 'string' && data.includes('"user_question_response"')) {
				if (probe.failAnswers > 0) {
					probe.failAnswers--;
					probe.failed++;
					const frame = JSON.parse(data);
					const ack = { type: 'user_question_response_ack', success: false, reason: 'relay_offline', request_id: frame.request_id, session_id: frame.session_id };
					setTimeout(() => this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(ack) })), 400);
					return;
				}
				probe.responses++;
			}
			return super.send(data);
		}
		get onmessage() {
			return super.onmessage;
		}
		set onmessage(handler) {
			super.onmessage = handler && ((event) => {
				if (probe.holdAcks && typeof event.data === 'string' && event.data.includes('"user_question_response_ack"')) {
					probe.held.push(() => handler.call(this, event));
					return;
				}
				return handler.call(this, event);
			});
		}
	}
	window.WebSocket = Probed;
};
const responsesSent = (page) => page.evaluate(() => window.__journeySocket?.responses ?? 0);
const holdAcks = (page) => page.evaluate(() => { window.__journeySocket.holdAcks = true; });

const form = (page) => page.getByRole('form', { name: 'Answer questions' });
const tray = (page) => page.getByRole('region', { name: 'Questions for you' });
const dock = (page) => page.getByRole('region', { name: 'Waiting on you' });
const skipButton = (page) => form(page).getByRole('button', { name: /^(Skip this question|Skipped — undo)$/ });
/** The Skip of a request with one question, and the surface that shows it. */
const singleSkip = (page, variant) => (inMobileShell(variant) ? dock(page).getByRole('button', { name: 'Skip this question', exact: true }) : skipButton(page));
const waitingOn = (page, variant) => (inMobileShell(variant) ? dock(page) : tray(page));
const heading = (page) => form(page).getByRole('heading', { level: 3 });

/** Ask through the scenario on the desktop UI; then (mobile shell) reopen the chat there. */
async function ask(ctx, scenario) {
	const { page, status, variant } = ctx;
	await openNewChat(ctx, { project: PROJECT });
	// Bypass: the AskUser call runs from a code-mode cell, which prompts under
	// Ask on some hosts (see pickAccess); this journey judges the tray.
	await pickAccess(page, 'Bypass');
	const token = `ask-${uniq()}`;
	await typeAndSend(page, `decide ${token} ${scriptTag(variant, scenario)}`);
	await page.getByText("I've asked in the question tray.", { exact: false }).last().waitFor({ timeout: 90_000 });
	await waitChat(page, { streaming: 'false' }, { timeout: 60_000 });
	if (inMobileShell(variant)) {
		const id = await chatIdByToken(page, token);
		await page.goto(new URL(`/mobile/?session=${encodeURIComponent(id)}`, status.urls.ui).toString());
		await page.locator(CHAT).waitFor({ timeout: 90_000 });
		await page.getByText(COLOUR, { exact: true }).first().waitFor({ timeout: 60_000 });
	} else {
		await tray(page).waitFor({ timeout: 30_000 });
		await heading(page).getByText(COLOUR, { exact: true }).waitFor();
	}
	await page.waitForTimeout(800);
	return token;
}

/** The agent's final reply: the transcript row that carries REPLY. */
async function finalReply(page) {
	await waitTurnSettled(page, { text: REPLY, messagesAtLeast: 4 });
	return page.evaluate((needle) => {
		const rows = [...document.querySelectorAll('[data-ui-row]')].filter((el) => (el.textContent || '').includes(needle));
		return rows.length ? rows[rows.length - 1].innerText : '';
	}, REPLY);
}

/**
 * Sending closed the tray (desktop UI) or the prompt dock (mobile shell) at
 * once, while the server's ack was still held back: it must not wait for the
 * ack, which comes after the answer's follow-up work, so the composer moves
 * with the tap and not up to a second later (#891). Then let the ack through.
 */
async function expectClosedOnTap(page) {
	const open = [form(page), tray(page), dock(page)];
	const closed = await Promise.all(open.map((l) => l.waitFor({ state: 'hidden', timeout: 2_000 }).then(() => true, () => false)));
	const held = await page.evaluate(() => window.__journeySocket.held.length);
	await page.evaluate(() => {
		const probe = window.__journeySocket;
		probe.holdAcks = false;
		for (const deliver of probe.held.splice(0)) deliver();
	});
	expect(closed.every(Boolean), `the question closed on the tap, before the server's ack (${held} ack(s) held)`);
}

/** The tray (and any answer form) is gone and stays gone. */
async function expectTrayClosed(page) {
	await form(page).waitFor({ state: 'detached', timeout: 15_000 });
	await page.waitForTimeout(600);
	expect((await form(page).count()) === 0 && (await tray(page).count()) === 0, 'the question tray closed');
}

const answerCase = {
	name: 'answer',
	setup: (ctx) => ask(ctx, 'ask-question'),
	async act({ page, mark, variant, log }) {
		await mark('pick an option and send');
		await holdAcks(page);
		if (inMobileShell(variant)) {
			// One single-choice question: the mobile dock answers with a tap.
			await page.getByRole('button', { name: /^Amber/ }).click();
		} else {
			await form(page).getByRole('radio', { name: /^Amber/ }).check();
			await form(page).getByRole('button', { name: 'Send answer', exact: true }).click();
		}
		await expectClosedOnTap(page);
		await expectTrayClosed(page);
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 200))}`);
		expect(reply.includes(COLOUR) && reply.includes('Amber'), `the agent received the answer (${reply})`);
		expect(!reply.includes(SKIPPED), 'an answered question is not reported as skipped');
	}
};

const skipCase = {
	name: 'skip',
	setup: (ctx) => ask(ctx, 'ask-question'),
	async act({ page, mark, variant, log }) {
		expect((await responsesSent(page)) === 0, 'nothing answered before the skip');
		await mark('skip the only question');
		await holdAcks(page);
		await singleSkip(page, variant).click();
		await expectClosedOnTap(page);
		await expectTrayClosed(page);
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 200))}`);
		expect(reply.includes(`${COLOUR}\n${SKIPPED}`), `the agent received the skip (${reply})`);
		expect((await responsesSent(page)) === 1, 'one skip sends one response');
	}
};

const answerTwoCase = {
	name: 'answer-two',
	setup: (ctx) => ask(ctx, 'ask-questions'),
	async act({ page, mark, log }) {
		await mark('the question step waits for the answer');
		const step = page.locator('.wlrow').filter({ has: page.locator('[data-testid="tool-status-waiting"]') });
		await step.first().waitFor({ timeout: 10_000 });
		const stepText = await step.first().innerText();
		expect(stepText.includes('Waiting for your answer') && stepText.includes('Question'), `the step says it waits on you (${stepText})`);
		expect((await page.locator('.wname', { hasText: /^AskUser/ }).count()) === 0, 'the raw tool name is not shown');

		await mark('the tray text is body size');
		const sizes = await form(page).evaluate((el) => ({
			heading: parseFloat(getComputedStyle(el.querySelector('h3')).fontSize),
			choice: parseFloat(getComputedStyle(el.querySelector('.choices label')).fontSize)
		}));
		log(`sizes: ${JSON.stringify(sizes)}`);
		expect(sizes.heading >= 14 && sizes.choice >= 14, `question and choices read at body size (${JSON.stringify(sizes)})`);

		await mark('a pick moves on to the next question');
		await form(page).getByRole('radio', { name: /^Teal/ }).check();
		await heading(page).getByText(POSITION, { exact: true }).waitFor({ timeout: 5_000 });
		await form(page).getByRole('radio', { name: /^Bottom/ }).check();
		await page.waitForTimeout(300);
		expect((await heading(page).innerText()) === POSITION, 'the last question stays put for a check');
		await form(page).getByRole('button', { name: 'Send answers', exact: true }).click();
		await expectTrayClosed(page);
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 300))}`);
		expect(reply.includes(`${COLOUR}\nTeal`) && reply.includes(`${POSITION}\nBottom`), `the agent received both answers (${reply})`);

		await mark('the answer reads as question and answer pairs');
		const pairs = await page.locator('[data-testid="question-answers"]').last().evaluate((dl) =>
			[...dl.querySelectorAll('.qa-pair')].map((pair) => [pair.querySelector('dt')?.textContent, pair.querySelector('dd')?.textContent]));
		expect(JSON.stringify(pairs) === JSON.stringify([[COLOUR, 'Teal'], [POSITION, 'Bottom']]), `the answer bubble pairs each question with its answer (${JSON.stringify(pairs)})`);
		expect((await page.getByText('Answer to your question:', { exact: false }).count()) === 0, 'the raw answer header is not shown');
		expect((await page.locator('[data-testid="tool-status-waiting"]').count()) === 0, 'the step stops waiting once answered');
	}
};

const skipTwoCase = {
	name: 'skip-two',
	setup: (ctx) => ask(ctx, 'ask-questions'),
	async act({ page, mark, log }) {
		await mark('skip the first question');
		await skipButton(page).click();
		await heading(page).getByText(POSITION, { exact: true }).waitFor({ timeout: 5_000 });
		expect((await responsesSent(page)) === 0, 'skipping one of two open questions sends nothing yet');
		await page.waitForTimeout(400);

		await mark('go back and undo the skip');
		await form(page).getByRole('button', { name: /^Colour/ }).click();
		await heading(page).getByText(COLOUR, { exact: true }).waitFor();
		const undo = form(page).getByRole('button', { name: 'Skipped — undo', exact: true });
		expect((await undo.getAttribute('aria-pressed')) === 'true', 'the skipped question shows its undo');
		await undo.click();
		await form(page).getByRole('button', { name: 'Skip this question', exact: true }).waitFor();
		await form(page).getByRole('radio', { name: /^Teal/ }).check();
		await page.waitForTimeout(400);

		await mark('skip the last open question');
		await form(page).getByRole('button', { name: /^Position/ }).click();
		await heading(page).getByText(POSITION, { exact: true }).waitFor();
		await holdAcks(page);
		await skipButton(page).click();
		await expectClosedOnTap(page);
		await expectTrayClosed(page);
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 300))}`);
		expect(reply.includes(`${COLOUR}\nTeal`), `the undone question carries its answer (${reply})`);
		expect(reply.includes(`${POSITION}\n${SKIPPED}`), `the last question was sent as skipped (${reply})`);
		expect((await responsesSent(page)) === 1, 'the batch is sent once');
	}
};

const skipOfflineCase = {
	name: 'skip-offline',
	setup: (ctx) => ask(ctx, 'ask-question'),
	async act({ page, mark, variant, log }) {
		const skip = singleSkip(page, variant);
		const waiting = waitingOn(page, variant);
		await mark('lose the connection');
		await page.evaluate(() => {
			const probe = window.__journeySocket;
			probe.blocked = true;
			for (const socket of probe.sockets) socket.close();
		});
		await waiting.getByText('Reconnect to answer', { exact: true }).waitFor({ timeout: 15_000 });
		expect(await skip.isDisabled(), 'Skip is disabled while disconnected');
		// A press on the disabled control (as a hurried tap would) sends nothing.
		await skip.click({ force: true });
		await page.waitForTimeout(800);
		expect((await responsesSent(page)) === 0, 'no answer left the page while disconnected');
		expect((await waiting.count()) === 1, 'the question stays open while disconnected');

		await mark('reconnect and skip');
		await page.evaluate(() => { window.__journeySocket.blocked = false; });
		await page.getByRole('button', { name: 'Reconnect', exact: true }).click().catch(() => {});
		await waiting.getByText(inMobileShell(variant) ? 'Waiting for you' : 'Answer to continue', { exact: true }).waitFor({ timeout: 30_000 });
		await skip.click();
		await expectTrayClosed(page);
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 200))}`);
		expect(reply.includes(`${COLOUR}\n${SKIPPED}`), `the skip after reconnecting reached the agent (${reply})`);
		expect((await responsesSent(page)) === 1, 'exactly one response, sent after reconnecting');
	}
};

/** The next answer frame is swallowed and fails with relay_offline. */
async function failNextAnswer(page) {
	await page.evaluate(() => { window.__journeySocket.failAnswers = 1; });
}

/** The answer went out, failed with relay_offline and the question is back. */
async function expectBackAfterFailure(page, open) {
	await open.waitFor({ state: 'hidden', timeout: 2_000 });
	await open.waitFor({ timeout: 10_000 });
	expect((await page.evaluate(() => window.__journeySocket.failed)) === 1, 'one answer failed with relay_offline');
	expect((await responsesSent(page)) === 0, 'nothing reached the server yet');
}

const relayOfflineCase = {
	name: 'relay-offline',
	setup: (ctx) => ask(ctx, 'ask-questions'),
	async act({ page, mark, log }) {
		await mark('pick one answer, write the other, send; delivery fails');
		await form(page).getByRole('radio', { name: /^Teal/ }).check();
		await form(page).getByRole('button', { name: /^Position/ }).click();
		await heading(page).getByText(POSITION, { exact: true }).waitFor();
		await form(page).getByRole('textbox').fill('Top, full width');
		await failNextAnswer(page);
		await form(page).getByRole('button', { name: 'Send answers', exact: true }).click();
		await expectBackAfterFailure(page, form(page));

		await mark('the draft came back');
		expect((await form(page).getByRole('textbox').inputValue()) === 'Top, full width', 'the written answer came back');
		await form(page).getByRole('button', { name: /^Colour/ }).click();
		await heading(page).getByText(COLOUR, { exact: true }).waitFor();
		expect(await form(page).getByRole('radio', { name: /^Teal/ }).isChecked(), 'the picked option came back');

		await mark('send again');
		await form(page).getByRole('button', { name: 'Send answers', exact: true }).click();
		await expectTrayClosed(page);
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 300))}`);
		expect(reply.includes(`${COLOUR}\nTeal`) && reply.includes(`${POSITION}\nTop, full width`), `the agent received the restored answers (${reply})`);
		expect((await responsesSent(page)) === 1, 'the retry was sent once');
	}
};

const relayOfflineTypedCase = {
	name: 'relay-offline-typed',
	viewports: ['phone'],
	setup: (ctx) => ask(ctx, 'ask-question'),
	async act({ page, mark, log }) {
		const card = dock(page);
		await mark('type an answer in the dock, send; delivery fails');
		await card.getByRole('button', { name: 'Type an answer' }).click();
		await card.getByRole('textbox', { name: 'Your answer' }).fill('Amber, but softer');
		await failNextAnswer(page);
		await card.getByRole('button', { name: 'Send answer' }).click();
		await expectBackAfterFailure(page, card);

		await mark('the typed answer came back');
		const input = card.getByRole('textbox', { name: 'Your answer' });
		expect((await input.inputValue()) === 'Amber, but softer', 'the typed answer came back');

		await mark('send again');
		await card.getByRole('button', { name: 'Send answer' }).click();
		await card.waitFor({ state: 'hidden', timeout: 15_000 });
		const reply = await finalReply(page);
		log(`reply: ${JSON.stringify(reply.slice(0, 200))}`);
		expect(reply.includes('Amber, but softer'), `the agent received the restored answer (${reply})`);
		expect((await responsesSent(page)) === 1, 'the retry was sent once');
	}
};

const withProbe = (testCase) => ({
	...testCase,
	async setup(ctx) {
		await ctx.page.addInitScript(SOCKET_PROBE);
		return testCase.setup(ctx);
	}
});

await runJourney({
	name: 'question-tray',
	cases: [
		withProbe(answerCase),
		withProbe(skipCase),
		withProbe(answerTwoCase),
		withProbe(skipTwoCase),
		withProbe(skipOfflineCase),
		withProbe(relayOfflineCase),
		// The dock's "Type an answer" exists only in the /mobile/ shell.
		...(mobileShell ? [withProbe(relayOfflineTypedCase)] : [])
	],
	allow: [...DEV_INSTANCE_NOISE]
});
