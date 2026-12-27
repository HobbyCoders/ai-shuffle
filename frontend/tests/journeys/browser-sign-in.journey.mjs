// Journey: a browser signs in at the worker's remote access address with the
// account, waits, and an owner allows it (#2264). A new phone waits the same way.
//
// The dev instance has no account, tunnel or HTTPS address, and its page is
// closed to requests that came through a proxy, so the account's answers and
// the pending request are simulated in the page (`simulate`). What the worker
// does with them is covered by tests/api/test_browser_signin.py and
// tests/api/test_phone_approval.py, which drive the real routes against a
// stand-in for the account service. In the page, not page.route: see
// withoutSavedAgentPick in lib/app.mjs.
//
// Cases:
//   sign-in-and-wait   the refusal page: account page, matching code, then the
//                      app by itself once an owner allows this browser.
//   ended-after-account-page  the account answered, then the worker could not
//                      check it: says so and starts cleanly.
//   owner-allows       Settings > Devices: the request with its code, and Allow
//                      in view (not behind More) at every width, two steps.
//   owner-allows-phone the same page for a phone, with its device ID for older
//                      phone apps.
//   list-refused       a viewer who may not approve (here the preview cookie,
//                      really refused by the worker) is told so in the list.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, settleServiceWorker, waitApp } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const CODE = 'K7M-4PX';
const PHONE_ID = '30000000-0000-4000-8000-000000000001';
const ENDED = 'You signed in, but the account service stopped answering before this worker could check the account. Start again.';

/** Answers for the parts the dev instance cannot have. Off until `signedOut`/`request` is stored, so the app can settle first. */
async function simulate(page) {
	await page.addInitScript(({ code, ended, phoneId }) => {
		const mode = sessionStorage.getItem('journey-sign-in');
		if (!mode) return;
		const sim = (window.__signIn = { step: 'none', decisions: [], fail: mode === 'signedOut-fail' });
		const original = window.fetch.bind(window);
		const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
		const soon = () => new Date(Date.now() + 600_000).toISOString();
		const request = 'r'.repeat(43);
		window.open = () => ({ location: { replace() {} }, close() {} });
		// What the account page's tab sends back to its opener.
		sim.accountDone = () => window.postMessage(
			{ type: 'shuffle.browser.complete', request_id: request, completion_secret: 'p'.repeat(43) }, location.origin);
		const reply = () => ({
			none: { status: 'none' },
			signing_in: { status: 'signing_in', request_id: request, account_origin: location.origin, expires_at: soon() },
			waiting: { status: 'waiting', match_code: code, browser_name: 'Safari on iPhone', expires_at: soon() },
			signed_in: { status: 'signed_in' }
		})[sim.step];
		const phone = mode === 'request-phone';
		const device = {
			device_id: 'journey-device', hub_device_id: phone ? phoneId : 'journey-hub', paired_client_id: 'journey-client', mobile_record_id: 'journey-record',
			device_name: phone ? 'Pixel 9' : 'Safari on iPhone', platform: phone ? 'android' : 'browser', confirmation: 'pending', revoked_at: null, api_key_expires_at: soon(),
			browser_sign_in: { match_code: code, client_ip: '203.0.113.7', created_at: new Date().toISOString(), expires_at: soon() }
		};
		window.fetch = async (input, init) => {
			const path = new URL(typeof input === 'string' ? input : input.url, location.href).pathname;
			if (mode === 'request' || phone) {
				if (path === '/api/v1/mobile/hub/devices/confirmations') return json([device]);
				if (path === `/api/v1/mobile/hub/devices/${device.device_id}/confirmation`) {
					const body = JSON.parse(init.body);
					sim.decisions.push(body);
					device.confirmation = body.approved ? 'approved' : 'denied';
					return json({ confirmation: device.confirmation });
				}
				return original(input, init);
			}
			if (path === '/api/v1/auth/browser/start') {
				sim.step = 'signing_in';
				return json({ ...reply(), authorization_url: `${location.origin}/account-page` });
			}
			if (path === '/api/v1/auth/browser/poll') {
				if (JSON.parse(init.body).completion_secret) {
					if (sim.fail) {
						sim.step = 'none';
						return json({ status: 'failed', detail: ended });
					}
					sim.step = 'waiting';
				}
				return json(reply());
			}
			const response = await original(input, init);
			if (sim.step === 'signed_in' || !response.ok) return response;
			if (path === '/api/v1/auth/status') return json({ ...(await response.json()), authenticated: false, is_admin: false });
			if (path === '/api/v1/owner/status')
				return json({ ...(await response.json()), required: false, trusted_lan: false, setup_allowed: false, login_available: false, account_sign_in: true });
			return response;
		};
	}, { code: CODE, ended: ENDED, phoneId: PHONE_ID });
}

async function open(page, status, mode, path = '/') {
	await simulate(page);
	await gotoApp(page, status);
	await settleServiceWorker(page, status);
	await page.evaluate((mode) => sessionStorage.setItem('journey-sign-in', mode), mode);
	await page.goto(new URL(path, status.urls.ui).toString());
}
const signIn = (page) => page.getByRole('button', { name: 'Sign in with HobbyCoders', exact: true });
const button = (page, name) => page.getByRole('button', { name, exact: true }).filter({ visible: true });

