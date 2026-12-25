// Journey: rewinding a message in a Dev (Claude Code) chat with no project,
// recorded through the rewind itself. The transcript goes straight from before
// to after: the removed rows leave once, the rest stay on screen, nothing
// reloads and the removed words come back to the composer. The chat then takes
// the next message. (`claude-rewind-cwd` judges what the CLI resumes afterwards;
// this one judges what the screen does during the rewind.)
//
// Hosted journeys build only the shared desktop UI and run it at desktop and
// phone widths. `--mobile-shell` opens the phone variants in the separately
// built production /mobile/ shell (npm run build, app.preview stamp,
// devloop up --no-vite).

import { join } from 'node:path';
import { runJourney } from './runner.mjs';
import {
	api,
	chatIdByToken,
	chatState,
	composer,
	countText,
	expect,
	gotoApp,
	pick,
	scriptTag,
	startPhoneChat,
	typeAndSend,
	uniq,
	waitChat,
	waitTurnSettled,
	withChatSetup
} from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { frames, markTime, spans } from './lib/timeline.mjs';

const mobileShell = process.argv.includes('--mobile-shell');
const REWIND = 'rewind';
const NEXT = 'send after rewind';

async function startClaudeChat({ page, status, variant }) {
	expect(status.seed?.claude_cli?.agent_id, 'fake Claude Code is seeded');
	if (mobileShell && variant.viewport === 'phone') {
		await page.goto(new URL('/mobile/', status.urls.ui).toString());
		expect(new URL(page.url()).pathname === '/mobile/', 'the opt-in case must exercise the real mobile shell');
		await startPhoneChat(page);
	} else {
		await gotoApp(page, status);
	}
	await waitChat(page, { surface: 'new' });
	const hero = page.getByRole('region', { name: 'New chat' });
	const menu = page.getByRole('menu', { name: 'Agent selection' });
	await pick(
		hero.getByRole('button', { name: /^Agent:/ }),
		menu,
		menu.getByRole('button', { name: 'Dev (Claude Code)', exact: true }),
		hero.getByRole('button', { name: 'Agent: Dev (Claude Code)' })
	);
	await withChatSetup(page, async () => {
		expect(await hero.getByRole('button', { name: /^No project/ }).isVisible(), 'fresh chat has no project');
	});
}

/**
 * `rewind` is a long reply of fixed length and `rewind-short` a short one.
 * `expectShift` budgets the move a rewind makes for that turn height, and
 * `default` lists every scenario, so its height follows whatever scenarios exist.
 */
async function sendTurn(page, variant, words, messagesAtLeast, scenario = 'rewind') {
	await typeAndSend(page, `${words} ${scriptTag(variant, scenario)}`);
	await waitTurnSettled(page, { messagesAtLeast, text: `You said: “${words}` });
}

async function stageTwoTurns(ctx, scenario = 'rewind') {
	await startClaudeChat(ctx);
	const retained = `retained-${uniq()}`;
	const removed = `removed-${uniq()}`;
	await sendTurn(ctx.page, ctx.variant, retained, 2, scenario);
	await sendTurn(ctx.page, ctx.variant, removed, 4, scenario);
	ctx.state = { retained, removed };
}

/**
 * The browser excuses a layout shift for 500ms after input, so a quick server
 * hides the move a rewind makes from the recording and a slower one (any phone
 * on a slow connection) shows it. Hold every rewind past that grace: the move is
 * then measured on every run, not only when the machine happens to be slow.
 */
const PAST_INPUT_GRACE_MS = 700;

/**
 * The rows a rewind removes leave when the server answers, which is not input on
 * this page by then: the rows that stay close up and the composer refills. It
 * happens once, in the rewind's own step, and a wipe on the way fails it.
 */
const rowsLeave = (from, to) => [
	{
		step: REWIND,
		messages: [from, to],
		maxValue: 0.12,
		reason: 'the rows the owner asked to remove leave when the server answers: what stays closes up once'
	}
];

/** Rewind one user message (default the last) from its own row; answers once the server has. */
async function rewindUserMessage(page, nth = -1, keepViewport = false) {
	await page.route(
		'**/rewind/execute/**',
		async (route) => {
			await new Promise((resolve) => setTimeout(resolve, PAST_INPUT_GRACE_MS));
			await route.fallback();
		},
		{ times: 1 }
	);
	// Keyboard: the hover-only action row disappears as a pointer crosses the bubble.
	const trigger = page.getByTitle('Rewind to before this message', { exact: true }).nth(nth);
	if (keepViewport) {
		expect(await trigger.evaluate((el) => {
			const box = el.getBoundingClientRect();
			const view = el.closest('[role="log"]').getBoundingClientRect();
			if (box.bottom <= view.top || box.top >= view.bottom) return false;
			el.focus({ preventScroll: true });
			return document.activeElement === el;
		}), 'the rewind action is already reachable in the reader’s viewport');
	} else {
		await trigger.focus();
	}
	await page.keyboard.press('Enter');
	const answered = page.waitForResponse(
		(r) => r.url().includes('/rewind/execute/') && r.request().method() === 'POST'
	);
	await page.getByRole('dialog').getByRole('button', { name: 'Rewind', exact: true }).click();
	const result = await (await answered).json();
	expect(result.success && result.chat_rewound, `rewind succeeded: ${JSON.stringify(result)}`);
	await page.getByRole('dialog').waitFor({ state: 'hidden' });
}

