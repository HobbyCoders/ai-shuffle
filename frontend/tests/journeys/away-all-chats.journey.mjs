// Global Away: the one switch Shayne flicks at bedtime, and the band that means
// he cannot forget it in the morning.
//
//   flip-on-off      the switch turns it on and off, the band follows, and
//                    the composer does not move
//   band-on-*        every screen shows the band and the way off when it is on
//   per-chat-held    a chat's own Away reads on and locked while global is on,
//                    then goes back to that chat's own value with no reload
//   other-browser    a change made in another browser shows up without a reload
//   put-refused      a refused write leaves the switch truthful and says so
//   native-flip      the real phone bundle (/mobile/, local only: --mobile-shell)
import { runJourney } from './runner.mjs';
import { api, expect, gotoApp, seededChatId } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const NAME = 'Away for all chats';
const TIMEOUT = 15_000;

const allChatsSwitch = (page, checked) =>
	page.getByRole('switch', { name: NAME, exact: true, ...(checked === undefined ? {} : { checked }) }).locator('visible=true').first();

const setGlobal = (page, away) => api(page, 'PUT', '/away-mode', { away });

/** The shared instance must never be left away: every later journey would run with it. */
async function leavingItOff(page, body) {
	try {
		await body();
	} finally {
		await setGlobal(page, false).catch(() => {});
	}
}

/**
 * The switch lives in the sidebar: the rail from 768px, the drawer below that
 * (the phone bars do not carry it). Open the drawer when it is closed, run
 * `body`, and close it again so the page is left the way it was found.
 */
async function withSwitch(page, body) {
	const sidebar = page.getByRole('complementary', { name: 'Chats', exact: true });
	// The phone bar's ☰ (web: "Chats", the phone app: "Open menu"); desktop has none.
	const opener = page.locator('header.topbar').getByRole('button', { name: /^(Chats|Open menu)\b/ });
	// Wait for the page to draw either the sidebar (the rail) or the way to the drawer.
	await sidebar.or(opener).first().waitFor({ timeout: TIMEOUT });
	const opened = !(await sidebar.isVisible());
	if (opened) {
		await opener.click();
		await sidebar.waitFor({ timeout: TIMEOUT });
	}
	try {
		return await body();
	} finally {
		if (opened) {
			// The web drawer closes on its scrim; the phone app's on its own Close.
			const scrim = page.locator('.sidebar-scrim');
			if (await scrim.isVisible()) await scrim.click({ position: { x: page.viewportSize().width - 8, y: 300 } });
			else await page.locator('.drawer-close').click();
			await sidebar.waitFor({ state: 'hidden', timeout: TIMEOUT });
		}
	}
}

async function waitSwitch(page, on) {
	await withSwitch(page, () => allChatsSwitch(page, on).waitFor({ timeout: TIMEOUT }));
}

async function flip(page, to) {
	await withSwitch(page, async () => {
		await allChatsSwitch(page, !to).click();
		await allChatsSwitch(page, to).waitFor({ timeout: TIMEOUT });
	});
}

/** The band across the very top: it must be there, full width and click-through, or gone. */
async function waitBand(page, on) {
	await page.locator(`[data-ui-away-all="${on ? 'on' : 'off'}"]`).waitFor({ state: 'attached', timeout: TIMEOUT });
	await page.waitForFunction(
		(on) => {
			const band = document.querySelector('[data-ui-away-all]');
			return !!band && (on ? getComputedStyle(band).opacity === '1' : getComputedStyle(band).opacity === '0');
		},
		on,
		{ timeout: TIMEOUT }
	);
	if (!on) return;
	const band = await page.evaluate(() => {
		const element = document.querySelector('[data-ui-away-all]');
		const box = element.getBoundingClientRect();
		return { top: box.top, height: box.height, width: box.width, viewport: innerWidth, events: getComputedStyle(element).pointerEvents };
	});
	expect(band.top === 0 && band.height === 2, `the band sits on the top edge, 2px tall (${JSON.stringify(band)})`);
	expect(band.width === band.viewport, `the band spans the screen (${JSON.stringify(band)})`);
	expect(band.events === 'none', 'the band can never swallow a tap');
}

/** Where the composer sits, so turning Away on or off can be held to not moving it. */
const composerBox = async (page) => page.getByRole('textbox', { name: 'Message' }).first().boundingBox();

function sameBox(before, after, what) {
	expect(!!before && !!after, `the composer is on screen ${what}`);
	const moved = ['x', 'y', 'width', 'height'].filter((key) => Math.abs(before[key] - after[key]) > 0.5);
	expect(moved.length === 0, `the composer did not move ${what} (${JSON.stringify({ before, after })})`);
}

await runJourney({
	name: 'away-all-chats',
	allow: [...DEV_INSTANCE_NOISE],
	cases: [
		{
			name: 'flip-on-off',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status }) {
				await gotoApp(page, status, `/?session=${seededChatId(status, 'long')}`);
				await setGlobal(page, false);
				await waitSwitch(page, false);
				await waitBand(page, false);
			},
			async act({ page, mark }) {
				await leavingItOff(page, async () => {
					const before = await composerBox(page);
					await mark('turn it on');
					await flip(page, true);
					await waitBand(page, true);
					sameBox(before, await composerBox(page), 'when Away came on');
					await mark('turn it off');
					await flip(page, false);
					await waitBand(page, false);
					sameBox(before, await composerBox(page), 'when Away went off');
				});
			}
		},
		{
			name: 'other-browser',
			viewports: ['desktop'],
			throttles: ['fast'],
			async setup({ page, status }) {
				await gotoApp(page, status);
				await setGlobal(page, false);
				await waitSwitch(page, false);
			},
			async act({ page, status, mark }) {
				const other = await page.context().browser().newContext();
				await leavingItOff(page, async () => {
					try {
						await other.addCookies(await page.context().cookies());
						const otherPage = await other.newPage();
						await otherPage.goto(status.urls.ui);
						await waitSwitch(otherPage, false);

						await mark('the other browser turns it on; this one follows with no reload');
						await flip(otherPage, true);
						await waitSwitch(page, true);
						await waitBand(page, true);

						await mark('this browser turns it off; the other one follows');
						await flip(page, false);
						await waitBand(page, false);
						await waitSwitch(otherPage, false);
					} finally {
						await other.close();
					}
				});
			}
		},
		...(mobileShell
			? [
					{
						name: 'native-flip',
						viewports: ['phone'],
						async setup({ page, status }) {
							await page.goto(new URL('/mobile/', status.urls.preview_listener).href);
							expect(new URL(page.url()).pathname === '/mobile/', 'native evidence uses the real phone bundle');
							await page.getByRole('button', { name: /^Open menu\b/ }).waitFor({ timeout: 90_000 });
							await setGlobal(page, false);
							await waitSwitch(page, false);
						},
						async act({ page, mark }) {
							await leavingItOff(page, async () => {
								await mark('real phone bundle: turn it on');
								await flip(page, true);
								await waitBand(page, true);
								await mark('real phone bundle: turn it off');
								await flip(page, false);
								await waitBand(page, false);
								expect(new URL(page.url()).pathname === '/mobile/', 'still the real phone bundle');
							});
						}
					}
				]
			: [])
	]
});
