// Journey: a rewound sent message always comes back to the composer whole.
//
// Cases:
//   keyboard-dialog       the confirmation takes focus, keeps Tab inside, closes
//                         on Escape and gives focus back to the rewind button;
//                         a held Enter that opens it does not also confirm it.
//   keyboard-dialog-refused  confirmed from the keyboard and refused by the
//                         server: focus never leaves the dialog.
//   reload-before-answer  (#1083) the server rewinds, but the page reloads before
//                         its answer arrives; the reopened chat still hands the
//                         rewound words back.
//   typed-while-rewinding (#1083) the row leaves on the feed before the answer
//                         comes, and the owner types a new prompt in that gap;
//                         the rewound words go to the prompt stash, never into
//                         the new prompt, and the new prompt is sent alone.
//   typed-then-left       (#1083, review S3) the same, but the owner opens another
//                         chat before the answer comes; back in the first chat
//                         its draft holds only the new words.
//   typed-then-reloaded   (#1083, review S3) the owner types the new prompt, then
//                         the page reloads before the answer; the reopened chat
//                         keeps the new words alone and stashes the rewound ones.
//   attachment-chip       (#1084) a rewound message with an attached file comes
//                         back with its chip, not the raw upload path. The
//                         server names the uploads; the browser never reads them
//                         out of the text. Before the rewind, the sent bubble
//                         shows that same file as a chip (#1264).
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, SEEDED, api, composer, countUserRows, expect, openFromSidebar, openNewChat, typeAndSend, uniq, waitChat, waitChatOpen, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

async function sendAndSettle(page, variant, words, messagesAtLeast) {
	await typeAndSend(page, `${words} ${fakeAiTag(variant)}`.trim());
	await waitTurnSettled(page, { messagesAtLeast, text: `You said: “${words}` });
}

async function confirmRewindOfLastUserMessage(page) {
	await page.getByTitle('Rewind to before this message', { exact: true }).last().focus();
	await page.keyboard.press('Enter');
	await page.getByRole('dialog').getByRole('button', { name: 'Rewind', exact: true }).click();
}

/** A chat's sidebar title, found by a word from its first prompt. */
async function chatTitleByToken(page, token) {
	for (let attempt = 0; attempt < 20; attempt++) {
		const rows = await api(page, 'GET', '/sessions?limit=50');
		const row = rows.find((r) => (r.title || '').includes(token));
		if (row) return row.title;
		await page.waitForTimeout(500);
	}
	throw new Error(`no chat titled with ${token}`);
}

/** Two settled turns; the second is the one the case rewinds. */
async function twoTurns(ctx) {
	await openNewChat(ctx);
	const kept = `kept-${uniq()}`;
	await sendAndSettle(ctx.page, ctx.variant, kept, 2);
	const rewound = `rewound-${uniq()}`;
	await sendAndSettle(ctx.page, ctx.variant, rewound, 4);
	ctx.state = { kept, rewound, fresh: `fresh-${uniq()}` };
}

/** Type the new prompt once the rewound row has left, without tapping a chip. */
async function typeFresh(page, words) {
	const box = composer(page);
	await box.focus();
	await page.keyboard.press('ControlOrMeta+End');
	await box.pressSequentially(words);
	return box;
}

const STASHED = 'Your rewound message is in the prompt stash';

/** Hold the rewind's answer until `release()`; resolves `carriedOut` with the server's result. */
async function holdRewindAnswer(page) {
	let done, release;
	const carriedOut = new Promise((resolve) => { done = resolve; });
	const released = new Promise((resolve) => { release = resolve; });
	await page.route('**/rewind/execute/**', async (route) => {
		const response = await route.fetch();
		done(await response.json());
		await released;
		await route.fulfill({ response }).catch(() => {});
	});
	return { carriedOut, release };
}

/** What has focus: its accessible text, and whether it sits in the rewind dialog. */
const focused = (page) => page.evaluate(() => {
	const el = document.activeElement;
	return {
		label: el?.getAttribute('title') || el?.textContent?.trim() || el?.tagName || '',
		inDialog: !!el?.closest('[role="dialog"][aria-modal="true"]')
	};
});

