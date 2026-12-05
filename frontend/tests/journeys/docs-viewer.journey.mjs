// Docs viewer (#1475, #1476, #1478, #1554, #1581): "On this page" is there on
// every open and reaches a repeated heading by its own anchor; a reload reopens
// the document; Docs adds no browser history entry of its own; every search
// result opened marks and shows its match, a whole word before letters inside
// another word; and a page holding the query's words together ranks first in
// the Docs panel and in Spotlight, whose rows read as text, not Markdown.
import { runJourney } from './runner.mjs';
import { expect, gotoApp } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const workspace = (page) => page.getByRole('navigation', { name: 'Workspace', exact: true });
const docsList = (page) => page.getByRole('navigation', { name: 'Documentation', exact: true });
const docTitle = (page) => page.locator('.docs-content h1').first();

async function openDestination(page, label) {
	if (!await workspace(page).isVisible()) await page.getByRole('button', { name: /^Chats(?: \(|$)|Show sidebar/ }).first().click();
	const entry = workspace(page).getByRole('button', { name: label, exact: true });
	if (await entry.count()) await entry.click();
	else {
		await workspace(page).getByRole('button', { name: 'More', exact: true }).click();
		await page.getByRole('menuitem', { name: label, exact: true }).click();
	}
}

/** The marked search hit as one string, and whether its first part is inside the visible pane. */
async function hit(page) {
	return page.evaluate(() => {
		const marks = [...document.querySelectorAll('mark.doc-find-hit')];
		const pane = marks[0]?.closest('.view-main-slot')?.getBoundingClientRect();
		const box = marks[0]?.getBoundingClientRect();
		return {
			text: marks.map((m) => m.textContent).join(''),
			visible: !!(pane && box && box.top >= pane.top && box.bottom <= pane.bottom)
		};
	});
}

await runJourney({
	name: 'docs-viewer',
	allow: DEV_INSTANCE_NOISE,
	cases: [ {
		// #1581: a page holding the query's words together ranks first in the
		// Docs panel, whatever the query's punctuation, and opening it marks them.
		name: 'search-phrase-ranking',
		viewports: ['desktop'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openDestination(page, 'Docs');
			await docsList(page).waitFor();
		},
		async act({ page, mark }) {
			const sentence = 'write its prompt (its instructions), and choose its tools';
			const docsResults = page.locator('[aria-label="Doc search results"]');
			const firstDocsRow = async (query) => {
				await page.getByRole('searchbox', { name: 'Search docs', exact: true }).fill(query);
				await docsResults.getByRole('button').first().waitFor();
				return (await docsResults.getByRole('button').first().innerText()).replace(/\s+/g, ' ').trim();
			};
			// The hyphenated word also counts as its separate words, so among the
			// pages holding them together the one titled with them wins.
			await mark('Docs panel: "remote-access" ranks Remote Access first');
			const hyphen = await firstDocsRow('remote-access');
			expect(hyphen.startsWith('Remote Access'), `the first Docs result for "remote-access" is Remote Access (${hyphen.slice(0, 80)})`);
			await mark('Docs panel: "remote, access!" ranks Remote Access first');
			const remote = await firstDocsRow('remote, access!');
			expect(remote.startsWith('Remote Access'), `the first Docs result is Remote Access (${remote.slice(0, 80)})`);
			await mark('Docs panel: a pasted sentence ranks its page first, and opening it marks the sentence');
			const pasted = await firstDocsRow(sentence);
			expect(pasted.startsWith('Quick Start') && pasted.includes('write its prompt'), `the first Docs result is Quick Start (${pasted.slice(0, 80)})`);
			await docsResults.getByRole('button').first().click();
			await page.locator('mark.doc-find-hit').first().waitFor();
			await page.waitForTimeout(300);
			const marked = await hit(page);
			expect(marked.text === sentence && marked.visible, `the opened page marks and shows the sentence (${JSON.stringify(marked)})`);
		}
	}]
});
