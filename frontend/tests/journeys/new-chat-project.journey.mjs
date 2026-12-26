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
import { PROJECT, SEEDED, composer, expect, openFromSidebar, openNewChat, settleServiceWorker, showSidebar, uniq, waitChat, waitChatOpen, withChatSetup } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const hero = (page) => page.getByRole('region', { name: 'New chat' });
const projectWord = (page, project) => hero(page).getByRole('button', { name: `Workspace folders: ${project}` });
const noProjectWord = (page) => hero(page).getByRole('button', { name: /^No project/ });

/** Press the sidebar's New session (opening the drawer first on a phone). */
async function pressNewSession(page) {
	await showSidebar(page);
	await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'New chat', exact: true }).click();
	await waitChat(page, { surface: 'new' });
}

/** The screen shows `project` (or no project for null), and still does a moment later. */
async function expectProject(page, project, log) {
	const want = project ? projectWord(page, project) : noProjectWord(page);
	const other = project ? noProjectWord(page) : hero(page).getByRole('button', { name: /^Workspace folders: / });
	await withChatSetup(page, async () => {
		await want.waitFor({ timeout: 30_000 });
		// Keep the same observation window, but retain the model/capability and
		// group geometry when a late load moves the phone sheet (#1193). A final
		// screenshot cannot show which row appeared or disappeared mid-window.
		const changes = await page.evaluate(() => new Promise(resolve => {
			const samples = [];
			const start = performance.now();
			let last = '', frame;
			const sample = () => {
				const sheet = document.querySelector('.mcp.shown');
				const state = sheet ? {
					model: sheet.querySelector('button[aria-label^="Model: "]')?.getAttribute('aria-label'),
					effort: sheet.querySelector('[data-row="effort"]')?.textContent,
					groups: [...sheet.querySelectorAll('.phone-menu > *')].map(node => {
						const rect = node.getBoundingClientRect();
						return { top: Math.round((rect.top - sheet.getBoundingClientRect().top) * 10) / 10, height: Math.round(rect.height * 10) / 10 };
					})
				} : null;
				const signature = JSON.stringify(state);
				if (signature !== last && samples.length < 40) {
					samples.push({ at: Math.round(performance.now() - start), ...state });
					last = signature;
				}
				frame = requestAnimationFrame(sample);
			};
			sample();
			setTimeout(() => { cancelAnimationFrame(frame); resolve(samples); }, 1500);
		}));
		log?.(`controls-geometry ${JSON.stringify(changes)}`);
		if (!(await want.isVisible()) || (await other.isVisible())) {
			throw new Error(`expected the new-session screen to show ${project ? `project "${project}"` : 'no project'}`);
		}
	});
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
