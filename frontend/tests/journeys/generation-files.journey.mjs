// Journey: fal.ai generations as the user meets them: the price before paying,
// one approval, and every file or text the run returned.
//
// Needs `up --fake-fal` (scripts/devloop/ci.py starts it for this file).
//
// Cases:
//   pick-approve-files  [script:generation-files]: the choice card shows a price;
//                       the pick is approved once and its files show, also after a reload
//   estimated-images    the approval asks for fal's estimate of the run, not the
//                       model's lower base rate, and all four images show
//   text                a model without a prompt answers with text

import { readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, expect, openNewChat, pickAccess, typeAndSend, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const PROMPT_READ_MS = 500; // the spending prompt ignores a press in its first 300 ms

const submissions = (status) =>
	readFileSync(status.fake_fal.log, 'utf8').split('\n').filter((line) => line.includes('"event": "submit"')).length;

const transcript = (page) => page.getByRole('log', { name: 'Conversation messages' });

async function setup(ctx) {
	const { status, page, deferCleanup } = ctx;
	if (!status.fake_fal) throw new Error('this journey needs `python -m scripts.devloop up --fake-fal`');
	await fetch(`${status.fake_fal.url}/_fake/jobs`, { method: 'POST', body: JSON.stringify({ seconds: 1 }) });
	// Saved files would leave the seeded checkout dirty for the next journey.
	deferCleanup(() => {
		for (const folder of ['generated-models', 'generated-images']) {
			rmSync(join(status.workspace_dir, 'dev-sandbox', folder), { recursive: true, force: true });
		}
	});
	await openNewChat(ctx, { project: PROJECT });
	await pickAccess(page, 'Bypass');
	await page.waitForTimeout(800);
}

async function approve(page, amount) {
	const button = page.getByRole('button', { name: 'Approve', exact: true });
	await button.waitFor({ timeout: 30_000 });
	expect(await page.getByText(amount).first().isVisible(), `the approval names ${amount}`);
	await page.waitForTimeout(PROMPT_READ_MS);
	await button.click();
	await button.waitFor({ state: 'hidden', timeout: 10_000 });
}

const pickApproveFiles = {
	name: 'pick-approve-files',
	throttles: ['fast'],
	setup,
	async act({ page, mark, status, variant }) {
		const before = submissions(status);
		await mark('ask for a 3D model');
		await typeAndSend(page, `make a robot ${fakeAiTag(variant, 'generation-files')}`);
		const card = page.locator('section.gcc').last();
		await card.waitFor({ timeout: 30_000 });
		await waitTurnSettled(page, { text: 'Pick a model above.' });
		await card.locator('.gcc-receipt[aria-busy="false"]').filter({ hasText: '$1.20' }).waitFor({ timeout: 20_000 });
		expect(submissions(status) === before, 'nothing was submitted for a price');

		await mark('use the picked model');
		await card.getByRole('button', { name: 'Use this' }).click();
		await approve(page, '$1.20');
		await waitTurnSettled(page, { text: 'The run has ended.' });
		const files = transcript(page).getByRole('link', { name: /\.(glb|fbx|obj|usdz)/ });
		const labels = async () => (await files.allInnerTexts()).map((label) => label.replace(/\s+/g, ' ').trim());
		await files.first().waitFor({ timeout: 10_000 });
		const live = await labels();
		expect(/\.glb/.test(live[0]), `the model comes first (${live})`);
		expect(new Set(live).size === live.length && live.length > 1, `each file has its own name (${live})`);
		const opened = await page.evaluate(async (href) => {
			const response = await fetch(href);
			return `${response.status} ${new TextDecoder().decode((await response.arrayBuffer()).slice(0, 4))}`;
		}, await files.first().getAttribute('href'));
		expect(opened === '200 glTF', `the first file opens as a model (${opened})`);
		expect(submissions(status) === before + 1, 'fal.ai was asked once');

		await mark('reload', { allowRemount: true });
		await page.reload();
		await waitTurnSettled(page, { text: 'The run has ended.' });
		await files.first().waitFor({ timeout: 10_000 });
		expect((await labels()).join() === live.join(), 'the same files show after a reload');
	}
};

const estimatedImages = {
	name: 'estimated-images',
	throttles: ['fast'],
	setup,
	async act({ page, mark, status, variant }) {
		const before = submissions(status);
		await mark('ask for four pictures');
		await typeAndSend(page, `make four pictures ${fakeAiTag(variant, 'generation-files')}`);
		await approve(page, '$0.60');
		await waitTurnSettled(page, { text: 'The run has ended.' });
		const images = transcript(page).locator('img[src*="/api/"]');
		await images.nth(3).waitFor({ timeout: 10_000 });
		expect((await images.count()) === 4, 'all four images show');
		expect(submissions(status) === before + 1, 'fal.ai was asked once');
	}
};

const text = {
	name: 'text',
	throttles: ['fast'],
	setup,
	async act({ page, mark, status, variant }) {
		const before = submissions(status);
		await mark('ask what a picture shows');
		await typeAndSend(page, `describe the picture ${fakeAiTag(variant, 'generation-files')}`);
		await waitTurnSettled(page, { text: 'The run has ended.' });
		const result = transcript(page).getByText('A small red robot stands on a wooden table.');
		if (!(await result.count())) await transcript(page).getByRole('button', { name: /fal model/i }).first().click();
		await result.first().waitFor({ timeout: 10_000 });
		expect(submissions(status) === before + 1, 'fal.ai was asked once');
	}
};

await runJourney({
	name: 'generation-files',
	cases: [pickApproveFiles, estimatedImages, text],
	allow: [...DEV_INSTANCE_NOISE]
});