/** What the rewind left on screen, and that the chat still answers. */
async function expectRewound(page, variant, { removed, retained, messages }) {
	await waitChat(page, { messages: String(messages), loading: 'false', streaming: 'false' }, { timeout: 15_000 });
	await page.waitForTimeout(1500);
	const state = await chatState(page);
	expect(state.messages === String(messages), `still ${messages} messages 1.5s later, not ${state.messages}`);
	expect((await composer(page).innerText()).includes(removed), 'the removed words came back to the composer');
	expect((await countText(page, `You said: “${removed}`)) === 0, 'the removed reply left the transcript');
	if (retained) expect((await countText(page, `You said: “${retained}`)) === 1, 'the earlier reply stayed');
}

/**
 * Over every painted frame from the rewind until the next send: no reload
 * (loading stays false), the count only falls and goes straight to its final
 * value, and the surface never reads anything but `surfaces`, in that order.
 */
function expectOneStepRewind(recording, { from, to, surfaces }) {
	const start = markTime(recording, REWIND);
	const end = markTime(recording, NEXT);
	// Each frame is the state after a change, so the state the rewind began from
	// is the last one before its mark.
	const all = frames(recording);
	const first = all.findIndex(({ t }) => t >= start);
	const window = all.slice(Math.max(first - 1, 0)).filter(({ t }) => t < end);
	const loading = spans(recording, (s) => s.loading === 'true', { from: start }).filter((s) => s.start < end);
	expect(loading.length === 0, `the chat reloaded during the rewind: ${JSON.stringify(loading)}`);
	const counts = window.map(({ state }) => state.messages).filter((n) => n !== undefined);
	const distinct = counts.filter((n, i) => i === 0 || n !== counts[i - 1]);
	expect(
		JSON.stringify(distinct) === JSON.stringify([from, to]),
		`messages went ${distinct.join(' -> ')}, expected ${from} -> ${to}`
	);
	const seen = window.map(({ state }) => state.surface).filter((s, i, all) => s && s !== all[i - 1]);
	expect(
		JSON.stringify(seen) === JSON.stringify(surfaces),
		`surface went ${seen.join(' -> ')}, expected ${surfaces.join(' -> ')}`
	);
}

await runJourney({
	name: 'rewind-transcript',
	cases: [
		{
			name: 'latest-turn',
			viewports: ['desktop'],
			throttles: ['fast'],
			expectShift: rowsLeave(4, 2),
			async setup(ctx) {
				await stageTwoTurns(ctx);
			},
			async act({ page, variant, mark, state }) {
				await mark(REWIND);
				await rewindUserMessage(page);
				await expectRewound(page, variant, { ...state, messages: 2 });
				await mark(NEXT);
				await sendTurn(page, variant, `next-${uniq()}`, 4);
			},
			verify({ recording }) {
				expectOneStepRewind(recording, { from: 4, to: 2, surfaces: ['active'] });
			}
		},
		{
			// Three messages with the same words: the one picked is the one that
			// goes, on screen and in the conversation the agent continues from.
			name: 'middle-of-three-equal',
			viewports: ['desktop', 'phone'],
			throttles: ['fast'],
			expectShift: rowsLeave(6, 2),
			async setup(ctx) {
				await startClaudeChat(ctx);
				const words = `continue-${uniq()}`;
				for (const messages of [2, 4, 6]) await sendTurn(ctx.page, ctx.variant, words, messages, 'rewind-short');
				ctx.state = { words };
			},
			async act({ page, variant, mark, state }) {
				const session = await chatIdByToken(page, state.words);
				const prompts = async () => (await api(page, 'GET', `/commands/rewind/checkpoints/${session}`))
					.checkpoints.filter((c) => c.role === 'user').map((c) => c.uuid);
				const before = await prompts();
				expect(before.length === 3, `the agent holds the three messages, not ${before.length}`);
				await mark(REWIND);
				const asked = page.waitForRequest((r) => r.url().includes('/rewind/execute/'));
				await rewindUserMessage(page, 1);
				const body = (await asked).postDataJSON();
				expect(body.target_event_id && !('target_occurrence' in body), 'the request names the message, not a count');
				await waitChat(page, { messages: '2', loading: 'false', streaming: 'false' }, { timeout: 15_000 });
				expect(JSON.stringify(await prompts()) === JSON.stringify(before.slice(0, 1)), 'the agent keeps only the first message');
				expect((await composer(page).innerText()).includes(state.words), 'the removed words came back to the composer');
				await mark(NEXT);
				await sendTurn(page, variant, `next-${uniq()}`, 4, 'rewind-short');
				const after = await prompts();
				expect(after.length === 2 && after[0] === before[0], 'the next message follows the first one');
			},
			verify({ recording }) {
				expectOneStepRewind(recording, { from: 6, to: 2, surfaces: ['active'] });
			}
		}
	],
	allow: [...DEV_INSTANCE_NOISE]
});
