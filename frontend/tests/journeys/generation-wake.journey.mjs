// Journey: a 3D generation nobody waits for. The fake AI submits a fal.ai job
// with wait_for_completion=false and ends its turn; when fal is done the chat
// is woken by itself, the agent fetches the result with getGeneration, and the
// model shows as a file that opens. The job is paid for once.
//
// Needs `up --fake-fal` (scripts/devloop/ci.py starts it for this file).
//
// Case:
//   result-by-wake   [script:generation-wake]: approve the spend, "submitted",
//                    then the result without another message

import { readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, countUserRows, expect, openNewChat, pickAccess, typeAndSend, uniq, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { STOP_SELECTOR, expectStopFollowsStreaming, markTime } from './lib/timeline.mjs';

const JOB_SECONDS = 8;
const PROMPT_READ_MS = 500; // the spending prompt ignores a press in its first 300 ms

const submissions = (status) =>
	readFileSync(status.fake_fal.log, 'utf8').split('\n').filter((line) => line.includes('"event": "submit"')).length;

const resultByWake = {
	name: 'result-by-wake',
	throttles: ['fast'],
	async setup(ctx) {
		const { status, page, deferCleanup } = ctx;
		if (!status.fake_fal) throw new Error('this journey needs `python -m scripts.devloop up --fake-fal`');
		await fetch(`${status.fake_fal.url}/_fake/jobs`, { method: 'POST', body: JSON.stringify({ seconds: JOB_SECONDS }) });
		// The saved model would leave the seeded checkout dirty for the next journey.
		deferCleanup(() => rmSync(join(status.workspace_dir, 'dev-sandbox', 'generated-models'), { recursive: true, force: true }));
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(page, 'Bypass');
		await page.waitForTimeout(800);
	},
	async act({ page, mark, status, variant, log }) {
		const token = `tok-${uniq()}`;
		const before = submissions(status);
		await mark('send');
		await typeAndSend(page, `make a robot ${token} ${fakeAiTag(variant, 'generation-wake')}`);
		const approve = page.getByRole('button', { name: 'Approve', exact: true });
		await approve.waitFor({ timeout: 30_000 });
		await page.waitForTimeout(PROMPT_READ_MS);
		await mark('approve the spend');
		await approve.click();
		await approve.waitFor({ state: 'hidden', timeout: 10_000 });
		await waitTurnSettled(page, { text: 'It will come to this chat by itself.', messagesAtLeast: 2, hold: 0 });
		const file = page.getByRole('log', { name: 'Conversation messages' }).getByRole('link', { name: /^fal-gen-.*\.glb/ });
		expect((await file.count()) === 0, 'the turn ended without the file');

		await mark('the result arrives');
		const t0 = Date.now();
		await waitTurnSettled(page, { text: 'It is saved and shown above.', messagesAtLeast: 4 });
		log(`the result came ${Date.now() - t0}ms after the first turn ended`);
		await file.waitFor({ timeout: 10_000 });
		expect((await file.count()) === 1, 'the model shows once');
		const opened = await page.evaluate(async (href) => {
			const response = await fetch(href);
			return `${response.status} ${new TextDecoder().decode((await response.arrayBuffer()).slice(0, 4))}`;
		}, await file.getAttribute('href'));
		expect(opened === '200 glTF', `the shown file opens as a model (${opened})`);
		expect((await countUserRows(page, 'a generation finished')) === 1, 'the chat was woken once');
		expect(submissions(status) === before + 1, 'fal.ai was asked once');
	},
	verify({ recording }) {
		expectStopFollowsStreaming(recording, { from: markTime(recording, 'send') });
	}
};

await runJourney({
	name: 'generation-wake',
	recorder: { selectors: [STOP_SELECTOR] },
	cases: [resultByWake],
	allow: [...DEV_INSTANCE_NOISE]
});
