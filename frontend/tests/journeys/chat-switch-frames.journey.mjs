// Journey: what every painted frame shows while switching chats.
//
// Cases:
//   no-previous-rows-after-select   long ↔ short chat (both opened once, so cached), round
//                                   trips: from the first frame the new chat is selected
//                                   until 2 s later, no frame shows the chat that was left
//                                   (its session tag or any of its rows) (#1352)
//   no-previous-rows-with-attachment the same with a file pending in the long chat's composer
//                                   when it is left, as #1352 was first captured
//   first-open-no-previous-rows     the same judgement for opens the tab has not loaded yet:
//                                   loaded on the long chat, then the short chat and the
//                                   other-project chat for the first time, then back
//   first-open-with-attachment      that, with a file pending in the long chat's composer
//   send-then-switch-straight-back  send in a chat, leave for another at once and come
//                                   straight back: no frame of that chat shows fewer
//                                   messages than it did before leaving (#1142)
//
// JOURNEY_SWITCHES sets the round trips per case (default 3; measurement runs use 10).
import { runJourney } from './runner.mjs';
import {
	SEEDED,
	composer,
	expect,
	gotoApp,
	openFromSidebar,
	uniq,
	waitChat,
	waitChatOpen
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { oldRowsUnderNewTitle, previousChatFrames, transcriptNow, watchSwitchFrames } from './lib/switch-frames.mjs';

const ROUND_TRIPS = Math.max(1, Number(process.env.JOURNEY_SWITCHES || 3));
const WATCH_MS = 2000;

/** Wait until the surface names a chat other than `tag`. */
const waitLeft = (page, tag) =>
	page.waitForFunction((tag) => {
		const el = document.querySelector('[data-ui-state="chat"]');
		const now = el?.getAttribute('data-ui-session');
		return !!now && now !== 'none' && now !== tag;
	}, tag, { timeout: 60_000, polling: 'raf' });

/** Both seeded chats opened once in-page, so every recorded switch is a cached open. */
async function warmBoth(page, status) {
	await gotoApp(page, status);
	await waitChat(page, { surface: 'new' });
	await openFromSidebar(page, SEEDED.no_project);
	await waitChatOpen(page, { messagesAtLeast: 2, hold: 800 });
	await openFromSidebar(page, SEEDED.long);
	await waitChatOpen(page, { messagesAtLeast: 50, hold: 800 });
}

async function attachPending(page) {
	const box = composer(page);
	if ((await box.locator('[data-file-chip]').count()) > 0) return;
	await page.locator('input[type="file"]').first().setInputFiles({ name: `pending-${uniq()}.txt`, mimeType: 'text/plain', buffer: Buffer.from('pending attachment\n') });
	await box.locator('[data-file-chip]').first().waitFor({ timeout: 20_000 });
}

/** One recorded switch to `title`; returns the frames that showed the chat left behind. */
async function switchTo(page, title, messagesAtLeast) {
	const left = await transcriptNow(page);
	const stop = await watchSwitchFrames(page);
	const clicked = Date.now();
	await openFromSidebar(page, title);
	await waitLeft(page, left.session);
	await waitChatOpen(page, { messagesAtLeast, hold: 0 });
	await page.waitForTimeout(Math.max(0, WATCH_MS - (Date.now() - clicked)));
	const frames = await stop();
	// Compact trace for the report: t:session:messages:rows per distinct frame.
	const trace = frames.map((f) => `${f.t}:${f.session}:${f.messages}:${f.rows.length}:${f.active ? f.active.slice(0, 6) : '-'}`).join(' ');
	// Informational: a first open holds the left transcript until the new one paints.
	const underNew = oldRowsUnderNewTitle(frames, left, title);
	const heldMs = underNew.length ? (frames[frames.indexOf(underNew.at(-1)) + 1]?.t ?? frames.at(-1).t) - underNew[0].t : 0;
	return { left, frames, trace, heldMs, ...previousChatFrames(frames, left) };
}

function switchingCase(name, { attachment }) {
	return {
		name,
		async setup({ page, status }) {
			await warmBoth(page, status);
		},
		async act({ page, mark, log }) {
			const flashes = [];
			const targets = [
				[SEEDED.no_project, 2],
				[SEEDED.long, 50]
			];
			for (let trip = 0; trip < ROUND_TRIPS; trip++) {
				for (const [title, atLeast] of targets) {
					// The long chat is the one left with a file pending (it has a project to upload to).
					if (attachment && title === SEEDED.no_project) await attachPending(page);
					await mark(`switch ${trip + 1} to ${title}`);
					const result = await switchTo(page, title, atLeast);
					log(`to ${title}: selected at ${result.selectedAt} ms, ${result.frames.length} distinct frames, ${result.bad.length} showing the chat left, left rows under the new title for ${result.heldMs} ms [${result.trace}]`);
					if (result.bad.length) flashes.push({ trip, title, selectedAt: result.selectedAt, bad: result.bad.slice(0, 4) });
				}
			}
			log(`switches: ${ROUND_TRIPS * targets.length}, with a frame of the chat left: ${flashes.length}`);
			expect(flashes.length === 0, `no frame shows the previous chat after the new one is selected (${JSON.stringify(flashes)})`);
		}
	};
}

await runJourney({
	name: 'chat-switch-frames',
	cases: [
		{ ...switchingCase('no-previous-rows-after-select', { attachment: false }), viewports: ['desktop'], throttles: ['fast'] }
	],
	allow: [...DEV_INSTANCE_NOISE]
});
