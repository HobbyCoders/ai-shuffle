// Journey: pages an agent shows with ShowPage are part of its reply.
//
// Cases:
//   shown-pages  [script:show-page]: a page passed as markup and one read from a
//                file appear where they were shown, stay out of the work log when
//                the turn ends, and still show after a reload with the file gone;
//                a failed call shows no page
//   many-pages   [script:show-page-many]: eight pages of mixed height are each as
//                tall as their content, and still are after a reload loads all of
//                them at once; only the one that fills its window scrolls inside

import { existsSync } from 'node:fs';
import { join } from 'node:path';
import { fakeAiTag, runJourney } from './runner.mjs';
import { PROJECT, expect, openNewChat, pickAccess, typeAndSend, waitChatOpen, waitTurnSettled } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

/** Both pages are drawn, in order, each in a frame that cannot reach the app. */
async function expectPages(page, when) {
	const frames = page.locator('figure.html-artifact.revealed iframe');
	await frames.nth(1).waitFor({ timeout: 60_000 });
	expect(await page.locator('figure.html-artifact').count() === 2, `two pages ${when}, none for the failed call`);
	for (const sandbox of await frames.evaluateAll((all) => all.map((frame) => frame.getAttribute('sandbox')))) {
		expect(sandbox?.includes('allow-scripts') && !sandbox.includes('allow-same-origin'), `the page is sandboxed (${sandbox})`);
	}
	const first = page.locator('figure.html-artifact iframe').nth(0).contentFrame();
	const second = page.locator('figure.html-artifact iframe').nth(1).contentFrame();
	await first.getByText('210 ms').waitFor({ timeout: 30_000 });
	await second.getByText('Page from a file').waitFor({ timeout: 30_000 });
	const log = page.locator('section[aria-label="Work log"]').last();
	expect(await log.getByRole('button', { name: /^Show work details/ }).count() === 1, `the work is folded ${when}`);
	for (const frame of [first, second]) expect(await frame.locator('body').isVisible(), `the page stays on screen over the folded work ${when}`);
}

const shownPages = {
	name: 'shown-pages',
	allow: [{ kind: 'layout_shift', reason: 'a page takes its own height once it has rendered; the scripted work under it is already there' }],
	async setup(ctx) {
		await openNewChat(ctx, { project: PROJECT });
		await pickAccess(ctx.page, 'Bypass');
	},
	async act({ page, mark, status, variant }) {
		await mark('ask for the numbers');
		await typeAndSend(page, `which release got slower? ${fakeAiTag(variant, 'show-page')}`);
		await waitTurnSettled(page, { text: 'Release 0.44 is the one to look at.' });
		await mark('the turn has settled');
		await expectPages(page, 'after the turn');
		expect(!existsSync(join(status.workspace_dir, 'dev-sandbox', 'shown-page.html')), 'the source file is gone');
		await mark('reload');
		await page.reload({ waitUntil: 'domcontentloaded' });
		// A new step once the recorder has seen the old page go (as in reload-midstream).
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('page reloaded');
		await waitChatOpen(page, { messagesAtLeast: 2 });
		await expectPages(page, 'after a reload');
	}
};

const PAGES = 8;

/** Each page's height once none has changed for a second, and which ones scroll inside a fixed frame. */
async function pageHeights(page, when) {
	await page.waitForFunction((count) => {
		const now = [...document.querySelectorAll('figure.html-artifact.revealed .frame-clip')].map((clip) => clip.style.height).join();
		if (now !== window.__pageHeights) { window.__pageHeights = now; window.__pageHeightsAt = performance.now(); }
		return now.split(',').length === count && performance.now() - window.__pageHeightsAt > 1000;
	}, PAGES, { timeout: 60_000 });
	const pages = await page.locator('figure.html-artifact').evaluateAll((all) => all.map((figure) => ({
		name: figure.getAttribute('aria-label').replace('HTML artifact: ', ''),
		height: Number.parseInt(figure.querySelector('.frame-clip').style.height, 10),
		scrolls: figure.classList.contains('fixed')
	})));
	const scrolling = pages.filter((one) => one.scrolls).map((one) => one.name);
	expect(scrolling.length === 1 && scrolling[0].startsWith('Full-screen mockup'), `only the page that fills its window scrolls inside ${when} (${scrolling.join(', ') || 'none'})`);
	return pages.map((one) => one.height);
}

const manyPages = {
	name: 'many-pages',
	allow: [{ kind: 'layout_shift', reason: 'eight pages take their own heights as they render' }],
	setup: shownPages.setup,
	async act({ page, mark, variant }) {
		await mark('ask for eight pages');
		await typeAndSend(page, `show me everything ${fakeAiTag(variant, 'show-page-many')}`);
		await waitTurnSettled(page, { text: 'Those are all eight.' });
		const before = await pageHeights(page, 'after the turn');
		expect(before[2] > 6000, `the long report has its full height (${before[2]}px)`);
		await mark('reload');
		await page.reload({ waitUntil: 'domcontentloaded' });
		await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
		await mark('page reloaded');
		await waitChatOpen(page, { messagesAtLeast: 2 });
		const after = await pageHeights(page, 'after a reload');
		expect(after.join() === before.join(), `every page keeps its height after a reload (${before.join()} then ${after.join()})`);
	}
};

await runJourney({ name: 'show-page', cases: [shownPages, manyPages], allow: [...DEV_INSTANCE_NOISE] });
