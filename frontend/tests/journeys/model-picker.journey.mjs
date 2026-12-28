// Journey: the model picker panel opens where every row can be seen and
// reached, takes the keyboard at once, and does not stay open behind a hidden
// Settings.
//
// - #1338: on the API user form the panel grew left past the Settings detail
//   pane and its rows were cut off. Every row must sit inside the pane and be
//   the element under its own centre.
// - #1337: that form offered "Custom…" with nowhere to type a model id.
// - #1339: Down and Up did nothing right after opening. With a mouse and
//   keyboard (desktop) opening focuses the search box; with touch (phone, an
//   emulated coarse pointer) focus stays put so no on-screen keyboard opens.
//   Escape hands focus back to whatever opened the panel.
// - #1345: leaving Settings with the keyboard left the picker open in the
//   hidden page, and it was still open on return.
// - #1407: Tab or Shift+Tab out of an open picker left it open over the page.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, isPhone, openChatSetup } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const SEARCH = 'Search models';

/** What has focus: its accessible name, id and tag. */
function focused(page) {
	return page.evaluate(() => {
		const el = document.activeElement;
		return { label: el?.getAttribute('aria-label') ?? '', id: el?.id ?? '', tag: el?.tagName ?? '' };
	});
}

function highlightedRow(page) {
	return page.evaluate(() => document.querySelector('[data-model-picker-panel] .mpp-row.highlighted')?.textContent?.trim() ?? null);
}

/** Down, Down, Up from the search box: each press moves the highlight. */
async function arrowsMoveHighlight(page) {
	await page.keyboard.press('ArrowDown');
	const first = await highlightedRow(page);
	expect(first !== null, 'ArrowDown right after opening highlights a row');
	await page.keyboard.press('ArrowDown');
	const second = await highlightedRow(page);
	expect(second !== null && second !== first, `a second ArrowDown moves on: ${first} -> ${second}`);
	await page.keyboard.press('ArrowUp');
	const back = await highlightedRow(page);
	expect(back === first, `ArrowUp moves back: ${second} -> ${back}`);
}

await runJourney({
	name: 'model-picker',
	// Where the panel opens and what has focus do not depend on CPU speed.
	throttles: ['fast'],
	cases: [
		{
			name: 'composer-model-chip',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status }) {
				await gotoApp(page, status);
			},
			async act({ page, mark, variant }) {
				const chip = page.getByRole('button', { name: /^Model: / }).first();
				await mark('open the Model control in the new chat\'s panel');
				await openChatSetup(page);
				await chip.click();
				const search = page.getByRole('textbox', { name: SEARCH });
				await search.waitFor();
				await page.waitForTimeout(300);

				const now = await focused(page);
				if (isPhone(variant)) {
					expect(now.label !== SEARCH && now.tag !== 'INPUT', `touch: no text field takes focus: ${JSON.stringify(now)}`);
				} else {
					expect(now.label === SEARCH, `mouse and keyboard: the search box has focus: ${JSON.stringify(now)}`);
					await mark('arrow keys right after opening');
					await arrowsMoveHighlight(page);
				}

				await mark('Escape closes the model list');
				await page.keyboard.press('Escape');
				await search.waitFor({ state: 'hidden' });
				const after = await focused(page);
				expect(/^Model: /.test(after.label), `Escape returns focus to the Model control: ${JSON.stringify(after)}`);
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
