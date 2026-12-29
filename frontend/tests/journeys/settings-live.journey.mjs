// Drive the real Settings surface without opening a bar, taking a screenshot
// of anyone's desktop or sending a prompt to a subscription.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, openPlace, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

await runJourney({
	name: 'settings-live',
	// Keep the Windows fixture in page.route: on loopback the service worker
	// otherwise fetches the real Linux status before the approval checks run.
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	allow: [
		...DEV_INSTANCE_NOISE,
		{ kind: 'failed_requests', status: 403, url: /\/api\/v1\/terminals$/,
			reason: 'Security looks up the terminal worker name; preview access cannot list terminals' }
	],
	cases: [{
		name: 'pin-and-decline',
		async setup(ctx) {
			const { page, status, variant } = ctx;
			const live = {
				available: true, reason: '', active: false, phase: 'off', target: '', mode: 'guide',
				message: '', revision: 0, shortcut: 'Ctrl+Alt+Space', model: 'Example', session: '', latency_ms: null
			};
			const commands = [];
			await page.route('**/api/v1/computer-use/live', async (route) => {
				if (route.request().method() === 'POST') {
					const body = route.request().postDataJSON();
					commands.push(body);
					live.revision++;
					switch (body.action) {
						case 'open':
							// A PC takes a moment to show the bar. The page must not move when it answers.
							await new Promise(resolve => setTimeout(resolve, 1000));
							Object.assign(live, { active: true, phase: 'pick', session: 'bar' });
							break;
						case 'ask': Object.assign(live, { phase: 'approval', mode: body.mode, message: 'Click Page setup?' }); break;
						case 'clear': Object.assign(live, { phase: 'ready', message: '' }); break;
						case 'close': Object.assign(live, { active: false, phase: 'off', target: '', session: '' }); break;
					}
				}
				await route.fulfill({ json: live });
			});
			await page.route(url => url.pathname === '/api/v1/computer-use/status', route => route.fulfill({ json: {
				available: true, reason: 'ok', enabled: true, active: false, display: null, display_label: null, input_mode: 'shared_desktop'
			} }));
			await gotoApp(page, status);
			await openPlace(page, 'Settings');
			ctx.fixture = { live, commands };
		},
		async act({ page, mark, fixture }) {
			const { live, commands } = fixture;
			const controls = page.locator('.settings-shell');
			const button = (name) => controls.getByRole('button', { name, exact: true });
			await mark('Find Computer use by its old name');
			await page.getByRole('combobox', { name: 'Search settings' }).fill('Control computer');
			await page.getByRole('option', { name: /Computer use/ }).click();
			await controls.locator('[data-setting-anchor="security.computerUse"]').waitFor();
			expect(await controls.getByText('Control computer', { exact: true }).count() === 0, 'one computer use row');
			expect(await button('Open Live bar').count() === 0, 'single-window controls are secondary');
			await button('About Computer use').click();
			await page.getByText(/by text or during a voice call.*starting a call does not share your desktop.*recent screen images.*Use Stop computer use at any time\. When shown, Esc stops foreground control or a Windows chat while it borrows your mouse or keyboard\./).first().waitFor();
			await page.keyboard.press('Escape');
			await mark('Show single-window controls');
			await controls.getByRole('button', { name: /Single window/ }).click();
			await mark('Open the bar');
			await button('Open Live bar').click();
			await page.getByText('Choose a window', { exact: true }).waitFor();
			const prompt = page.getByRole('textbox', { name: 'Live prompt' });
			expect(await prompt.count() === 0, 'no request before a local pin');
			await mark('Windows user pins a window');
			Object.assign(live, { phase: 'ready', target: 'Document ' + 'x'.repeat(90), session: 'pinned', revision: 2 });
			await prompt.waitFor();
			expect(await button('Guide').getAttribute('aria-pressed') === 'true', 'default is read-only');
			await mark('Ask with Assist');
			await button('Assist').click();
			await prompt.fill('Open page setup');
			await button('Send').click();
			await button('Decline').waitFor();
			expect(await button('Approve').count() === 0, 'no remote approval');
			expect(await prompt.evaluate(el => el.getBoundingClientRect().right <= innerWidth), 'prompt fits the viewport');
			await mark('Decline the proposed click');
			await button('Decline').click();
			await controls.getByText('Ready', { exact: true }).waitFor();
			await mark('Close the bar');
			await button('Close bar').click();
			await button('Open Live bar').waitFor();
			expect(commands.map(c => c.action).join() === 'open,ask,clear,close', 'only explicit requests');
			expect(commands[1].session === 'pinned' && commands[1].revision === 2 && commands[1].mode === 'assist', 'ask uses the pinned revision');
			expect(commands[2].revision === 3, 'decline addresses the pending action');
		}
	}, {
		// Results replace the section list; the one way back to the chats stays where it was.
		name: 'back-to-chats-while-searching',
		viewports: ['phone'],
		throttles: ['fast'],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await openPlace(page, 'Settings');
			await page.getByRole('navigation', { name: 'Settings', exact: true }).waitFor();
		},
		async act({ page, mark }) {
			const back = page.getByRole('button', { name: 'Back to chats', exact: true }).filter({ visible: true });
			await back.waitFor();
			const before = await back.boundingBox();
			await mark('search');
			await page.getByRole('combobox', { name: 'Search settings' }).fill('Computer use');
			await page.getByRole('option', { name: /Computer use/ }).first().waitFor();
			expect(await back.count() === 1, 'one Back to chats while searching');
			const after = await back.boundingBox();
			expect(after.x === before.x && after.y === before.y, `Back to chats stays put, was ${JSON.stringify(before)}, is ${JSON.stringify(after)}`);
			await mark('back to the chats with the search still typed');
			await back.click();
			await waitChat(page, { surface: 'new' }, { timeout: 30_000 });
		}
	}]
});
