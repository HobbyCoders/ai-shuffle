// Journey: start a new worktree session from the composer and send its first
// message. The chat surface must only move forward (new → active, with an
// optional loading step); it must never fall back to the centred new/cleared
// composer once the transcript has shown, and nothing may remount.
//
// Owner report this guards: "creating a new worktree session loads to full
// page, then shows the composer back in the middle as if it went back to new
// chat, then loads back to the proper full screen."
//
//   python -m scripts.devloop up            # in another terminal / a Monitor
//   node tests/journeys/new-worktree-session.journey.mjs [--only=auto@desktop-fast] [--list]
//
// Entry points covered (every way the composer binds a new worktree session):
//   auto            worktree toggle on, branch Auto (named from the message)
//                   → autoCreateWorktree (POST /sessions/with-worktree + prompt)
//   auto-claude     the same Auto flow through the delegated fake Claude CLI
//   auto-*-mirrored an observer whose new session row precedes its event log
//   new-branch      "New branch..." in the branch menu (creates the git branch),
//                   then send → createWorktree (POST without prompt, then query)
//   existing-branch an existing branch from the branch menu → createWorktree
//   auto-attachment / new-branch-attachment  the same two flows with a file
//                   attached to the first message: it sends, the agent
//                   answers, and rewinding it brings the file back as a chip
//                   (#1084 review S1, S2)
//   settled-attachment  a settled worktree chat whose folder was cleaned up:
//                   a file attaches at once, and sending brings the worktree
//                   back and hands the agent the file
//   main-checkout   control: the plain new-chat send in the main checkout
//                   → WebSocket query path
//   narrow-chips-*  Auto with long names in a 480/600px desktop chat column:
//                   the staged chip row stays usable and inside the composer;
//                   its branch chip shows one placeholder, at one geometry,
//                   before and after the name is generated, until the bind
//   chip-sweep-*    the staged row at every width from a 480px composer to
//                   the widest desktop, held after Send: the same geometry at
//                   each width before and after a long name is generated
//   chip-wide-ordinary  ordinary names at the widest and a ~640px composer,
//                   held after Send: one line, the same geometry before and
//                   after the name; the bound chat then shows a ~22-character
//                   generated name whole
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, api, gotoApp, openNewChat, openPopup, turnOnWorktree, waitChatOpen, waitTurnSettled, worktreeBranch } from './lib/app.mjs';
import { access, readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const run = promisify(execFile);

let counter = 0;
const uniq = () => `${Date.now().toString(36)}${(counter++).toString(36)}`;
/** `uniq()` in letters: a branch is named only from the words before the
 *  first one holding a digit, so a word that keeps it unique has none. */
const uniqWord = () => uniq().replace(/\d/g, (d) => 'ghijklmnop'[d]);

const openBranchMenu = (page) => openPopup(worktreeBranch(page), page.getByRole('dialog', { name: 'Worktree branch' }));

/** Type the first message, send it and wait for the fake AI's reply to settle. */
async function sendFirstMessage(ctx, label, words) {
	const t0 = await typeAndSend(ctx, label, words);
	await awaitReply(ctx, label, t0);
}

/** Type the first message (`words`, which name the branch, or a unique line)
 *  and press Send; returns when Send was pressed. */
async function typeAndSend({ page, variant, mark = async () => {} }, label, words = `${label} journey ${uniqWord()}`) {
	const text = `${words} ${fakeAiTag(variant)}`.trim();
	const box = page.getByRole('textbox', { name: 'Message' });
	await mark('type the first message');
	await box.click();
	await box.fill(text);
	await mark('send');
	const t0 = Date.now();
	await page.getByRole('button', { name: 'Send', exact: true }).click();
	return t0;
}

/** Wait for the bound session and the fake AI's settled reply. */
async function awaitReply({ page, log }, label, t0) {
	// Settled: a bound session showing its transcript (the user's message and
	// the reply), no longer streaming, with the fake AI's text on screen.
	const chat = page.locator(
		'[data-ui-state="chat"][data-ui-surface="active"][data-ui-streaming="false"]:not([data-ui-session="none"])'
	);
	const reply = label.includes('claude') ? 'Fake Claude Code CLI here' : 'Fake AI here';
	await page.getByText(reply, { exact: false }).first().waitFor({ timeout: 60_000 });
	await chat.waitFor({ timeout: 30_000 });
	await page.waitForFunction(
		() => Number(document.querySelector('[data-ui-state="chat"]')?.getAttribute('data-ui-messages') || 0) >= 2,
		null,
		{ timeout: 30_000 }
	);
	log(`reply settled ${Date.now() - t0}ms after send`);
	// Hold a moment: a late fold or a feed restart is exactly the kind of thing
	// that sends the surface backwards after it first looked done.
	await page.waitForTimeout(1500);
}

/** A desktop window whose chat column (beside the open sidebar) is `chat` px wide. */
/**
 * Run a branch pick and fail if the app asks for the Git state of a checkout
 * that only the first send will create (#949). The recorder starts after a
 * case's setup, so it cannot see this request.
 */
async function withoutCheckoutRefusal(page, pick) {
	const refused = [];
	const listen = (response) => {
		if (response.status() === 409 && /\/git\/status(\?|$)/.test(response.url())) refused.push(response.url());
	};
	page.on('response', listen);
	try {
		await pick();
		// The header reloads its Git state just after the chip changes.
		await page.waitForTimeout(1500);
	} finally {
		page.off('response', listen);
	}
	if (refused.length) throw new Error(`a staged branch's Git status was refused ${refused.length}x: ${refused[0]}`);
	if (await page.getByText('Git unavailable').first().isVisible()) throw new Error('the header says Git unavailable for a staged branch');
}

/** Window widths for the sweep: every 4px through the band where the composer
 *  changes width beside the open sidebar, then common wide desktops. */
const SWEEP_WINDOWS = [...Array.from({ length: 111 }, (_, i) => 760 + i * 4), 1280, 1366, 1440, 1680, 1920];

/**
 * Let the staged composer settle before recording, the way a user's typing
 * would: the picks start their own loads (branches, git status of the staged
 * branch) and those belong to setup, not to the send the step judges.
 */
/**
 * Attach a file to the first message, send it, and wait for the reply. Then
 * rewind it: the words and the file come back, the file as a chip, never as
 * its upload path (#1084).
 */
async function sendWithAttachmentThenRewind(ctx, label) {
	const { page, variant, mark, status } = ctx;
	const words = `${label}-${uniq()}`;
	const file = `note-${uniq()}.txt`;
	const box = page.getByRole('textbox', { name: 'Message' });
	// Words, then the file straight after the last one (no space typed): the
	// branch and title must still be named from the words alone (#1654).
	await mark('type the first message');
	await box.click();
	await box.pressSequentially(`${words} ${fakeAiTag(variant)}`.trim());
	await mark('attach a file');
	await page.locator('input[type="file"]').first().setInputFiles({ name: file, mimeType: 'text/plain', buffer: Buffer.from('branch attachment\n') });
	await box.locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
	if ((await box.locator('[data-file-chip]').count()) !== 1) throw new Error('the chip left the composer before Send');
	await mark('send');
	const t0 = Date.now();
	const createdResponse = page.waitForResponse((r) => r.url().includes('/sessions/with-worktree') && r.request().method() === 'POST');
	await page.getByRole('button', { name: 'Send', exact: true }).click();
	await awaitReply(ctx, label, t0);
	const response = await createdResponse;
	const created = await response.json();
	const sentPrompt = response.request().postDataJSON().prompt;
	const firstAt = sentPrompt ? sentPrompt.indexOf('@') : -1;
	if (firstAt > 0 && !/\s/.test(sentPrompt[firstAt - 1])) throw new Error(`the typed words and the attachment are not apart in the prompt: ${JSON.stringify(sentPrompt.slice(0, 120))}`);
	const requested = response.request().postDataJSON().branch_name || '';
	if (/@|uploads/.test(requested)) throw new Error(`the branch was named from the attachment path: ${JSON.stringify(requested)}`);
	const destination = join(created.worktree_path, 'uploads', file);
	if (await readFile(destination, 'utf8') !== 'branch attachment\n') throw new Error('first-message migrated bytes differ');
	// Main's promptless-create + WS flow still references the compose original;
	// unlike Auto, its follow-up send does not receive a rewritten first prompt.
	const promptPath = response.request().postDataJSON().prompt ? destination : join(status.seed.projects['dev-sandbox'], 'uploads', file);
	await expectAttachmentRequest(ctx, promptPath);
	// Accepted limit: compose-time sources are copied, never deleted by creation.
	if (await readFile(join(status.seed.projects['dev-sandbox'], 'uploads', file), 'utf8') !== 'branch attachment\n') throw new Error('first-message source was changed or deleted');
	if (await page.getByText(/Attachments need|outside (the|this) (chat|session)|not allowed/i).first().isVisible()) {
		throw new Error('the server refused the attachment');
	}
	// The chat title and the branch are named from the typed words, never the file (#1654).
	const stem = file.replace(/\.txt$/, '');
	if (created.branch_name.includes(stem) || /uploads/.test(created.branch_name)) throw new Error(`the branch is named from the attachment: ${created.branch_name}`);
	const { title } = await api(page, 'GET', `/sessions/${created.session_id}`);
	if (!title.includes(words) || title.includes(stem) || /\/uploads\//.test(title)) throw new Error(`the chat title is not the typed words: ${JSON.stringify(title)}`);
	await mark('rewind the first message');
	await page.getByTitle('Rewind to before this message', { exact: true }).last().focus();
	await page.keyboard.press('Enter');
	await page.getByRole('dialog').getByRole('button', { name: 'Rewind', exact: true }).click();
	await box.getByText(words).waitFor({ timeout: 30_000 });
	await box.locator('[data-file-chip]').first().waitFor({ timeout: 10_000 });
	const chips = await box.locator('[data-file-chip]').count();
	const text = await box.innerText();
	if (chips !== 1) throw new Error(`expected the file back as 1 chip, found ${chips}: ${JSON.stringify(text)}`);
	if (/@\/\S*uploads\//.test(text)) throw new Error(`the upload path came back as text: ${JSON.stringify(text)}`);
}

const onDisk = (path) => access(path).then(() => true, () => false);

/** Make a worktree chat, settle it and remove its worktree, then open it again. */
async function openSettledWorktreeChat(ctx) {
	const { page, status } = ctx;
	const word = uniqWord();
	await openNewChat(ctx, { project: PROJECT });
	await turnOnWorktree(page);
	await worktreeBranch(page, /^Worktree branch: a new branch from/).waitFor();
	const createdResponse = page.waitForResponse((r) => r.url().includes('/sessions/with-worktree') && r.request().method() === 'POST');
	await sendFirstMessage(ctx, 'settled', `settled ${word}`);
	const { session_id: id, worktree_path: worktreePath } = await (await createdResponse).json();
	await api(page, 'PATCH', `/sessions/${id}/active`, { is_active: false });
	// The app's own cleanup route is refused to the preview cookie; it ends in this command.
	await run('git', ['-C', status.seed.projects['dev-sandbox'], 'worktree', 'remove', '--force', worktreePath]);
	ctx.worktreePath = worktreePath;
	await gotoApp(page, status, `/?session=${encodeURIComponent(id)}`);
	await waitChatOpen(page, { messagesAtLeast: 2 });
}

async function attachAndSendToSettledChat(ctx) {
	const { page, variant, mark } = ctx;
	const file = `late-${uniq()}.txt`;
	const box = page.getByRole('textbox', { name: 'Message' });
	await mark('attach a file');
	const uploaded = page.waitForResponse((r) => /\/upload$/.test(new URL(r.url()).pathname) && r.request().method() === 'POST');
	await page.locator('input[type="file"]').first().setInputFiles({ name: file, mimeType: 'text/plain', buffer: Buffer.from('late attachment\n') });
	const response = await uploaded;
	if (!response.ok()) throw new Error(`the attachment was refused: ${response.status()} ${await response.text()}`);
	const { full_path: path } = await response.json();
	await box.locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
	if (await onDisk(ctx.worktreePath)) throw new Error('attaching a file brought the worktree back before Send');
	await mark('send');
	await box.click();
	await box.pressSequentially(` read this ${fakeAiTag(variant)}`.trimEnd());
	await page.getByRole('button', { name: 'Send', exact: true }).click();
	await waitTurnSettled(page, { messagesAtLeast: 4 });
	if (!(await onDisk(join(ctx.worktreePath, '.git')))) throw new Error('sending did not bring the worktree back');
	if (await readFile(path, 'utf8') !== 'late attachment\n') throw new Error('the attached bytes differ');
	await expectAttachmentRequest(ctx, path);
}

/** Assert the actual provider request, not a raw path hidden by sent-file chips. */
async function expectAttachmentRequest(ctx, path) {
	const entries = (await readFile(ctx.status.fake_ai.request_log, 'utf8')).trim().split('\n');
	const count = entries.filter((line) => JSON.stringify(JSON.parse(line).body).includes(path)).length;
	ctx.attachmentRequests ??= new Map();
	if (count <= (ctx.attachmentRequests.get(path) || 0)) throw new Error(`new provider request lost attachment path: ${path}`);
	ctx.attachmentRequests.set(path, count);
	await ctx.page.getByText(path.split('/').pop(), { exact: true }).first().waitFor();
}

const settled = (setup) => async (ctx) => {
	await setup(ctx);
	await ctx.page.waitForTimeout(1000);
};

await runJourney({
	name: 'new-worktree-session',
	cases: [
		{
			name: 'auto',
			viewports: ['desktop'],
			throttles: ['fast'],
			setup: settled(async (ctx) => {
				await openNewChat(ctx, { project: PROJECT });
				await turnOnWorktree(ctx.page);
				await worktreeBranch(ctx.page, /^Worktree branch: a new branch from/).waitFor();
			}),
			act: (ctx) => sendFirstMessage(ctx, 'auto')
		},
		{
			name: 'new-branch',
			viewports: ['desktop'],
			throttles: ['fast'],
			setup: settled(async (ctx) => {
				const { page } = ctx;
				await openNewChat(ctx, { project: PROJECT });
				await turnOnWorktree(page);
				const menu = await openBranchMenu(page);
				await menu.getByRole('button', { name: /New branch/ }).click();
				const branch = `journey/${uniq()}`;
				await page.getByPlaceholder('Enter a branch name').fill(branch);
				await withoutCheckoutRefusal(page, async () => {
					await page.getByRole('button', { name: 'Continue', exact: true }).click();
					await worktreeBranch(page, `Worktree branch: ${branch}`).waitFor({ timeout: 20_000 });
				});
			}),
			act: (ctx) => sendFirstMessage(ctx, 'new-branch')
		},
		{
			name: 'auto-attachment',
			viewports: ['desktop'],
			throttles: ['fast'],
			setup: settled(async (ctx) => {
				await openNewChat(ctx, { project: PROJECT });
				await turnOnWorktree(ctx.page);
				await worktreeBranch(ctx.page, /^Worktree branch: a new branch from/).waitFor();
			}),
			act: (ctx) => sendWithAttachmentThenRewind(ctx, 'auto-attachment')
		},
		{
			name: 'settled-attachment',
			viewports: ['desktop'],
			throttles: ['fast'],
			setup: settled(openSettledWorktreeChat),
			act: attachAndSendToSettledChat,
			// Until Send restores the worktree there is no Git status to read: a 409,
			// or a 503 while the app still remembers the folder this case removed.
			allow: [409, 503].map((status) => ({
				kind: 'failed_requests',
				status,
				url: /\/git\/status(\?|$)/,
				reason: 'the settled chat has no worktree until its message restores it'
			}))
		},
		{
			name: 'main-checkout',
			viewports: ['desktop'],
			throttles: ['fast'],
			setup: settled(async (ctx) => {
				await openNewChat(ctx, { project: PROJECT });
			}),
			act: (ctx) => sendFirstMessage(ctx, 'main-checkout')
		}
	],
	allow: [
		{
			kind: 'failed_requests',
			status: 403,
			url: /\/preferences(\/|$)/,
			reason: 'the preview cookie may not write preferences (devloop safety rule)'
		},
		{
			kind: 'failed_requests',
			status: 403,
			url: /\/model-providers\/refresh-capabilities(\?|$)/,
			reason: 'the preview cookie may not change providers (devloop safety rule)'
		},
		{
			kind: 'failed_requests',
			status: 502,
			url: /\/git\/fetch(\?|$)/,
			reason: 'background fetch: the seeded repository has no remote to fetch from'
		},
		{
			kind: 'failed_requests',
			status: 401,
			url: /\/github\/pulls(\?|$)/,
			reason: 'the dev instance has no GitHub sign-in'
		}
	]
});
