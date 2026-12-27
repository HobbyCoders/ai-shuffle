// Real picker DOM with a controlled registry; no provider credentials or calls.
import { runJourney } from './runner.mjs';
import { composer, composerPanel, expect, gotoApp, openChatSetup, openPopup, showSidebar, startPhoneChat, toolButton } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const opusProviders = [['Antigravity', 'antigravity'], ['Claude', 'claude'], ['Private Gateway', 'custom']];
const longModel = 'Opus ' + 'long-horizontal-model-name-'.repeat(10);
const picker = (page) => page.locator('[data-model-picker-panel]').filter({ visible: true });

// Type the query key by key, as a person does. The rows re-flow as the list
// filters; the browser excuses that shift only within 500ms of a real key
// press or click. fill() sends no key events, so with fill() the excuse came
// from the click that opened the picker and ran out on a slow runner.
async function typeSearch(page, query) {
	const box = picker(page).getByRole('textbox', { name: 'Search models' });
	await box.fill('');
	await box.pressSequentially(query);
}

async function load({ page, status }, native = false) {
	await page.route('**/api/v1/models', async (route) => {
		const response = await route.fetch();
		const data = await response.json();
		await route.fulfill({ response, json: {
			...data,
			models: data.models.map((model) => model.value === 'opus' ? { ...model, label: 'Opus' } : model),
			claude: { auth_kind: 'subscription', plan_type: 'pro' },
			providers: [
				{ id: 'artwork-ag', name: 'Antigravity', provider_type: 'antigravity', auth_kind: 'subscription', usable: true, models: [{ id: 'claude-opus', label: 'Opus' }] },
				{ id: 'artwork-custom', name: 'Private Gateway', provider_type: 'custom', auth_kind: 'api', models: [{ id: 'claude-opus', label: 'Opus' }, { id: 'long', label: longModel }] },
				{ id: 'artwork-backup', name: 'Backup Gateway', provider_type: 'custom', auth_kind: 'api', models: [{ id: 'long', label: longModel }] }
			]
		} });
	});
	if (native) {
		await page.goto(new URL('/mobile/', status.urls.preview_listener).href);
		expect(new URL(page.url()).pathname === '/mobile/', 'native evidence uses the real phone bundle');
		await startPhoneChat(page);
	} else await gotoApp(page, status);
}

async function checkRows(page, providers = opusProviders) {
	for (const [provider, glyph] of providers) {
		const row = picker(page).getByRole('option', { name: 'Opus', exact: true })
			.filter({ has: page.locator('.model-provider').filter({ hasText: new RegExp(provider, 'i') }) });
		expect(await row.count() === 1, `Opus through ${provider} must be named on its own row`);
		const described = await row.evaluate((el) => el.querySelector('.model-provider')?.id === el.getAttribute('aria-describedby'));
		expect(described, `${provider} is exposed as the row's accessible description`);
		const art = row.locator(`[data-provider-logo="${glyph}"]`);
		// A phone's rows are one name each: the heading above says whose model it is.
		if (page.viewportSize().width < 768 && !(await art.isVisible())) {
			const heading = await row.evaluate((el) => el.closest('[role="group"]')?.querySelector('[data-provider-heading]')?.textContent ?? '');
			expect(new RegExp(provider, 'i').test(heading), `the heading above Opus names ${provider}`);
			continue;
		}
		expect(await art.isVisible(), `${provider} row renders ${glyph} artwork`);
		const isMonochromeSvg = await art.evaluate((el) => {
			if (!(el instanceof SVGSVGElement) || el.getAttribute('fill') !== 'currentColor') return false;
			const paths = [...el.querySelectorAll('path[d]')];
			return paths.length > 0 && paths.every((p) => p.getTotalLength() > 0);
		});
		expect(isMonochromeSvg, `${provider} row renders monochrome currentColor SVG artwork`);
	}
}

function composerCase(native = false) {
	return {
		name: native ? 'native-duplicate-models' : 'duplicate-models',
		...(native ? { viewports: ['phone'] } : {}),
		setup: (ctx) => load(ctx, native),
		async act({ page, mark, log }) {
			await mark('open the composer model picker');
			// A popover at desktop width; on a phone a new chat's Model is in the panel.
			if (!(await picker(page).isVisible())) {
				await openChatSetup(page);
				await openPopup(page.getByRole('button', { name: /^Model: / }).filter({ visible: true }).first(), picker(page));
			}
			await checkRows(page);
			await mark('search for the same model on different providers');
			await typeSearch(page, 'opus');
			await checkRows(page);
			log('Grouped and searched Opus rows name the serving provider; Antigravity, Claude, and custom monochrome vector marks visible.');
		}
	};
}

