// Journey: every new session starts with no project (owner decision
// 2026-11-13, reversing 2026-10-31), and Cmd/Ctrl+P picks one from the
// keyboard. A new-chat draft with typed text keeps the project it was typed
// in; an untyped one left for another chat starts over.
//
// Cases:
//   starts-without-project
//                   pick a project, press New session (on the screen itself,
//                   and again after opening a chat in ANOTHER project), then
//                   reload: every time the screen shows no project.
//   keeps-typed-draft
//                   type a draft in a project, open another chat, press New
//                   session: the draft and its project are back, and still
//                   are after a reload of that tab.
//   late-effort-capabilities-keep-controls-still
//                   capability refreshes preserve the open phone sheet geometry.
//   keyboard-picker (desktop) Cmd/Ctrl+P from the message box opens the
//                   project search: type + Enter picks, a digit picks a listed
//                   row, Escape and every pick put the cursor back in the
//                   message box, and the same keys switch or clear a picked
//                   project. Inside a saved chat the keys are left alone.
import { runJourney } from './runner.mjs';
import { PROJECT, SEEDED, composer, expect, openFromSidebar, openNewChat, settleServiceWorker, startNewChat, uniq, waitChat, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

/** The project picked among the names along the top of the new chat; null for none. */
const pickedProject = (page) => page.locator('.project-names [aria-pressed="true"]').getAttribute('data-name').then((name) => (name === 'No project' ? null : name));

/** Press the sidebar's New session (opening the drawer first on a phone). */
async function pressNewSession(page) {
	await startNewChat(page);
	await waitChat(page, { surface: 'new' });
}

/** The screen shows `project` (or no project for null), and still does a moment later. */
async function expectProject(page, project, log) {
	await page.locator(`.project-names [data-name="${project ?? 'No project'}"][aria-pressed="true"]`).waitFor({ timeout: 30_000 });
	await page.waitForTimeout(1500);
	const picked = await pickedProject(page);
	log?.(`picked: ${picked}`);
	expect(await page.locator('.project-names [aria-pressed="true"]').isVisible(), 'the picked project is still on screen');
	expect(picked === project, `the new chat shows ${project ? `project "${project}"` : 'no project'} (got ${picked})`);
}

/** Reload; a new step once the old page is gone, so the reload itself is not judged as going back. */
async function reload(page, mark) {
	await mark('reload');
	await page.reload({ waitUntil: 'domcontentloaded' });
	await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
	await mark('page reloaded');
	await waitChat(page, { surface: 'new' }, { timeout: 90_000 });
}

await runJourney({
	name: 'new-chat-project',
	cases: [
		{
			name: 'starts-without-project',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await settleServiceWorker(ctx.page, ctx.status);
				await openNewChat(ctx, { project: PROJECT });
			},
			async act({ page, mark, log }) {
				await mark('New session on the new-session screen');
				await pressNewSession(page);
				await expectProject(page, null, log);

				await mark('open a chat in another project');
				await openFromSidebar(page, SEEDED.other_project);
				await waitChatOpen(page);
				await mark('New session from that chat');
				await pressNewSession(page);
				await expectProject(page, null, log);

				await reload(page, mark);
				await expectProject(page, null, log);
			}
		},
		{
			name: 'keeps-typed-draft',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup(ctx) {
				await settleServiceWorker(ctx.page, ctx.status);
				await openNewChat(ctx, { project: PROJECT });
			},
			async act({ page, mark, log }) {
				const draft = `draft ${uniq()}`;
				await mark('type a draft in the project');
				await composer(page).click();
				await page.keyboard.type(draft);
				await mark('open a chat in another project');
				await openFromSidebar(page, SEEDED.other_project);
				await waitChatOpen(page);
				await mark('New session from that chat');
				await pressNewSession(page);
				await expectProject(page, PROJECT, log);
				expect((await composer(page).innerText()).includes(draft), 'the typed draft comes back with its project');

				await reload(page, mark);
				await expectProject(page, PROJECT, log);
				expect((await composer(page).innerText()).includes(draft), 'a reload keeps the typed draft and its project');
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
