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
import { PROJECT, composer, expect, openNewChat, typeAndSend, uniq, waitChat, waitSeated, waitTurnSettled } from './lib/app.mjs';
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

await runJourney({
	name: 'rewind-restore',
	cases: [
		{
			name: 'attachment-chip',
			viewports: ['desktop'],
			throttles: ['fast'],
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
				// The upload brought Send: it takes presses once it has been there a moment.
				await waitSeated(page, 'Send');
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