/** What the phone's Model sheet looks like: who has focus, and where things stand. */
const sheetLook = (page) => page.evaluate(() => {
	const sheet = document.querySelector('.mcp.shown');
	const box = (el) => el?.getBoundingClientRect();
	const words = (el) => {
		const range = document.createRange();
		range.selectNodeContents(el);
		return range.getBoundingClientRect();
	};
	const active = document.activeElement;
	const ring = active.matches(':focus-visible') ? getComputedStyle(active) : null;
	const body = box(sheet.querySelector('.mcp-page.active .mcp-scroll'));
	const search = box(sheet.querySelector('.mpp-search'));
	const chosen = box(sheet.querySelector('.mpp-row[aria-selected="true"]'));
	const card = sheet.querySelector('[data-context-choice][aria-checked="true"]');
	const check = box(card?.querySelector('.mpp-context-check'));
	const summary = sheet.querySelector('[data-context-summary] p');
	return {
		focus: active === sheet ? 'sheet' : active.getAttribute('aria-label') ?? active.tagName,
		ring: ring && ring.outlineStyle !== 'none' ? parseFloat(ring.outlineOffset) + parseFloat(ring.outlineWidth) : null,
		chosenInView: !!chosen && chosen.top >= search.bottom - 1 && chosen.bottom <= body.bottom + 1,
		edge: words(sheet.querySelector('.mpp-jump')).right,
		rows: [...sheet.querySelectorAll('.mpp-row')].map((row) => {
			const star = row.querySelector('.mpp-fav');
			return { h: box(row).height, words: words(row.querySelector('.model-name')).right, star: box(star).left,
				w: Math.min(box(star).width, box(star).height), glyph: box(star.querySelector('svg')).right };
		}),
		card: card && {
			right: box(card).right, words: words(card.querySelector('.mpp-context-caption')).right,
			checkIn: check.left > box(card).left && check.right < box(card).right && check.top > box(card).top,
			clear: [...card.querySelectorAll('.mpp-context-value, .mpp-context-caption')].map(words)
				.every((text) => text.right <= check.left || text.top >= check.bottom - 1)
		},
		summary: summary && { text: summary.textContent.trim(), lines: Math.round(box(summary).height / parseFloat(getComputedStyle(summary).lineHeight)) }
	};
});

function phoneSheetCase(native = false) {
	return {
		name: native ? 'native-phone-model-sheet' : 'phone-model-sheet',
		viewports: ['phone', 'fold-cover'],
		throttles: ['fast'],
		setup: (ctx) => load(ctx, native),
		async act({ page, mark, log }) {
			// A new chat has its model in the panel, which stays open under the sheet.
			const model = composerPanel(page).locator('[data-setting="model"]');
			const open = async () => {
				if (!(await model.isVisible())) await toolButton(page).tap();
				await model.tap();
				await page.locator('.mcp.shown').waitFor();
				await page.waitForTimeout(500);
			};
			await mark('open the sheet with a finger while the message has the keyboard');
			await composer(page).tap();
			await page.keyboard.type('hello');
			await open();
			let look = await sheetLook(page);
			expect(look.focus === 'sheet' && look.ring === null, `a finger gets no focus ring (${look.focus}, ${look.ring})`);
			await page.keyboard.press('Tab');
			look = await sheetLook(page);
			expect(look.focus === 'Close' && look.ring !== null && look.ring <= 0, `Tab rings Close inside its own edge (${look.focus}, ${look.ring})`);
			await mark('choose the last provider\'s model and open the sheet again');
			await picker(page).locator('.mpp-row[data-value="opus"]').tap();
			await page.locator('.mcp.shown').waitFor({ state: 'hidden' });
			await open();
			look = await sheetLook(page);
			expect(look.chosenInView, 'the sheet opens with the model in use in view');
			for (const row of look.rows) {
				expect(row.h >= 44 && row.w >= 44, `a row and its star are 44px to tap (${row.h}, ${row.w})`);
				expect(row.words <= row.star, `a model name never reaches its star (${row.words} > ${row.star})`);
				expect(Math.abs(row.glyph - look.edge) <= 2, `the stars end where "Context limit" ends (${row.glyph}, ${look.edge})`);
			}
			await mark('search from the middle of the list');
			await typeSearch(page, 'long');
			await page.waitForTimeout(300);
			const found = await page.evaluate(() => {
				const box = (selector) => document.querySelector(`.mcp.shown ${selector}`).getBoundingClientRect();
				const [row, search, body] = [box('.mpp-row.highlighted'), box('.mpp-search'), box('.mcp-page.active .mcp-scroll')];
				return { top: row.top - search.bottom, bottom: body.bottom - row.bottom, tall: row.height > body.bottom - search.bottom };
			});
			expect(found.top >= -1 && (found.tall || found.bottom >= -1), `the row Enter will choose is in view, under the search row (${JSON.stringify(found)})`);
			await picker(page).getByRole('textbox', { name: 'Search models' }).fill('');
			await mark('raise the context limit');
			await page.locator('[data-context-jump]').tap();
			await picker(page).locator('[data-context-choice="standard"]').tap();
			await picker(page).getByRole('button', { name: 'Adjust', exact: true }).tap();
			await picker(page).getByRole('button', { name: '400K', exact: true }).tap();
			await picker(page).getByRole('radio', { name: '400K · Standard · raised', exact: true }).waitFor();
			await page.waitForTimeout(300);
			look = await sheetLook(page);
			const checkCard = (what) => expect(look.card.checkIn && look.card.clear && look.card.words <= look.card.right, `${what}: the check is inside its card, clear of the words (${JSON.stringify(look.card)})`);
			checkCard('at this width');
			expect(look.summary.text === 'Compacts near 400K · was 200K' && look.summary.lines === 1, `one short line says it (${JSON.stringify(look.summary)})`);
			await mark('the same on a 320px phone');
			await page.setViewportSize({ width: 320, height: 740 });
			await page.waitForTimeout(300);
			look = await sheetLook(page);
			checkCard('at 320px');
			await mark('the quick sizes with 200% text');
			const sizes = await picker(page).locator('.mpp-cap-chip').evaluateAll((chips) => {
				for (const chip of chips) chip.style.fontSize = `${parseFloat(getComputedStyle(chip).fontSize) * 2}px`;
				return chips.map((chip) => {
					const range = document.createRange();
					range.selectNodeContents(chip);
					const [words, box] = [range.getBoundingClientRect(), chip.getBoundingClientRect()];
					return { text: chip.textContent.trim(), in: words.left >= box.left && words.right <= box.right && box.right <= innerWidth, height: box.height };
				});
			});
			expect(sizes.length === 4 && sizes.every((size) => size.in && size.height >= 44), `each size is whole inside its own button (${JSON.stringify(sizes)})`);
			log('Model sheet: no ring for a finger, a whole one for Tab, the model in use in view, one right edge, the check inside its card.');
		}
	};
}

