// Journey: a chat that only waits for its own scheduled wake-up is at rest.
//
// The fake AI calls ScheduleWakeup and ends its turn. Nothing runs, so the
// composer shows no Stop and the sidebar row rests with the time it wakes. The
// running tasks list shows the wake-up, and its ✕ cancels it. Guards: Stop
// stays up for the wait, the row says the chat is working, the wake-up is
// listed nowhere, or ✕ leaves it armed.
//
// Cases ([script:schedule-wakeup] arms a wake 90 s out):
//   cancel-from-tasks   the wake-up is listed, then cancelled with its ✕
//   rests-in-sidebar    the chat's row shows the wake time, outside Working
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, api, expect, laneOf, openNewChat, pickAccess, showSidebar, stopButton, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { trackCaseChats } from './lib/case-chats.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { STOP_SELECTOR, expectStopFollowsStreaming, markTime } from './lib/timeline.mjs';

/** Send the script that arms a wake-up and wait out its turn; returns the new chat's ID. */
async function armWake({ page, variant, createdChats }) {
	await typeAndSend(page, `check the build tok-${uniq()} ${fakeAiTag(variant, 'schedule-wakeup')}`);
	await waitTurnSettled(page, { text: "I'll pick this up when it fires.", messagesAtLeast: 2 });
	const [id] = await createdChats();
	return id;
}

const cancelFromTasks = {
	name: 'cancel-from-tasks',
	async setup(ctx) {
		ctx.createdChats = trackCaseChats(ctx.page.context());
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(ctx.page, 'Bypass');
		await ctx.page.waitForTimeout(800);
	},
	async act(ctx) {
		const { page, mark } = ctx;
		await mark('send');
		const id = await armWake(ctx);
		const tasks = page.getByTestId('tasks-toggle');
		await tasks.filter({ hasText: /Scheduled wake-up\s*Wakes \S/ }).waitFor({ timeout: 10_000 });
		expect((await stopButton(page).count()) === 0, 'the wait offers no Stop');
		expect(Boolean((await api(page, 'GET', `/sessions/${id}`)).next_wake_at), 'the server holds the wake-up');

		await mark('cancel');
		const cancel = page.getByRole('button', { name: 'Cancel wake-up' });
		if (!(await cancel.isVisible())) await tasks.click();
		await cancel.click();
		await tasks.waitFor({ state: 'hidden', timeout: 10_000 });
		expect((await api(page, 'GET', `/sessions/${id}`)).next_wake_at === null, 'the wake-up is cancelled on the server');
		expect((await stopButton(page).count()) === 0, 'no Stop after the cancel');
	},
	verify({ recording }) {
		expectStopFollowsStreaming(recording, { from: markTime(recording, 'send') });
	}
};

const restsInSidebar = {
	name: 'rests-in-sidebar',
	throttles: ['fast'],
	setup: cancelFromTasks.setup,
	async act(ctx) {
		const { page, mark } = ctx;
		await mark('send');
		const id = await armWake(ctx);
		await showSidebar(page);
		const card = page.locator(`[data-session-card="${id}"]`);
		await card.filter({ hasText: /Wakes \S/ }).waitFor({ timeout: 10_000 });
		expect(!/Working|Running/.test(await card.innerText()), 'the row does not say the chat is working');
		expect((await laneOf(page, id)) === 'active', 'the row rests in Active');
		const group = await card.evaluate((row) => row.closest('[data-group]').getAttribute('data-group'));
		expect(group !== 'working', `the row is not under Working (${group})`);
	}
};

await runJourney({
	name: 'scheduled-wake',
	recorder: { selectors: [STOP_SELECTOR] },
	cases: [cancelFromTasks, restsInSidebar],
	allow: [...DEV_INSTANCE_NOISE]
});
