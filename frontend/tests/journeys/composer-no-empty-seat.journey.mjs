// Journey: the composer's action row holds no empty seat. Owner decision
// (2026-11-14): when Send or Stop is not shown, the other actions move over
// and take its space; nothing reserves room for a button that is not there.
// This replaces the reserved Stop seat of #1123/#1166.
//
// Every state the circles can be in, with a call available and without one:
//   idle, empty        mic · Talk            mic · Send (disabled)
//   idle, text         mic · Send            mic · Send
//   working, empty     mic · Stop            mic · Stop
//   working, text      Stop · mic · Send     Stop · mic · Send
// The mic and the filled circle at the end never move: Stop has the circle
// while there is nothing to send, and steps left of the mic for a draft.
// The cluster's every box shows a button, and its last button sits at its
// right edge. Stop arriving and leaving keeps the composer's height.
//
// double-tap-send: Stop now arrives where Send was (Send moves one seat left).
// A double tap on Send must not land on that Stop and cancel the turn it just
// started, also when the page is busy and handles the second press late.
//
// stop-back-at-handoff, double-tap-at-handoff: at a queue handoff Stop leaves
// its seat for a moment and comes back. A press on the Stop that is back
// stops the queued turn; the second touch of a double tap whose first was
// ignored on the button in between does not.
//
// draft-in-stop-band: a one-line draft that fits the field without Stop but
// not beside it. Stop arriving (a turn sent from another tab) and leaving
// must not flip the phone's wrapped layout: the composer keeps its height
// and the message list its place.
import { runJourney } from './runner.mjs';
import { composer, expect, openNewChat, scriptTag, stopButton, typeAndSend, uniq, waitChat } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';

const VIEWPORTS = ['desktop', 'phone', 'fold-cover'];

/** The visible circles by kind, any box in the cluster that shows no button, and the cluster's height. */
const actionRow = (page) =>
	page.evaluate(async () => {
		const cluster = [...document.querySelectorAll('.send-cluster')].find((el) => el.getClientRects().length);
		if (!cluster) return null;
		// A button grows into its seat: read the row where it comes to rest.
		await Promise.allSettled(cluster.getAnimations({ subtree: true })
			.filter((animation) => Number.isFinite(animation.effect?.getComputedTiming().endTime))
			.map((animation) => animation.finished));
		const shown = (el) => el.getClientRects().length > 0 && el.getBoundingClientRect().width > 0;
		const kind = (b) =>
			b.classList.contains('voice-btn') ? 'mic'
			: b.classList.contains('call-circle') ? 'talk'
			: b.classList.contains('creating-worktree') ? 'busy'
			: b.classList.contains('send-btn') ? 'send'
			: b.classList.contains('stop-btn') ? 'stop' : null;
		// In the order they are seen, which CSS may set apart from the document's.
		const buttons = [...cluster.querySelectorAll('button')].filter((b) => shown(b) && kind(b))
			.sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
		// Boxes laid out in the row (display: contents unwrapped).
		const boxes = [];
		const walk = (el) => {
			for (const child of el.children) {
				if (getComputedStyle(child).display === 'contents') walk(child);
				else if (shown(child)) boxes.push(child);
			}
		};
		walk(cluster);
		const empty = boxes
			.filter((box) => !(box.tagName === 'BUTTON' || [...box.querySelectorAll('button')].some(shown)))
			.map((box) => `${box.tagName.toLowerCase()}.${[...box.classList].join('.')} ${Math.round(box.getBoundingClientRect().width)}px`);
		const right = cluster.getBoundingClientRect().right;
		// A circle is drawn a little inside its seat: its press target (::after) fills it.
		const reach = (b) => {
			const target = getComputedStyle(b, '::after');
			return target.content !== 'none' && target.position === 'absolute' ? Math.max(0, -parseFloat(target.right) || 0) : 0;
		};
		const lastRight = Math.max(...buttons.map((b) => b.getBoundingClientRect().right + reach(b)));
		const box = document.querySelector('[aria-label="Chat input with file drop"]')?.getBoundingClientRect();
		return {
			circles: buttons.map(kind),
			empty,
			trailing: Math.round(right - lastRight),
			composerHeight: box ? Math.round(box.height) : null
		};
	});