async function showAutomations(page) {
	const nav = page.getByRole('navigation', { name: 'Workspace', exact: true });
	if (!await nav.isVisible()) await showSidebar(page);
	await nav.getByRole('button', { name: 'More', exact: true }).click();
	await page.getByRole('menuitem', { name: 'Automations', exact: true }).click();
}

const automation = {
	name: 'automation-reasoning-model',
	throttles: ['fast'],
	async setup(ctx) {
		await load(ctx);
		const { page } = ctx;
		await showAutomations(page);
		await page.getByRole('button', { name: 'New automation', exact: true }).first().click();
		await page.locator('#automation-model').waitFor();
	},
	async act({ page, mark, log }) {
		await mark('open the automation reasoning-model picker');
		await openPopup(page.locator('#automation-model'), picker(page));
		await typeSearch(page, 'opus');
		await checkRows(page);
		log('Automation reasoning-model search shows all three Opus provider identities without saving or running a job.');
	}
};

// All writes here are fulfilled by Playwright; no funding configuration is touched.
const voiceWrites = new WeakMap();

const automationWrites = new WeakMap();
const jobId = '11111111-2222-4333-8444-555555555555';
const imageChoice = {
	source: 'fal', account: 'fixture-fal', worker: 'fixture-worker', model: 'fal-ai/flux/dev', kind: 'image',
	options: {}, verified: true, price: { currency: 'USD', unit: 'item', amount: '0.02', total: '0.02', status: 'estimated' },
	schema: null, available: true, reason: null
};
// Phone moves the pane actions into the sticky header's overflow menu.
async function automationAction(page, name) {
	const overflow = page.locator('.detail-more:visible');
	if (await overflow.isVisible()) {
		await overflow.locator('summary').click();
		await overflow.getByRole('button', { name, exact: true }).click();
	} else {
		await page.getByRole('button', { name, exact: true }).click();
	}
}

