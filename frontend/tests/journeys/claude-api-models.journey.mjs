// Real settings flow against the dev instance's paged Anthropic Models API:
// curation checkboxes, filter box, non-looping refresh on the active key,
// persistence across Settings reopen, real Chat model picker visibility,
// and long-name wrapping.
import { runJourney } from './runner.mjs';
import { expect, gotoApp, isPhone, openPopup, showSidebar, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const DEV_CLAUDE_API_MODELS = [
	{ id: 'claude-sonnet-dev-api', label: 'Claude Sonnet (dev API)' },
	{ id: 'claude-haiku-dev-api', label: 'Claude Haiku (dev API)' }
];

async function activateAnthropicApiKey(status) {
	const localPort = status?.app?.local_port;
	if (!localPort) throw new Error('devloop status missing app.local_port');
	const origin = `http://127.0.0.1:${localPort}`;
	const headers = { Origin: origin, 'Sec-Fetch-Site': 'same-origin' };
	const listRes = await fetch(`${origin}/api/v1/settings/claude-auth/accounts`, { headers });
	if (!listRes.ok) throw new Error(`list accounts failed: ${listRes.status}`);
	const { accounts } = await listRes.json();
	const key = accounts?.api_key?.[0];
	if (!key?.id) throw new Error('devloop has no seeded Anthropic API key');
	if (!key.active) {
		const actRes = await fetch(
			`${origin}/api/v1/settings/claude-auth/accounts/api_key/${encodeURIComponent(key.id)}/activate`,
			{ method: 'POST', headers }
		);
		if (!actRes.ok) throw new Error(`activate API key failed: ${actRes.status}`);
	}
	// If a prior interrupted run left curation narrowed, restore both dev models
	// without warming a cold catalog cache (GET /api/v1/models only reads cached state).
	const regRes = await fetch(`${origin}/api/v1/models`, { headers });
	if (regRes.ok) {
		const reg = await regRes.json();
		const claudeApiRow = (reg.providers ?? []).find((p) => p.id === 'claude-api');
		const apiModels = claudeApiRow?.models ?? [];
		const hasSonnet = apiModels.some((m) => m.id === 'claude-sonnet-dev-api');
		const hasHaiku = apiModels.some((m) => m.id === 'claude-haiku-dev-api');
		if (hasSonnet && !hasHaiku) {
			const putRes = await fetch(`${origin}/api/v1/models/claude/api-key/${encodeURIComponent(key.id)}/models`, {
				method: 'PUT',
				headers: { ...headers, 'Content-Type': 'application/json' },
				body: JSON.stringify({ models: DEV_CLAUDE_API_MODELS })
			});
			if (!putRes.ok) throw new Error(`restore Claude API curation in setup failed: ${putRes.status}`);
		}
	}
	return key.id;
}

async function curateAnthropicApiKey(status, keyId, models) {
	const localPort = status?.app?.local_port;
	if (!localPort || !keyId) return;
	const origin = `http://127.0.0.1:${localPort}`;
	const putRes = await fetch(`${origin}/api/v1/models/claude/api-key/${encodeURIComponent(keyId)}/models`, {
		method: 'PUT',
		headers: { Origin: origin, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json' },
		body: JSON.stringify({ models })
	});
	if (!putRes.ok) throw new Error(`saving Claude API curation failed: ${putRes.status}`);
}

async function resetAnthropicApiKeyCuration(status, keyId) {
	await curateAnthropicApiKey(status, keyId, DEV_CLAUDE_API_MODELS);
}

// A real API id with documented effort levels (all five, default medium); the
// dev catalog's own ids have none.
const EFFORT_MODEL = { id: 'claude-opus-5-5', label: 'Claude Opus 5.5 (effort journey)' };

async function closeModelPicker(page, picker) {
	// First Escape clears a non-empty search box; second Escape closes the dialog.
	await page.keyboard.press('Escape');
	if (await picker.isVisible()) await page.keyboard.press('Escape');
	await picker.waitFor({ state: 'hidden', timeout: 5_000 });
}

// `mark` (recorded steps): each move is its own step. Settings reopens on the
// key it left open, Providers clicked again closes it onto the list, and the
// address names each of those pages in turn.
async function openAnthropicApiKey(page, variant, mark = async () => {}) {
	if (isPhone(variant)) await showSidebar(page);
	await page.getByRole('navigation', { name: 'Workspace', exact: true }).getByRole('button', { name: 'Settings', exact: true }).click();
	await mark('open the Providers list');
	await page.getByRole('navigation', { name: 'Settings', exact: true }).getByRole('button', { name: 'Providers', exact: true }).click();
	await mark('open the Claude provider');
	await page.locator('[data-settings-item="provider:claude"]:visible').first().click();
	await mark('open the Anthropic API key');
	await page.getByRole('button', { name: 'Open Anthropic API key', exact: true }).click();
}

async function openChatModelPicker(page, variant) {
	if (isPhone(variant)) {
		// Walk the stacked Settings pages back to its index, judged by the
		// address (`?settings=` with no page once there), not by what happens
		// to be visible mid-slide: on a slow phone the index's "Back to chats"
		// is not visible yet when the last Back lands, and the old loop then
		// clicked it too, leaving Settings before the click below. Each Back
		// waits for its address before the next.
		const openPage = () => new URL(page.url()).searchParams.get('settings');
		for (let i = 0; i < 4 && openPage(); i++) {
			const before = page.url();
			await page.getByRole('button', { name: /^Back to (?!chats$)/ }).filter({ visible: true }).first().click();
			await page.waitForURL((url) => url.href !== before, { timeout: 5_000 });
		}
	}
	await page.getByRole('button', { name: 'Back to chats', exact: true }).click();
	await waitChat(page, { surface: 'new' }, { timeout: 30_000 });
	const picker = page.getByRole('dialog', { name: 'Choose model' });
	await openPopup(page.getByRole('button', { name: /^Model:/ }).first(), picker);
	return picker;
}

await runJourney({
	name: 'claude-api-models',
	// The built app’s service worker handles GETs before Playwright can inject the rejected refresh.
	// Keep interception in this journey only; the successful requests still reach the app.
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	// Keep desktop/phone refresh-loop and SSE race checks at 4x CPU; duplicate fast variants cost hosted retry headroom.
	throttles: ['slow'],
	allow: [...DEV_INSTANCE_NOISE, {
		kind: 'failed_requests', status: 502, url: /\/models\/claude\/api-key\/[^/?]+/,
		reason: 'the journey injects one rejected-key response; it asserts the error and then retries against the real dev endpoint'
	}],
	cases: [{
		name: 'saved-key-catalog',
		async setup({ page, status, variant }) {
			status._claudeApiKeyId = await activateAnthropicApiKey(status);
			await gotoApp(page, status);
			await openAnthropicApiKey(page, variant);
		},
		async act({ page, status, mark, variant }) {
			let apiGetCount = 0;
			const onRequest = (req) => {
				if (req.method() === 'GET' && req.url().includes('/api/v1/models/claude/api-key/')) apiGetCount += 1;
			};
			page.on('request', onRequest);
			try {
				await mark('open the active saved key’s Models tab');
				await page.getByRole('tab', { name: 'Models', exact: true }).click();
				await page.getByText('claude-sonnet-dev-api', { exact: true }).waitFor({ timeout: 10_000 });
				await page.getByText('claude-haiku-dev-api', { exact: true }).waitFor({ timeout: 10_000 });
				const panel = page.getByRole('tabpanel', { name: 'Models' });
				const list = panel.getByTestId('claude-api-models');
				const rows = list.locator('.pv-mrow');
				expect(await rows.count() === 2, 'both paged API results must render as curated rows');
				const checkboxes = list.getByRole('checkbox');
				expect(await checkboxes.count() === 2, 'each Claude API model row must have a checkbox');
				expect(await rows.filter({ has: page.locator('[data-provider-logo="claude"]:visible') }).count() === 2,
					'every Claude API model row shows the Claude glyph');

				// Cold-cache mount must settle quickly with no refresh loop over 2.5s
				// (allow at most 1 background sync_reconcile tick; a loop fires dozens of GETs).
				await page.waitForTimeout(500);
				const settledGets = apiGetCount;
				expect(settledGets <= 2, `expected at most initial GET + 1 cached settings echo (saw ${settledGets})`);
				await page.waitForTimeout(2_000);
				expect(apiGetCount <= settledGets + 1 && apiGetCount <= 3,
					`expected catalog fetches to stay settled while idle (saw ${settledGets} -> ${apiGetCount})`);

				await mark('filter models and clear empty match');
				const filterInput = panel.getByRole('searchbox', { name: 'Filter models', exact: true });
				await filterInput.fill('haiku');
				expect(await rows.count() === 1, 'filter narrows the model list');
				await filterInput.fill('no-such-model');
				await panel.getByRole('button', { name: 'Clear', exact: true }).click();
				expect(await rows.count() === 2, 'Clear restores all model rows');

				await mark('uncheck a model and verify picker + persistence across reopen');
				const saveUncheck = page.waitForResponse((res) =>
					res.request().method() === 'PUT' && res.url().includes('/api/v1/models/claude/api-key/') && res.url().endsWith('/models'));
				await checkboxes.nth(1).click();
				expect((await saveUncheck).ok(), 'saving unchecked Claude API curation must succeed');
				expect(!(await checkboxes.nth(1).isChecked()), 'unchecked model stays unchecked');
				await panel.getByText('1 of 2', { exact: true }).waitFor({ timeout: 5_000 });

				// Verify in the real Chat model picker that Haiku (dev API) is hidden while Sonnet (dev API) stays offered.
				await mark('verify Chat model picker hides unchecked model');
				const pickerHidden = await openChatModelPicker(page, variant);
				const searchHidden = pickerHidden.getByRole('textbox', { name: 'Search models' });
				await searchHidden.fill('dev API');
				await pickerHidden.getByRole('option', { name: /Claude Sonnet \(dev API\)/ }).first().waitFor({ timeout: 5_000 });
				expect(await pickerHidden.getByRole('option', { name: /Claude Haiku \(dev API\)/ }).count() === 0,
					'unchecked Claude API model must be hidden in the Chat model picker');
				await closeModelPicker(page, pickerHidden);

				// Reopen Settings and confirm the unchecked state persisted.
				await mark('reopen Settings and confirm unchecked persistence');
				await openAnthropicApiKey(page, variant, mark);
				await mark('confirm unchecked persistence on the Models tab');
				await page.getByRole('tab', { name: 'Models', exact: true }).click();
				const reopenedPanel = page.getByRole('tabpanel', { name: 'Models' });
				const reopenedList = reopenedPanel.getByTestId('claude-api-models');
				await reopenedPanel.getByText('1 of 2', { exact: true }).waitFor({ timeout: 10_000 });
				const reopenedCheckboxes = reopenedList.getByRole('checkbox');
				expect(await reopenedCheckboxes.nth(0).isChecked(), 'checked model stays checked after reopening Settings');
				expect(!(await reopenedCheckboxes.nth(1).isChecked()), 'unchecked model stays unchecked after reopening Settings');

				await mark('re-check the model');
				const saveRecheck = page.waitForResponse((res) =>
					res.request().method() === 'PUT' && res.url().includes('/api/v1/models/claude/api-key/') && res.url().endsWith('/models'));
				await reopenedCheckboxes.nth(1).click();
				expect((await saveRecheck).ok(), 're-enabling Claude API model must succeed');
				expect(await reopenedCheckboxes.nth(1).isChecked(), 're-checked model is checked again');
				await reopenedPanel.getByText('2 of 2', { exact: true }).waitFor({ timeout: 5_000 });

				await mark('confirm re-checked model returns to Chat picker');
				const pickerRestored = await openChatModelPicker(page, variant);
				await pickerRestored.getByRole('textbox', { name: 'Search models' }).fill('dev API');
				await pickerRestored.getByRole('option', { name: /Claude Haiku \(dev API\)/ }).first().waitFor({ timeout: 5_000 });
				await closeModelPicker(page, pickerRestored);

				// Return to the Models tab for refresh / rejection / wrapping checks.
				await mark('return to Models tab for refresh checks');
				await openAnthropicApiKey(page, variant, mark);
				await page.getByRole('tab', { name: 'Models', exact: true }).click();
				const finalPanel = page.getByRole('tabpanel', { name: 'Models' });
				const finalList = finalPanel.getByTestId('claude-api-models');
				await finalPanel.getByText('claude-haiku-dev-api', { exact: true }).waitFor({ timeout: 10_000 });

				await mark('refresh the model list');
				const timeEl = finalPanel.locator('time').first();
				const beforeRefreshTs = await timeEl.getAttribute('datetime');
				expect(Boolean(beforeRefreshTs), 'Models tab must show a Last refreshed timestamp before manual refresh');
				const refresh = finalPanel.getByRole('button', { name: 'Refresh model list', exact: true });
				const getsBeforeManualRefresh = apiGetCount;
				const refreshResp = page.waitForResponse((res) =>
					res.request().method() === 'GET' && res.url().includes('/api/v1/models/claude/api-key/') && res.url().includes('refresh=true'));
				await refresh.click();
				const refreshRes = await refreshResp;
				if (!refreshRes.ok()) throw new Error('Refreshing the Anthropic model list failed');
				const expectedTs = (await refreshRes.json())?.fetched_at;
				expect(Boolean(expectedTs) && expectedTs !== beforeRefreshTs,
					`manual refresh must advance fetched_at (${beforeRefreshTs} -> ${expectedTs})`);
				await finalPanel.locator(`time[datetime="${expectedTs}"]`).waitFor({ timeout: 10_000 });
				// Confirm manual refresh updating fetched_at does not trigger a refresh loop.
				await page.waitForTimeout(1_000);
				expect(apiGetCount - getsBeforeManualRefresh <= 3,
					`manual refresh must settle without looping (saw ${apiGetCount - getsBeforeManualRefresh} GETs)`);

				const rejection = 'Anthropic did not accept this API key for listing models.';
				await page.route('**/api/v1/models/claude/api-key/*', (route) => route.fulfill({
					status: 502, json: { detail: rejection }
				}), { times: 1 });
				await mark('refresh after Anthropic rejects the key');
				await refresh.click();
				await page.getByRole('alert').filter({ hasText: rejection }).waitFor({ timeout: 10_000 });
				// Saved curation remains visible and checked on failed refresh so nothing is wiped.
				expect(await page.getByText('claude-haiku-dev-api', { exact: true }).isVisible(),
					'saved curation must remain visible when a refresh fails');

				await mark('retry after the rejected refresh');
				const retryResp = page.waitForResponse((res) =>
					res.request().method() === 'GET' && res.url().includes('/api/v1/models/claude/api-key/') && res.url().includes('refresh=true'));
				await refresh.click();
				expect((await retryResp).ok(), 'retry after mocked 502 must succeed against real dev endpoint');
				await page.getByRole('alert').filter({ hasText: rejection }).waitFor({ state: 'detached', timeout: 10_000 });
				await page.getByText('claude-haiku-dev-api', { exact: true }).waitFor({ timeout: 10_000 });

				const longModel = { id: `claude-${'long-id-'.repeat(30)}dev`, label: `Claude ${'LongDisplayName'.repeat(16)}` };
				const longModelHandler = (route) => route.fulfill({
					json: { models: [longModel], curated: null, fetched_at: '2026-11-20T00:00:00Z' }
				});
				await page.route('**/api/v1/models/claude/api-key/*', longModelHandler);
				try {
					await mark('refresh with a long id and display name');
					await refresh.click();
					await page.getByText(longModel.id, { exact: true }).waitFor({ timeout: 10_000 });
					await page.getByText(longModel.label, { exact: true }).waitFor({ timeout: 10_000 });
					expect(await finalList.evaluate((el) => el.clientWidth >= el.scrollWidth &&
						[...el.querySelectorAll('.id, .lbl')].every((cell) => cell.clientWidth >= cell.scrollWidth)),
						'long ids and display names must wrap inside the model list without clipping');
				} finally {
					await page.unroute('**/api/v1/models/claude/api-key/*', longModelHandler);
				}
			} finally {
				page.off('request', onRequest);
				await resetAnthropicApiKeyCuration(status, status._claudeApiKeyId);
			}
		}
	}, {
		name: 'saved-key-effort-levels',
		async setup({ page, status, deferCleanup }) {
			const keyId = await activateAnthropicApiKey(status);
			status._claudeApiKeyId = keyId;
			// Registered before the PUT so a failed gotoApp or recorder start still
			// restores the two-model curation saved-key-catalog expects.
			deferCleanup(() => resetAnthropicApiKeyCuration(status, keyId));
			await curateAnthropicApiKey(status, keyId, [...DEV_CLAUDE_API_MODELS, EFFORT_MODEL]);
			await gotoApp(page, status);
		},
		async act({ page, mark, log }) {
			await mark('pick a Claude API model that has documented effort levels');
			await page.keyboard.press('Control+n');
			await waitChat(page, { surface: 'new' }, { timeout: 30_000 });
			const picker = page.getByRole('dialog', { name: 'Choose model' });
			await openPopup(page.getByRole('button', { name: /^Model:/ }).filter({ visible: true }).first(), picker);
			await picker.getByRole('textbox', { name: 'Search models' }).fill('effort journey');
			await picker.getByRole('option', { name: /Claude Opus 5\.5 \(effort journey\)/ }).first().click();

			await mark('open the effort control');
			await page.getByRole('button', { name: /^(Effort: |All chat controls)/ }).filter({ visible: true }).first()
				.click({ timeout: 8_000 });
			// Desktop shows a slider, the phone sheet a row of radios.
			const slider = page.getByRole('slider', { name: 'Reasoning effort', exact: true }).filter({ visible: true });
			const radios = page.getByRole('radiogroup', { name: 'Reasoning effort', exact: true }).filter({ visible: true })
				.getByRole('radio');
			await slider.or(radios.first()).first().waitFor({ timeout: 8_000 });
			if (await slider.count()) {
				const max = await slider.getAttribute('max');
				const shown = await slider.getAttribute('aria-valuetext');
				log(`effort slider max=${max} value=${shown}`);
				expect(max === '4', `Opus 5.5 on the API key offers five effort levels (slider max ${max})`);
				expect(shown === 'Auto (Medium)', `the model default is Medium (shown ${shown})`);
			} else {
				const labels = await radios.allTextContents();
				log(`effort radios ${JSON.stringify(labels)}`);
				expect(JSON.stringify(labels.map((l) => l.trim())) === JSON.stringify(['Low', 'Medium', 'High', 'XHigh', 'Max']),
					`Opus 5.5 on the API key offers the five documented levels (saw ${labels})`);
				const medium = radios.filter({ hasText: /^\s*Medium\s*$/ });
				expect(Boolean(await medium.getAttribute('aria-describedby')), 'Medium is marked as the model default');
			}
			await page.keyboard.press('Escape');
		}
	}]
});