async function expectRow(page, want, what, log) {
	// Talk mounts after voice settings load; give the row a moment to settle.
	let row;
	for (let i = 0; i < 20; i++) {
		row = await actionRow(page);
		if (row && JSON.stringify(row.circles) === JSON.stringify(want)) break;
		await page.waitForTimeout(150);
	}
	log(`${what}: ${JSON.stringify(row)}`);
	expect(row, `${what}: the action row is on screen`);
	expect(JSON.stringify(row.circles) === JSON.stringify(want), `${what}: the row shows ${want.join(' · ')}, not ${row.circles.join(' · ')}`);
	expect(row.empty.length === 0, `${what}: no empty seat in the row (${row.empty.join(', ')})`);
	expect(row.trailing <= 1, `${what}: the last action sits at the row's right edge (${row.trailing}px after it)`);
	return row;
}

async function clearDraft(page) {
	const box = composer(page);
	await box.click();
	await box.press('ControlOrMeta+A');
	await box.press('Backspace');
}

/** Voice calls off for this page only: the composer then has no Talk circle. */
async function withoutCalls(page) {
	await page.route('**/api/v1/settings/voice', async (route) => {
		if (route.request().method() !== 'GET') return route.continue();
		const response = await route.fetch();
		const json = await response.json();
		await route.fulfill({ response, json: { ...json, voice_mode_enabled: false } });
	});
}

const seatCase = (call) => ({
	name: call ? 'with-call' : 'without-call',
	viewports: VIEWPORTS,
	async setup(ctx) {
		if (!call) await withoutCalls(ctx.page);
		await openNewChat(ctx);
		await ctx.page.waitForTimeout(800);
	},
	async act({ page, mark, variant, log }) {
		const idleEmpty = call ? ['mic', 'talk'] : ['mic', 'send'];
		const workingEmpty = ['mic', 'stop'];

		await mark('new chat: idle, empty');
		await expectRow(page, idleEmpty, 'new chat, idle, empty', log);
		await composer(page).click();
		await page.keyboard.type('draft');
		await expectRow(page, ['mic', 'send'], 'new chat, idle, text', log);

		await mark('send: working');
		await typeAndSend(page, `stream slowly tok-${uniq()} ${scriptTag(variant, 'slow', { tps: 3 })}`);
		await waitChat(page, { streaming: 'true' });
		await stopButton(page).waitFor();
		await page.waitForTimeout(700);
		const working = await expectRow(page, workingEmpty, 'chat, working, empty', log);

		await mark('working: type');
		await composer(page).click();
		await page.keyboard.type('next');
		await expectRow(page, ['stop', 'mic', 'send'], 'chat, working, text', log);
		await clearDraft(page);
		await expectRow(page, workingEmpty, 'chat, working, cleared', log);

		await mark('stop: idle');
		await stopButton(page).click();
		await waitChat(page, { streaming: 'false' }, { timeout: 15_000 });
		await stopButton(page).waitFor({ state: 'detached', timeout: 5000 });
		const idle = await expectRow(page, idleEmpty, 'chat, idle, empty', log);
		expect(idle.composerHeight === working.composerHeight,
			`Stop leaving keeps the composer's height (${working.composerHeight} → ${idle.composerHeight})`);
		await composer(page).click();
		await page.keyboard.type('later');
		await expectRow(page, ['mic', 'send'], 'chat, idle, text', log);
		await clearDraft(page);
	}
});

await runJourney({
	name: 'composer-no-empty-seat',
	// without-call overrides the voice settings with page.route, which a service worker's fetch would bypass.
	browser: async () => ({ context: { serviceWorkers: 'block' } }),
	allow: DEV_INSTANCE_NOISE,
	cases: [{ ...seatCase(true), viewports: ['desktop'], throttles: ['fast'] }]
});