const automationForm = {
	name: 'automation-form-selection', viewports: ['desktop'], throttles: ['fast'],
	async setup(ctx) {
		const { page } = ctx;
		const writes = {};
		automationWrites.set(page, writes);
		await page.route('**/api/v1/generation/options/image*', (route) => route.fulfill({ json: { options: [
			{ ...imageChoice, model: 'fal-ai/flux/schnell' },
			{ ...imageChoice, model: 'fal-ai/unavailable', available: false, reason: 'Unavailable in fixture' }, imageChoice
		] } }));
		await page.route('**/api/v1/generation/quote', (route) => route.fulfill({ json: { ok: true, priced: true, price: imageChoice.price, options: {} } }));
		let job = {
			id: jobId, name: 'Artwork fixture automation', description: null, model: 'opus',
			trigger_type: 'cron', trigger_config: { expression: '0 9 * * *' }, triggers: null,
			prompt: 'Fixture only', profile_id: 'dev-agent', project_id: null, output_config: {},
			is_enabled: false, status: 'idle', run_count: 0, failure_count: 0, total_cost_used: 0,
			created_at: '2025-01-01T00:00:00Z', updated_at: '2025-01-01T00:00:00Z'
		};
		await page.route('**/api/v1/automations', (route) => route.fulfill({ json: [job] }));
		await page.route(`**/api/v1/automations/${jobId}`, (route) => {
			if (route.request().method() === 'PATCH') {
				writes.automation = route.request().postDataJSON();
				job = { ...job, ...writes.automation };
			}
			return route.fulfill({ json: job });
		});
		await page.route(`**/api/v1/automations/${jobId}/runs*`, (route) => route.fulfill({ json: [] }));
		await page.route(`**/api/v1/automations/${jobId}/stats`, (route) => route.fulfill({ json: null }));
		await page.route(`**/api/v1/generation/jobs/${jobId}/choices`, (route) => route.fulfill({ json: { job_id: jobId, choices: {} } }));
		await page.route(`**/api/v1/generation/jobs/${jobId}/choices/image`, (route) => {
			writes.image = route.request().postDataJSON();
			return route.fulfill({ json: { job_id: jobId, kind: 'image', choice: writes.image } });
		});
		await load(ctx);
		await showAutomations(page);
		await page.getByText(job.name, { exact: true }).first().click();
		await automationAction(page, 'Edit');
		await page.locator('#automation-model').waitFor();
	},
	async act({ page, mark, log }) {
		await mark('choose Antigravity Opus instead of Claude Opus');
		await openPopup(page.locator('#automation-model'), picker(page));
		await checkRows(page);
		await picker(page).getByRole('option', { name: 'Opus', exact: true })
			.filter({ has: page.locator('.model-provider', { hasText: /Antigravity/i }) }).click();
		await page.getByRole('tab', { name: 'Media generation' }).click();
		await page.locator('.ajc-row[data-kind="image"]').getByRole('button', { name: 'Pin a choice' }).click();
		const trigger = page.getByRole('button', { name: 'Source and model' });
		await mark('click an unavailable option then recover with the keyboard');
		await openPopup(trigger, picker(page));
		const search = picker(page).getByRole('textbox', { name: 'Search models' });
		await search.focus(); // On touch-first viewports search does not autofocus by design.
		const unavailable = picker(page).getByRole('option', { name: /unavailable/i });
		await unavailable.scrollIntoViewIfNeeded();
		const bounds = await unavailable.boundingBox();
		await page.mouse.click(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
		expect(await search.evaluate((el) => el === document.activeElement), 'disabled row does not steal search focus');
		await search.fill('flux dev');
		await page.keyboard.press('ArrowDown');
		await page.keyboard.press('Enter');
		expect(await trigger.evaluate((el) => el === document.activeElement), 'keyboard selection returns focus');
		await mark('stage and capture the job payloads');
		await page.getByRole('button', { name: 'Pin to this job' }).click();
		await page.locator('.ajc-row[data-kind="image"]').getByRole('button', { name: 'Undo', exact: true }).waitFor();
		await Promise.all([
			page.waitForResponse((r) => r.url().endsWith(`/automations/${jobId}`) && r.request().method() === 'PATCH'),
			page.waitForResponse((r) => r.url().endsWith(`/generation/jobs/${jobId}/choices/image`) && r.request().method() === 'PUT'),
			automationAction(page, 'Save')
		]);
		const { automation, image } = automationWrites.get(page);
		expect(automation.model === 'prov:artwork-ag:claude-opus', 'the model payload retains the chosen Opus provider');
		expect(image.source === 'fal' && image.account === imageChoice.account && image.worker === imageChoice.worker && image.model === imageChoice.model,
			'the staged media selection retains its exact provider/account/worker/model');
		log('Intercepted, not sent: automation PATCH used Antigravity Opus, and the image PUT used the keyboard-selected fixture route. No real job changed or ran.');
	}
};

await runJourney({
	name: 'model-picker-provider-artwork',
	// On CI's loopback origin the service worker can handle GETs before page.route.
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	allow: DEV_INSTANCE_NOISE,
	cases: [automationForm, phoneSheetCase(), ...(process.argv.includes('--mobile-shell') ? [composerCase(true), phoneSheetCase(true)] : [])]
});