await runJourney({
	name: 'rewind-restore',
	cases: [
		{
			// The confirmation is a real modal for the keyboard: focus moves in,
			// Tab stays inside, Escape closes it and focus goes back to the button.
			name: 'keyboard-dialog',
			async setup(ctx) {
				await openNewChat(ctx);
				const kept = `kept-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, kept, 2);
				ctx.state = { kept };
			},
			async act({ page, mark, state }) {
				await mark('open the rewind confirmation from the keyboard, holding Enter');
				await page.getByTitle('Rewind to before this message', { exact: true }).last().focus();
				await page.keyboard.down('Enter');
				const dialog = page.getByRole('dialog', { name: 'Rewind conversation?', exact: true });
				await dialog.waitFor();
				await page.waitForFunction(() => document.activeElement?.closest('[role="dialog"]'));
				expect((await focused(page)).label === 'Rewind', `focus moves onto Rewind: ${JSON.stringify(await focused(page))}`);
				// The key repeating while held is not a second, confirming press.
				await page.keyboard.down('Enter');
				await page.keyboard.up('Enter');
				await page.waitForTimeout(300);
				expect(await dialog.isVisible(), 'a held Enter opens the dialog but does not confirm it');
				for (const [keys, label] of [['Tab', 'Cancel'], ['Tab', 'Rewind'], ['Shift+Tab', 'Cancel'], ['Shift+Tab', 'Rewind']]) {
					await page.keyboard.press(keys);
					const now = await focused(page);
					expect(now.inDialog && now.label === label, `${keys} stays in the dialog on ${label}: ${JSON.stringify(now)}`);
				}
				await mark('Escape closes it');
				await page.keyboard.press('Escape');
				await dialog.waitFor({ state: 'hidden' });
				const after = await focused(page);
				expect(after.label === 'Rewind to before this message', `focus returns to the rewind button: ${JSON.stringify(after)}`);
				expect((await countUserRows(page, state.kept)) === 1, 'Escape rewound nothing');
			}
		},
		{
			// Confirmed from the keyboard and refused by the server: focus stays in
			// the dialog while the rewind runs and after the refusal, so Tab and
			// Escape still work and focus goes back to the rewind button.
			name: 'keyboard-dialog-refused',
			async setup(ctx) {
				await openNewChat(ctx);
				const kept = `kept-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, kept, 2);
				ctx.state = { kept };
			},
			async act({ page, mark, state }) {
				let release;
				const released = new Promise((resolve) => { release = resolve; });
				await page.route('**/rewind/execute/**', async (route) => {
					await released;
					await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: false, error: 'Checkpoint not found' }) }).catch(() => {});
				});
				await page.getByTitle('Rewind to before this message', { exact: true }).last().focus();
				await page.keyboard.press('Enter');
				const dialog = page.getByRole('dialog', { name: 'Rewind conversation?', exact: true });
				await dialog.waitFor();
				await page.waitForFunction(() => document.activeElement?.closest('[role="dialog"]'));
				await mark('confirm with Enter; the server holds its answer');
				await page.keyboard.press('Enter');
				await page.getByRole('button', { name: 'Rewinding…', exact: true }).waitFor();
				let now = await focused(page);
				expect(now.inDialog, `focus stays in the dialog while the rewind runs: ${JSON.stringify(now)}`);
				await page.keyboard.press('Escape');
				expect(await dialog.isVisible(), 'Escape cannot dismiss a rewind already asked for');
				await mark('the server refuses');
				release();
				await dialog.getByText('Checkpoint not found').waitFor();
				now = await focused(page);
				expect(now.inDialog, `focus stays in the dialog after the refusal: ${JSON.stringify(now)}`);
				await page.keyboard.press('Tab');
				now = await focused(page);
				expect(now.inDialog, `Tab stays in the dialog after the refusal: ${JSON.stringify(now)}`);
				await page.keyboard.press('Escape');
				await dialog.waitFor({ state: 'hidden' });
				const after = await focused(page);
				expect(after.label === 'Rewind to before this message', `focus returns to the rewind button: ${JSON.stringify(after)}`);
				expect((await countUserRows(page, state.kept)) === 1, 'the refused rewind removed nothing');
			}
		},
		{
			name: 'reload-before-answer',
			async setup(ctx) {
				await openNewChat(ctx);
				const kept = `kept-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, kept, 2);
				const rewound = `rewound-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, rewound, 4);
				ctx.state = { kept, rewound };
			},
			async act({ page, mark, state }) {
				// The server carries the rewind out; its answer never reaches the page.
				let done;
				const carriedOut = new Promise((resolve) => { done = resolve; });
				await page.route('**/rewind/execute/**', async (route) => {
					const response = await route.fetch();
					done(await response.json());
					// Held: the page reloads before this request is answered.
				});
				await mark('confirm the rewind');
				await confirmRewindOfLastUserMessage(page);
				const result = await carriedOut;
				expect(result.success && result.chat_rewound, `the server rewound: ${JSON.stringify(result)}`);
				// The feed tells this page the row went, but the answer still hasn't come.
				await waitChat(page, { messages: '2' }, { timeout: 30_000 });
				await mark('reload before the answer');
				// Reload while the route still holds the request: removing the last
				// route turns interception off, and the browser then lets held
				// requests through, which would send this rewind a second time and
				// answer the old page after all. The reload drops the held request.
				await page.reload({ waitUntil: 'domcontentloaded' });
				await page.unrouteAll({ behavior: 'ignoreErrors' });
				// A new step once the recorder has seen the old page go: the reload
				// itself (chat → nothing) is not the app going backwards.
				await page.evaluate(() => new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(() => ok()))));
				await mark('page reloaded');
				await waitChatOpen(page, { messagesAtLeast: 2 });
				await waitChat(page, { messages: '2', loading: 'false' }, { timeout: 30_000 });
				await composer(page).getByText(state.rewound).waitFor({ timeout: 10_000 });
				expect((await countUserRows(page, state.rewound)) === 0, 'the rewound row is gone');
				expect((await countUserRows(page, state.kept)) === 1, 'the earlier turn stayed');
			}
		},
		{
			name: 'typed-while-rewinding',
			async setup(ctx) {
				await openNewChat(ctx);
				const kept = `kept-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, kept, 2);
				const rewound = `rewound-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, rewound, 4);
				ctx.state = { kept, rewound, fresh: `fresh-${uniq()}` };
			},
			async act({ page, mark, state }) {
				const { carriedOut, release } = await holdRewindAnswer(page);
				await mark('confirm the rewind');
				await confirmRewindOfLastUserMessage(page);
				const result = await carriedOut;
				expect(result.success && result.chat_rewound, `the server rewound: ${JSON.stringify(result)}`);
				// The row and its dialog leave on the feed; the answer is still held.
				await waitChat(page, { messages: '2' }, { timeout: 30_000 });
				await mark('type a new prompt before the answer');
				const box = composer(page);
				await box.click();
				await box.pressSequentially(state.fresh);
				await mark('the answer arrives');
				release();
				await page.getByText('Your rewound message is in the prompt stash', { exact: false }).waitFor({ timeout: 15_000 });
				const text = (await box.innerText()).trim();
				expect(text === state.fresh, `the composer holds only the new prompt: ${JSON.stringify(text)}`);
				await page.unrouteAll({ behavior: 'ignoreErrors' });
				await mark('send the new prompt');
				await page.getByRole('button', { name: 'Send', exact: true }).click();
				await waitTurnSettled(page, { messagesAtLeast: 4, text: `You said: “${state.fresh}` });
				expect((await countUserRows(page, state.fresh)) === 1, 'the new prompt was sent');
				expect((await countUserRows(page, state.rewound)) === 0, 'the rewound words were not sent with it');
				// They are kept: adding them back is the owner's choice.
				await page.getByRole('button', { name: 'Add to composer', exact: true }).click();
				await box.getByText(state.rewound).waitFor({ timeout: 10_000 });
			}
		},
		{
			name: 'typed-then-left',
			setup: twoTurns,
			async act({ page, mark, state }) {
				const title = await chatTitleByToken(page, state.kept);
				const { carriedOut, release } = await holdRewindAnswer(page);
				await mark('confirm the rewind');
				await confirmRewindOfLastUserMessage(page);
				const result = await carriedOut;
				expect(result.success && result.chat_rewound, `the server rewound: ${JSON.stringify(result)}`);
				await waitChat(page, { messages: '2' }, { timeout: 30_000 });
				await mark('type a new prompt before the answer');
				await typeFresh(page, state.fresh);
				await mark('open another chat before the answer');
				const chatA = await page.locator('[data-ui-state="chat"]').getAttribute('data-ui-session');
				await openFromSidebar(page, SEEDED.no_project);
				// The first chat stays on screen until the other one has loaded.
				await page.waitForFunction((tag) => {
					const el = document.querySelector('[data-ui-state="chat"]');
					return el && el.getAttribute('data-ui-session') !== tag && el.getAttribute('data-ui-loading') === 'false';
				}, chatA, { timeout: 30_000 });
				await waitChatOpen(page, { messagesAtLeast: 1, hold: 0 });
				await mark('the answer arrives off screen');
				release();
				await page.getByText(STASHED, { exact: false }).first().waitFor({ timeout: 15_000 });
				await page.unrouteAll({ behavior: 'ignoreErrors' });
				await mark('back to the rewound chat');
				await openFromSidebar(page, title);
				await waitChat(page, { messages: '2', loading: 'false' }, { timeout: 30_000 });
				const box = composer(page);
				await box.getByText(state.fresh).waitFor({ timeout: 10_000 });
				const text = (await box.innerText()).trim();
				expect(text === state.fresh, `the draft holds only the new prompt: ${JSON.stringify(text)}`);
			}
		},
		{
			name: 'typed-then-reloaded',
			setup: twoTurns,
			async act({ page, mark, state }) {
				let done;
				const carriedOut = new Promise((resolve) => { done = resolve; });
				await page.route('**/rewind/execute/**', async (route) => {
					const response = await route.fetch();
					done(await response.json());
					// Held: the page reloads before this request is answered.
				});
				await mark('confirm the rewind');
				await confirmRewindOfLastUserMessage(page);
				const result = await carriedOut;
				expect(result.success && result.chat_rewound, `the server rewound: ${JSON.stringify(result)}`);
				await waitChat(page, { messages: '2' }, { timeout: 30_000 });
				await mark('type a new prompt before the answer');
				await typeFresh(page, state.fresh);
				// The composer saves its draft after a 100 ms pause; an owner pauses
				// longer than that before a reload. Wait for the saved copy.
				await page.waitForFunction((words) => Object.keys(sessionStorage)
					.some((k) => k.includes('draft') && (sessionStorage.getItem(k) || '').includes(words)), state.fresh, { timeout: 5_000 });
				await mark('reload before the answer');
				// See reload-before-answer: reload first, then drop the held route.
				await page.reload({ waitUntil: 'domcontentloaded' });
				await page.unrouteAll({ behavior: 'ignoreErrors' });
				await page.evaluate(() => new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(() => ok()))));
				await mark('page reloaded');
				await waitChatOpen(page, { messagesAtLeast: 2 });
				await waitChat(page, { messages: '2', loading: 'false' }, { timeout: 30_000 });
				const box = composer(page);
				await box.getByText(state.fresh).waitFor({ timeout: 10_000 });
				await page.getByText(STASHED, { exact: false }).first().waitFor({ timeout: 15_000 });
				const text = (await box.innerText()).trim();
				expect(text === state.fresh, `the composer holds only the new prompt: ${JSON.stringify(text)}`);
				expect((await countUserRows(page, state.rewound)) === 0, 'the rewound row is gone');
				await page.getByRole('button', { name: 'Add to composer', exact: true }).first().click();
				await box.getByText(state.rewound).waitFor({ timeout: 10_000 });
			}
		},
		{
			name: 'attachment-chip',
			async setup(ctx) {
				await openNewChat(ctx, { project: PROJECT });
				const kept = `kept-${uniq()}`;
				await sendAndSettle(ctx.page, ctx.variant, kept, 2);
				ctx.state = { kept, words: `attached-${uniq()}`, file: `note-${uniq()}.txt` };
			},
			async act({ page, mark, state, variant }) {
				const box = composer(page);
				await mark('attach a file');
				await page.locator('input[type="file"]').setInputFiles({ name: state.file, mimeType: 'text/plain', buffer: Buffer.from('rewind me\n') });
				await box.locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
				// Focus without clicking: at phone width the chip fills the middle row,
				// so a centre click selects the chip and the typed words replace it.
				await box.focus();
				await page.keyboard.press('ControlOrMeta+End');
				await box.pressSequentially(` ${state.words} ${fakeAiTag(variant)}`.trimEnd());
				expect(await box.locator('[data-file-chip]').count() === 1, 'the chip is still in the composer when sending');
				await page.getByRole('button', { name: 'Send', exact: true }).click();
				await waitTurnSettled(page, { messagesAtLeast: 4, text: `You said:` });
				await mark('the sent bubble shows a chip');
				const bubble = page.locator('.attachment-chip').filter({ hasText: state.file }).last();
				await bubble.waitFor({ timeout: 15_000 });
				const row = (await bubble.locator('xpath=ancestor::*[contains(@class,"user-message") or @data-role="user"][1]').innerText().catch(() => '')) || (await bubble.innerText());
				expect(!/@?\/\S*uploads\//.test(row), `no raw upload path in the sent bubble: ${JSON.stringify(row)}`);
				await mark('rewind the message with the attachment');
				await confirmRewindOfLastUserMessage(page);
				await waitChat(page, { messages: '2' }, { timeout: 30_000 });
				await box.getByText(state.words).waitFor({ timeout: 15_000 });
				const chips = await box.locator('[data-file-chip]').count();
				const text = await box.innerText();
				expect(chips === 1, `the attachment came back as one chip (found ${chips})`);
				expect(!/@\/\S*uploads\//.test(text), `no raw upload path in the composer: ${JSON.stringify(text)}`);
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