await runJourney({
	name: 'browser-sign-in',
	allow: DEV_INSTANCE_NOISE,
	cases: [{
		name: 'sign-in-and-wait',
		throttles: ['fast'],
		async setup({ page, status }) {
			await open(page, status, 'signedOut');
			await signIn(page).waitFor();
		},
		async act({ page, mark }) {
			await mark('sign in with the account');
			await signIn(page).click();
			await page.getByRole('heading', { name: 'Sign in on the account page' }).waitFor();
			await mark('the account page reports back');
			await page.evaluate(() => window.__signIn.accountDone());
			await page.getByRole('heading', { name: 'Waiting for approval' }).waitFor();
			expect((await page.getByTestId('match-code').textContent()).trim() === CODE, 'the code to compare is shown');
			await page.waitForTimeout(3500); // One more poll: still waiting, nothing else on screen.
			expect(await page.locator('[data-ui-state="chat"]').count() === 0, 'a waiting browser sees nothing of the app');
			await mark('an owner allows it');
			await page.evaluate(() => { window.__signIn.step = 'signed_in'; });
			await waitApp(page);
			await page.waitForTimeout(1500);
		}
	}, {
		name: 'ended-after-account-page',
		throttles: ['fast'],
		async setup({ page, status }) {
			await open(page, status, 'signedOut-fail');
			await signIn(page).waitFor();
		},
		async act({ page, mark }) {
			await mark('sign in with the account');
			await signIn(page).click();
			await page.getByRole('heading', { name: 'Sign in on the account page' }).waitFor();
			await mark('the account answers, then the check fails');
			await page.evaluate(() => window.__signIn.accountDone());
			await page.getByRole('alert').filter({ hasText: ENDED }).waitFor();
			await page.waitForTimeout(7000); // Longer than a retry: the reason stays.
			expect(await page.getByRole('alert').filter({ hasText: ENDED }).isVisible(), 'the reason stays on screen');
			await mark('start again');
			await signIn(page).click();
			await page.getByRole('heading', { name: 'Sign in on the account page' }).waitFor();
			expect(await page.getByRole('alert').count() === 0, 'the old reason is gone');
		}
	}, ...[
		{ name: 'owner-allows', mode: 'request', question: 'Codes match?', shown: ['203.0.113.7'] },
		{ name: 'owner-allows-phone', mode: 'request-phone', question: 'Same on the phone?', shown: ['203.0.113.7', PHONE_ID] }
	].map(({ name, mode, question, shown }) => ({
		name,
		throttles: ['fast'],
		async setup({ page, status }) {
			await open(page, status, mode, '/?settings=devices');
			await page.getByText(`Wants to sign in, code ${CODE}`).filter({ visible: true }).first().waitFor();
			await page.waitForTimeout(1000);
		},
		async act({ page, mark }) {
			await mark('open the request');
			await page.getByText(`Wants to sign in, code ${CODE}`).filter({ visible: true }).first().click();
			await button(page, 'Allow').waitFor();
			expect(await button(page, 'Deny').count() === 1, 'Deny is in view too');
			for (const text of shown) await page.getByText(text).filter({ visible: true }).first().waitFor();
			await page.waitForTimeout(500);
			await mark('choose Allow');
			await button(page, 'Allow').click();
			await page.getByText(question).filter({ visible: true }).waitFor();
			expect(await page.evaluate(() => window.__signIn.decisions.length) === 0, 'one press decides nothing');
			await page.waitForTimeout(500);
			await mark('confirm that the codes match');
			await button(page, 'Allow').click();
			await page.getByText('Approved', { exact: true }).filter({ visible: true }).first().waitFor();
			const sent = await page.evaluate(() => window.__signIn.decisions);
			expect(sent.length === 1 && sent[0].approved === true && sent[0].mobile_record_id === 'journey-record' && sent[0].match_code === CODE,
				`one decision for the request on screen, got ${JSON.stringify(sent)}`);
			await page.waitForTimeout(1000);
		},
		async verify({ page, status }) {
			if (mode !== 'request-phone') return;
			// The narrowest phone: every character of the ID can be read.
			await page.setViewportSize({ width: 320, height: 640 });
			await page.goto(new URL('/?settings=devices', status.urls.ui).toString());
			await page.getByText(`Wants to sign in, code ${CODE}`).filter({ visible: true }).first().click();
			const id = page.getByText(PHONE_ID).filter({ visible: true }).first();
			await id.scrollIntoViewIfNeeded();
			const cut = await id.evaluate((el) => {
				const range = document.createRange();
				range.selectNodeContents(el);
				const lines = [...range.getClientRects()];
				for (let node = el; node; node = node.parentElement) {
					const box = node.getBoundingClientRect();
					if (getComputedStyle(node).overflowX !== 'visible' && lines.some((line) => line.left < box.left - 1 || line.right > box.right + 1)) return true;
				}
				return lines.some((line) => line.left < 0 || line.right > innerWidth);
			});
			expect(!cut, 'the whole device ID is readable at 320 px');
		}
	})), {
		name: 'list-refused',
		throttles: ['fast'],
		allow: [{ kind: 'failed_requests', status: 403, url: /\/mobile\/hub\/devices\/confirmations(\?|$)/,
			reason: 'the case itself: the worker refuses the approval list to the preview cookie by design' }],
		async setup({ page, status }) {
			await gotoApp(page, status);
			await settleServiceWorker(page, status);
			await page.goto(new URL('/?settings=devices', status.urls.ui).toString());
			await button(page, 'Retry requests').waitFor();
			await page.waitForTimeout(1000);
		},
		async act({ page, mark }) {
			await mark('retry');
			await button(page, 'Retry requests').click();
			await page.waitForTimeout(1500);
			expect(await page.getByRole('alert').filter({ hasText: 'This browser cannot show or answer approval requests.' })
				.filter({ visible: true }).count() === 1, 'the list says who can approve');
		}
	}]
});
