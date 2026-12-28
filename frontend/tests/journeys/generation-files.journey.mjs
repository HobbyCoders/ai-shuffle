// Journey: fal.ai generations as the user meets them: the price before paying,
// one approval, and every file or text the run returned.
//
// Needs `up --fake-fal` (scripts/devloop/ci.py starts it for this file).
//
// Cases:
//   pick-approve-files  [script:generation-files]: the choice card shows a price;
//                       the pick is approved once and its files show, also after a reload
//   estimated-images    the approval asks for fal's estimate of the run, not the
//                       model's lower base rate, and all four images show, in a
//                       row that does not grow as they load
//   text                a model without a prompt answers with a long text, shown to its
//                       end, also after a reload; one too long for the row has a link

import { readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, expect, openNewChat, pickAccess, typeAndSend, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const PROMPT_READ_MS = 500; // the spending prompt ignores a press in its first 300 ms

const CAPTION_START = 'A small red robot stands on a wooden '.length;

const submissions = (status) =>
	readFileSync(status.fake_fal.log, 'utf8').split('\n').filter((line) => line.includes('"event": "submit"')).length;

const transcript = (page) => page.getByRole('log', { name: 'Conversation messages' });

/** Saving a pick is owner only (app/core/preview_access.py): the local-owner port answers the card's own request. */
async function answerAsOwner(route, status) {
	const request = route.request();
	if (request.method() !== 'PUT') return route.continue();
	const origin = `http://127.0.0.1:${status.app.local_port}`;
	const { pathname, search } = new URL(request.url());
	const response = await fetch(origin + pathname + search, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json', Origin: origin, 'Sec-Fetch-Site': 'same-origin' },
		body: request.postData()
	});
	await route.fulfill({ status: response.status, contentType: 'application/json', body: await response.text() });
}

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
	await page.route('**/api/v1/generation/choices/**', (route) => answerAsOwner(route, status));
	await openNewChat(ctx, { project: PROJECT });
	await pickAccess(page, 'Bypass');
	await page.waitForTimeout(800);
}

async function approve(page, amount) {
	const button = page.getByRole('button', { name: 'Approve', exact: true });
	await button.waitFor({ timeout: 30_000 });
	expect(await page.getByRole('heading', { name: amount }).isVisible(), `the approval names ${amount}`);
	await page.waitForTimeout(PROMPT_READ_MS);
	await button.click();
	await button.waitFor({ state: 'hidden', timeout: 10_000 });
}

/** The next row of pictures: its height as it appears, and once they have all loaded. */
const rowHeights = (page) => page.evaluate(() => new Promise((done) => {
	new MutationObserver((_, observer) => {
		const row = document.querySelector('[data-testid="tool-media"]');
		if (!row) return;
		observer.disconnect();
		const empty = row.offsetHeight;
		Promise.all([...row.querySelectorAll('img')].map((img) => img.decode())).then(() => done([empty, row.offsetHeight]));
	}).observe(document.body, { childList: true, subtree: true });
}));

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
		const files = transcript(page).getByRole('link', { name: /^Model / });
		const labels = async () => (await files.allInnerTexts()).map((label) => label.replace(/\s+/g, ' ').trim());
		await files.first().waitFor({ timeout: 10_000 });
		const live = await labels();
		expect(live.join() === 'Model GLB,Model OBJ,Model FBX,Model USDZ,Model pre remeshed GLB', `each file has its own name, the finished model first (${live})`);
		const opened = await page.evaluate(async (href) => {
			const response = await fetch(href);
			return `${response.status} ${new TextDecoder().decode((await response.arrayBuffer()).slice(0, 4))}`;
		}, await files.first().getAttribute('href'));
		expect(opened === '200 glTF', `the first file opens as a model (${opened})`);
		expect(submissions(status) === before + 1, 'fal.ai was asked once');

		await mark('reload');
		await page.reload({ waitUntil: 'domcontentloaded' });
		// A new step once the recorder has seen the old page go (as in reload-midstream).
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('page reloaded');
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
		const [[empty, loaded]] = await Promise.all([
			rowHeights(page), approve(page, '$0.60'), page.getByTestId('tool-media').waitFor({ timeout: 60_000 })
		]);
		expect(empty === loaded, `the row of pictures has its height before they load (${empty}px, then ${loaded}px)`);
		await waitTurnSettled(page, { text: 'The run has ended.' });
		await transcript(page).getByText('4 images').waitFor({ timeout: 10_000 });
		expect(submissions(status) === before + 1, 'fal.ai was asked once');
	}
};

const text = {
	name: 'text',
	throttles: ['fast'],
	setup,
	async act({ page, mark, status, variant }) {
		const before = submissions(status);
		const ask = async (length) => {
			await fetch(`${status.fake_fal.url}/_fake/jobs`, { method: 'POST', body: JSON.stringify({ seconds: 1, text: length, times: 1 }) });
			await typeAndSend(page, `describe the picture ${fakeAiTag(variant, 'generation-files')}`);
			await waitTurnSettled(page, { text: 'The run has ended.' });
		};
		/** The reply as the tool row of the `nth` answer shows it, and the links beside it. */
		const shown = async (nth) => {
			const row = transcript(page).getByText('runFalModel').nth(nth);
			if (!(await row.isVisible())) await transcript(page).getByText(/^Worked for/).nth(nth).click();
			await row.click();
			const text = transcript(page).getByText('A small red robot stands on a wooden table.').nth(nth);
			await text.waitFor({ timeout: 10_000 });
			return { length: /table\.+/.exec(await text.innerText())[0].length + CAPTION_START, link: transcript(page).getByRole('link', { name: 'Full reply' }) };
		};
		await mark('ask what a picture shows');
		await ask(4_000);
		await mark('open the tool call');
		const live = await shown(0);
		expect(live.length === 4_000, `the whole reply shows (${live.length} characters)`);
		expect((await live.link.count()) === 0, 'a whole reply needs no link');

		await mark('reload');
		await page.reload({ waitUntil: 'domcontentloaded' });
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('page reloaded');
		await waitTurnSettled(page, { text: 'The run has ended.' });
		expect((await shown(0)).length === 4_000, 'the whole reply shows after a reload');

		await mark('ask for a very long text');
		await ask(90_000);
		await mark('open the second tool call');
		const cut = await shown(1);
		expect(cut.length > 50_000 && cut.length < 65_536, `the row is filled (${cut.length} characters)`);
		const whole = await page.evaluate(async (href) => (await (await fetch(href)).json()).reply.results.length, await cut.link.last().getAttribute('href'));
		expect(whole === 90_000, `its link has the whole reply (${whole} characters)`);
		expect(submissions(status) === before + 2, 'fal.ai was asked once for each');
	}
};

await runJourney({
	name: 'generation-files',
	cases: [pickApproveFiles, estimatedImages, text],
	allow: [...DEV_INSTANCE_NOISE]
});
