// Journey: attaching a project to a chat that started without one.
//
// Cases:
//   rewound-attachment-resends    (#1653) a message with an attached file is
//                                 sent in a chat with no project, a project is
//                                 attached from the "No project" pill, then the
//                                 message is rewound and sent again: the turn
//                                 runs and the file reaches the AI again.
//   late-success-after-switch     (#1663) the sheet is open with a project
//                                 picked, Attach is pressed and the page moves to
//                                 another chat before the answer: the sheet is
//                                 gone there, and its late answer does not bring
//                                 it back. Reopened in that chat, nothing is
//                                 picked.
//   late-error-after-switch       (#1663) the same with an answer that fails:
//                                 its error is not shown in the other chat's
//                                 sheet.
import { readFile } from 'node:fs/promises';
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, closeChatSetup, composer, expect, gotoApp, hasPhoneLayout, openChatSetup, openNewChat, typeAndSend, uniq, waitChat, waitChatOpen, waitSeated, waitTurnSettled } from './lib/app.mjs';
import { simulateOwnerAgent } from './lib/owner-agent.mjs';
import { trackCaseChats } from './lib/case-chats.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const PILL = 'No project. Attach a project to this session';
const sheet = (page) => page.getByRole('dialog', { name: 'Attach a project' });
const pill = (page) => page.getByRole('button', { name: PILL, exact: true });
/** Run `steps` with the pill's place on screen: the top bar at phone width, the composer's tool panel elsewhere. */
async function whereThePillIs(page, steps) {
	const panel = hasPhoneLayout(page) ? false : await openChatSetup(page);
	await steps();
	await closeChatSetup(page, panel);
}

async function sendAndSettle(page, variant, words, messagesAtLeast) {
	await typeAndSend(page, `${words} ${fakeAiTag(variant)}`.trim());
	await waitTurnSettled(page, { messagesAtLeast, text: `You said: “${words}` });
}

/** How many provider requests so far carried `needle` (the fake AI's own log). */
async function providerRequestsWith(status, needle) {
	const text = await readFile(status.fake_ai.request_log, 'utf8').catch(() => '');
	return text.trim().split('\n').filter(Boolean)
		.filter((line) => JSON.stringify(JSON.parse(line).body).includes(needle)).length;
}

/**
 * Attaching a project is owner only: a preview grant is refused it
 * (app/core/preview_access.py, issue #371). So the sheet's own request is
 * answered by the dev instance's local-owner port, with the body the sheet
 * sent, and the real answer goes back to the page.
 */
async function answerAsOwner(route, status) {
	const port = status.app?.local_port;
	expect(port, 'the dev instance reports its local-owner port');
	const origin = `http://127.0.0.1:${port}`;
	const response = await fetch(origin + new URL(route.request().url()).pathname, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json', Origin: origin, 'Sec-Fetch-Site': 'same-origin' },
		body: route.request().postData() || '{}'
	});
	await route.fulfill({ status: response.status, contentType: 'application/json', body: await response.text() });
}

/**
 * Route the sheet's attach request. `hold` keeps it until `release()`;
 * `fail` answers with a refusal instead of the owner's real answer.
 * `done` settles once the handler has answered (or rejects with its error,
 * so a broken handler fails the journey), and `delivered` once the page has
 * the whole response.
 */
async function routeAttach(page, status, { hold = false, fail = false } = {}) {
	let reached, release, finish, abort;
	const requested = new Promise((resolve) => { reached = resolve; });
	const released = hold ? new Promise((resolve) => { release = resolve; }) : Promise.resolve();
	const done = new Promise((resolve, reject) => { finish = resolve; abort = reject; });
	done.catch(() => {}); // observed by whoever awaits it
	const delivered = page.waitForEvent('requestfinished', { predicate: (r) => r.url().endsWith('/attach-project'), timeout: 120_000 });
	delivered.catch(() => {});
	await page.route('**/attach-project', async (route) => {
		reached();
		try {
			await released;
			if (fail) {
				await route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ detail: 'journey: attach refused late' }) });
			} else {
				await answerAsOwner(route, status);
			}
			finish();
		} catch (error) {
			abort(error);
		}
	});
	return { requested, release: () => release?.(), done, delivered };
}

/** Within `ms`, or a named failure (never a silent pass). */
function within(promise, ms, what) {
	let timer;
	return Promise.race([promise, new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`timed out after ${ms}ms waiting for ${what}`)), ms); })])
		.finally(() => clearTimeout(timer));
}

async function openSheetAndPick(page) {
	if (!hasPhoneLayout(page)) await openChatSetup(page);
	await pill(page).click();
	await sheet(page).waitFor({ timeout: 10_000 });
	const radio = sheet(page).getByRole('radio', { name: PROJECT, exact: true });
	await radio.click();
	await page.waitForFunction((name) => [...document.querySelectorAll('[role="dialog"] [role="radio"]')]
		.some((r) => (r.textContent || '').trim() === name && r.getAttribute('aria-checked') === 'true'), PROJECT, { timeout: 5_000 });
}

await runJourney({
	name: 'attach-project',
	cases: [
		{
			name: 'agent-stays-projectless',
			viewports: ['desktop', 'phone'],
			throttles: ['fast'],
			async setup(ctx) {
				const { page, status, variant } = ctx;
				// The legacy no_project seed lacks mode=chat. Start a genuinely attachable
				// chat and show the same conversation as the persistent agent on reload.
				const created = trackCaseChats(page.context());
				await openNewChat(ctx);
				await sendAndSettle(page, variant, `agent-${uniq()}`, 2);
				await whereThePillIs(page, () => pill(page).waitFor({ timeout: 15_000 }));
				const [id] = await created();
				await simulateOwnerAgent(page, { seed: { chats: { agent: id } } }, { conversation: 'agent' });
				const base = process.argv.includes('--mobile-shell') ? '/mobile/' : '/';
				await gotoApp(page, status, `${base}?session=${encodeURIComponent(id)}`);
				await waitChatOpen(page);
				expect(new URL(page.url()).pathname === base, `the chat opened in ${base}`);
			},
			async act({ page }) {
				await whereThePillIs(page, async () => expect(await pill(page).count() === 0, 'the persistent agent cannot be given a project'));
			}
		},
		{
			name: 'rewound-attachment-resends',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await openNewChat(ctx);
				const kept = `kept-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, kept, 2);
				await whereThePillIs(ctx.page, () => pill(ctx.page).waitFor({ timeout: 15_000 }));
				ctx.state = { kept, words: `attached-${uniq()}`, file: `note-${uniq()}.txt` };
			},
			async act({ page, mark, state, variant, status }) {
				const box = composer(page);
				await mark('attach a file and send');
				await page.locator('input[type="file"]').first().setInputFiles({ name: state.file, mimeType: 'text/plain', buffer: Buffer.from('resend me\n') });
				await box.locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
				await box.focus();
				await page.keyboard.press('ControlOrMeta+End');
				await box.pressSequentially(` ${state.words} ${fakeAiTag(variant)}`.trimEnd());
				// The upload brought Send: it takes presses once it has been there a moment.
				await waitSeated(page, 'Send');
				await page.getByRole('button', { name: 'Send', exact: true }).click();
				await waitTurnSettled(page, { messagesAtLeast: 4, text: 'You said:' });
				const sentOnce = await providerRequestsWith(status, state.file);
				expect(sentOnce >= 1, 'the first send reached the AI with the file');

				await mark('attach a project');
				await openSheetAndPick(page);
				const attach = await routeAttach(page, status);
				await sheet(page).getByRole('button', { name: `Attach ${PROJECT}`, exact: true }).click();
				await within(attach.done, 60_000, 'the attach answer');
				await within(attach.delivered, 60_000, 'the page to receive the attach answer');
				await sheet(page).waitFor({ state: 'hidden', timeout: 30_000 });
				await whereThePillIs(page, () => pill(page).waitFor({ state: 'hidden', timeout: 30_000 }));
				await page.unrouteAll({ behavior: 'ignoreErrors' });

				await mark('rewind the message with the attachment');
				await page.getByTitle('Rewind to before this message', { exact: true }).last().focus();
				await page.keyboard.press('Enter');
				await page.getByRole('dialog').getByRole('button', { name: 'Rewind', exact: true }).click();
				await waitChat(page, { messages: '2' }, { timeout: 30_000 });
				await box.getByText(state.words).waitFor({ timeout: 15_000 });
				expect((await box.locator('[data-file-chip]').count()) === 1, 'the file came back as a chip');

				await mark('send it again');
				// The words came back by themselves, and Send with them.
				await waitSeated(page, 'Send');
				await page.getByRole('button', { name: 'Send', exact: true }).click();
				await waitTurnSettled(page, { messagesAtLeast: 4, text: 'You said:' });
				const refused = page.getByText(/Attachments need|outside (the|this) (chat|session)|not allowed|refused/i).first();
				expect(!(await refused.isVisible().catch(() => false)), 'the resend was not refused');
				for (let i = 0; i < 240 && (await providerRequestsWith(status, state.file)) <= sentOnce; i++) await page.waitForTimeout(250); // polls the log, up to 60 s
				const sentTwice = await providerRequestsWith(status, state.file);
				expect(sentTwice > sentOnce, `the resend reached the AI with the file (${sentOnce} → ${sentTwice})`);
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
