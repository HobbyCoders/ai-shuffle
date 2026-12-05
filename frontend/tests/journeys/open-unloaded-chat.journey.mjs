// Journey: open a chat whose history this tab has not loaded yet.
//
// The surface may only move forward: the screen you were on → loading → the
// opened chat. The composer moves at most once, when the outcome is known; it
// must never go centre → bottom → centre (or back) while the history arrives,
// and the transcript must not remount.
//
// Bug this guards (flight recorder on main, 2026-10-29): opening a chat that
// turns out empty (a cleared chat) from the new-session screen docked the
// composer at the bottom for the load and snapped it back to the centre 1-3
// frames later. Root cause: the 'loading' surface always used the message
// column layout. Fix: a load keeps the layout the view already had
// (createChatLayoutTracker in src/lib/components/layout/chat-empty-state.ts).
//
// Entry points (every way a chat is opened) × target (a long transcript, an
// empty cleared chat):
//   <target>-from-new      new-session screen → sidebar row
//   <target>-from-chat     another open chat  → sidebar row
//   long-from-cleared      an empty chat      → sidebar row (hero → column)
//   <target>-deep-link     a full load of /?session=<id>
//   past-ceiling-*         #913: the history outlives the hydration ceiling
//                          (from a chat, the new-session screen or a link;
//                          held, or answered with a server error then Retry)
//   first-message-reveal   the column's reveal and the composer's slide play
//                          when a first message leaves the hero; the composer
//                          travels one way, hero to dock (#1085), and not at
//                          all where the hero already docks it (#1073)
//   mirror-pane-during-live-reveal
//                          #916: the mirror pane stays anchored when a chat of
//                          unknown owner opens while that reveal runs
//
// Each case's `verify` names the composer positions it is designed to take,
// read on every painted frame: one entry per position, so a second move, or
// a move there and back, fails even when it is too small or too quick to
// count as a layout shift.
import { runJourney } from './runner.mjs';
import { readFileSync } from 'node:fs';
import { SEEDED, expect, gotoApp, openFromSidebar, showSidebar, seededChatId, waitChat, waitChatOpen } from './lib/app.mjs';
import { DEV_INSTANCE_NOISE } from './lib/noise.mjs';
import { anyFrame, expectComposerPositions } from './lib/timeline.mjs';
import { installSwitchGraceClock } from './lib/switch-grace.mjs';

// Hosted journeys build shared desktop UI only. Explicitly opt into the native
// phone shell locally, matching transcript-reader's --mobile-shell convention.
const mobileShell = process.argv.includes('--mobile-shell');

// Read the production deadline instead of giving this timing ratchet its own policy.
const boundarySource = readFileSync(new URL('../../src/lib/components/chat/TranscriptHydrationBoundary.svelte', import.meta.url), 'utf8');
const SWITCH_GRACE_MS = Number(boundarySource.match(/export const TRANSCRIPT_LOADING_GRACE_MS = (\d+);/)?.[1]);
expect(Number.isFinite(SWITCH_GRACE_MS), 'read the production switch-notice deadline');
// #913: the feed's hydration ceiling, and the shortened one these cases ask
// for through the app's test hook (window.__SHUFFLE_HYDRATION_CEILING_MS__).
const feedSource = readFileSync(new URL('../../src/lib/stores/session/v2/feed-controller.ts', import.meta.url), 'utf8');
const HYDRATION_CEILING_MS = Number(feedSource.match(/export const HYDRATION_CEILING_MS = ([\d_]+);/)?.[1].replaceAll('_', ''));
expect(Number.isFinite(HYDRATION_CEILING_MS), 'read the production hydration ceiling');
const SHORT_CEILING_MS = 2_000;

/** The composer takes exactly these positions over the case. */
const composer = (...positions) => ({ recording }) => expectComposerPositions(recording, positions);

/** What each target looks like once open. */
const OPENED = {
	long: (page) => waitChatOpen(page, { messagesAtLeast: 50 }),
	cleared: async (page) => {
		await waitChat(page, { surface: 'cleared', loading: 'false', composer: mobileShell ? /^(centre|bottom)$/ : 'centre', session: /^s:/ });
		await page.getByText('Conversation cleared', { exact: false }).waitFor();
		await page.waitForTimeout(1500);
	}
};

const fromNew = async ({ page, status }) => {
	await gotoApp(page, status);
	await waitChat(page, { surface: 'new' });
	await page.waitForTimeout(1000);
};

const fromChat = (key) => async ({ page, status }) => {
	await gotoApp(page, status, `/?session=${encodeURIComponent(seededChatId(status, key))}`);
	await waitChat(page, { loading: 'false', session: /^s:/ });
	await page.waitForTimeout(1000);
};

const viaSidebar = (target) => async ({ page, mark }) => {
	await mark(`open the ${target} chat from the sidebar`);
	await openFromSidebar(page, SEEDED[target]);
	await OPENED[target](page);
};

const viaDeepLink = (target) => async ({ page, status, mark, variant }) => {
	await mark(`load a link to the ${target} chat`);
	const prefix = mobileShell && variant.viewport === 'phone' ? '/mobile/' : '/';
	await page.goto(new URL(`${prefix}?session=${encodeURIComponent(seededChatId(status, target))}`, status.urls.ui).toString());
	await OPENED[target](page);
};

// #913: hold B's first native history response until the case releases it, or
// answer it with a real server error status (`fail`), and shorten the feed's
// hydration ceiling through the app's test hook so the case runs in seconds.
// Requests after the release pass through untouched (a Retry, a reconnect).
async function holdHistoryPastCeiling(page, target, { fail = false } = {}) {
	await page.addInitScript(installSwitchGraceClock, { graceMs: SWITCH_GRACE_MS });
	await page.addInitScript(({ target, fail, ceilingMs }) => {
		window.__SHUFFLE_HYDRATION_CEILING_MS__ = ceilingMs;
		const fetchOriginal = window.fetch.bind(window);
		let open;
		const gate = new Promise(resolve => { open = resolve; });
		const hold = window.__switchHydrationHold = {
			started: null, released: null, requests: 0,
			release() { if (hold.released === null) hold.released = performance.now(); open(); }
		};
		window.fetch = async (input, init) => {
			const url = new URL(typeof input === 'string' ? input : input.url, location.href);
			if (url.pathname !== `/api/v1/sessions/${target}/events` || hold.released !== null) return fetchOriginal(input, init);
			hold.requests++;
			if (hold.started === null) hold.started = performance.now();
			if (fail) return new Response('history unavailable', { status: 503 });
			const response = await fetchOriginal(input, init);
			await gate;
			return response;
		};
	}, { target, fail, ceilingMs: SHORT_CEILING_MS });
}

async function openHeldSource(ctx, source = 'no_project') {
	const { page, status, variant } = ctx;
	const prefix = mobileShell && variant.viewport === 'phone' ? '/mobile/' : '/';
	await page.goto(new URL(`${prefix}?session=${encodeURIComponent(seededChatId(status, source))}`, status.urls.ui).toString());
	await page.getByRole('textbox', { name: 'Message' }).waitFor({ timeout: 60_000 });
	await waitChatOpen(page, { messagesAtLeast: 2, hold: 500 });
	await page.getByRole('textbox', { name: 'Message' }).fill('Draft for the outgoing chat');
}

async function openSwitchChat(page, key, beforeNavigate) {
	if (new URL(page.url()).pathname.startsWith('/mobile/')) {
		await page.getByRole('button', { name: /^Open menu/ }).click();
	} else await showSidebar(page);
	const group = page.getByRole('group', { name: `${SEEDED[key]} session`, exact: true });
	const button = group.getByRole('button').first();
	if (beforeNavigate) {
		// Both desktop scrolling/actionability and the phone drawer still belong
		// to the previous load. Mark only at the actionable navigation row.
		await button.click({ trial: true });
		await beforeNavigate();
	}
	await button.click();
}

async function sampleSwitchFrames(page) {
	await page.evaluate(() => {
		const composer = document.querySelector('[role="textbox"][aria-label="Message"]');
		const log = document.querySelector('[role="log"][aria-label="Conversation messages"]');
		const firstRow = log?.querySelector('.msg-virtualized');
		window.__switchHydrationFrames = [];
		window.__switchGraceClock.timers = [];
		window.__switchHydrationSampling = true;
		const record = (rafTime, graceRegistered = false) => {
			if (!window.__switchHydrationSampling) return;
			// rAF's timestamp precedes earlier callbacks/layout work in the same
			// frame. Read the clock when the DOM is actually sampled (#941).
			const t = performance.now();
			const grace = window.__switchGraceClock.timers.at(-1);
			const loadingStarted = grace?.at ?? null;
			const chat = document.querySelector('[data-ui-state="chat"]');
			const pending = !!document.querySelector('[data-transcript-pending="true"]');
			const loader = document.querySelector('.loading-transcript');
			const rows = [...document.querySelectorAll('[role="log"] .msg-virtualized')];
			window.__switchHydrationFrames.push({
				t, rafTime, graceRegistered, pending, loadingStarted, heldAt: window.__switchHydrationHold.started,
				loader: !!loader && getComputedStyle(loader).visibility !== 'hidden',
				visibleRows: rows.filter(row => getComputedStyle(row).visibility !== 'hidden').length,
				outgoingConnected: !!firstRow?.isConnected,
				readerConnected: window.__switchReadingAnchor?.isConnected,
				readerTop: window.__switchReadingAnchor?.getBoundingClientRect().top,
				composerSame: composer === document.querySelector('[role="textbox"][aria-label="Message"]'),
				logSame: log === document.querySelector('[role="log"][aria-label="Conversation messages"]'),
				outgoingDraft: composer?.textContent?.includes('Draft for the outgoing chat'),
				stall: document.querySelector('[data-history-stall]')?.getAttribute('data-history-stall') ?? null,
				composer: chat?.dataset.uiComposer,
				surface: chat?.dataset.uiSurface,
				session: chat?.dataset.uiSession,
				target: chat?.dataset.uiTargetSession,
				loading: chat?.dataset.uiLoading
			});
		};
		// The timer starts before Svelte finishes committing loading attributes.
		// Synchronous layout can consume the whole grace before either a mutation
		// observer or rAF runs. Capture the actual retained DOM at registration,
		// as well as later commits/frames, without moving the product's deadline.
		window.__switchGraceClock.onRegistered = () => record(null, true);
		let committedGrace = null;
		const observer = new MutationObserver(() => {
			if (!window.__switchHydrationSampling) { observer.disconnect(); return; }
			const grace = window.__switchGraceClock.timers.at(-1);
			if (grace && grace !== committedGrace
				&& document.querySelector('[data-ui-state="chat"]')?.dataset.uiLoading === 'true') {
				committedGrace = grace;
				record(null);
			}
		});
		observer.observe(document.querySelector('[data-ui-state="chat"]'), {
			attributes: true, attributeFilter: ['data-ui-loading', 'data-ui-target-session']
		});
		const sample = rafTime => {
			if (!window.__switchHydrationSampling) { observer.disconnect(); return; }
			record(rafTime);
			requestAnimationFrame(sample);
		};
		requestAnimationFrame(sample);
	});
}

// #913: a populated chat whose first history response outlives the feed's
// hydration ceiling. Running out of time is not evidence the chat is empty: it
// must never read as cleared (centred composer, "Conversation cleared"), only
// as a load that is taking longer (or failed) with Retry, and the late history
// must paint in place. Before the fix the ceiling published an empty settled
// chat; this wait then ends on that cleared surface (after the real ceiling,
// the hook being unknown) and the checks below fail on it.
async function waitPastCeiling(page, kind) {
	await page.waitForFunction((kind) => {
		const chat = document.querySelector('[data-ui-state="chat"]');
		return document.querySelector(`[data-history-stall="${kind}"]`)
			|| chat?.dataset.uiSurface === 'cleared' || chat?.dataset.uiSurface === 'new';
	}, kind, { timeout: HYDRATION_CEILING_MS + 20_000, polling: 'raf' });
	// Hold past it: a flip back to an empty chat would come right after.
	await page.waitForTimeout(600);
}

const neverCleared = (...positions) => ({ recording }) => {
	// A case may start on the new-session screen; from the open on, the chat
	// must never read as new, and never as cleared at all.
	const opened = (recording?.timeline || []).find(entry => entry.kind === 'mark')?.t ?? 0;
	expect(!anyFrame(recording, s => s.surface === 'cleared'), 'an unconfirmed history never painted as a cleared chat');
	expect(!anyFrame(recording, s => s.surface === 'new', { from: opened }), 'an opened chat never painted as a new chat');
	expectComposerPositions(recording, positions);
};

const pastCeilingSwitch = ({ fail = false } = {}) => ({
	async setup(ctx) {
		await holdHistoryPastCeiling(ctx.page, seededChatId(ctx.status, 'other_project'), { fail });
		await openHeldSource(ctx);
	},
	async act({ page, mark, log }) {
		const kind = fail ? 'error' : 'timeout';
		await sampleSwitchFrames(page);
		await mark('open a chat whose history outlives the hydration ceiling');
		await openSwitchChat(page, 'other_project');
		await page.waitForFunction(() => window.__switchHydrationHold.started !== null);
		await waitPastCeiling(page, kind);
		if (fail) {
			await mark('retry once the server answers again');
			await page.evaluate(() => window.__switchHydrationHold.release());
			await page.getByRole('button', { name: 'Retry loading the conversation' }).click();
		} else {
			await mark('the held history arrives after the ceiling');
			await page.evaluate(() => window.__switchHydrationHold.release());
		}
		await waitChatOpen(page, { messagesAtLeast: 2, hold: 250 });
		const frames = await page.evaluate(() => {
			window.__switchHydrationSampling = false;
			return window.__switchHydrationFrames;
		});
		const hold = await page.evaluate(() => ({ ...window.__switchHydrationHold }));
		const held = frames.filter(frame => frame.t >= hold.started && frame.t < hold.released);
		const stalled = held.filter(frame => frame.stall === kind);
		const firstStall = stalled[0]?.t;
		const ready = frames.find(frame => frame.t >= hold.released && frame.loading === 'false' && frame.session === frame.target);
		log(`past-ceiling ${JSON.stringify({
			kind, frames: frames.length, held: held.length, stalled: stalled.length, requests: hold.requests,
			stallAfterMs: firstStall === undefined ? null : Math.round(firstStall - hold.started),
			readyAfterReleaseMs: ready ? Math.round(ready.t - hold.released) : null,
			surfaces: [...new Set(frames.map(frame => frame.surface))], composers: [...new Set(frames.map(frame => frame.composer))]
		})}`);
		expect(frames.every(frame => frame.surface !== 'cleared' && frame.surface !== 'new'), 'the chat never painted as cleared or new');
		expect(frames.every(frame => frame.composer === 'bottom'), 'the composer stays at the bottom');
		expect(stalled.length > 0, `the past-ceiling notice (${kind}) showed while the history was held`);
		expect(stalled.every(frame => frame.loader && frame.outgoingConnected), 'the notice keeps the transcript slot and the retained rows');
		expect(frames.every(frame => frame.composerSame && frame.logSame), 'composer and MessageArea retain their identity');
		expect(ready, 'the late history painted the incoming chat');
		expect(frames.filter(frame => frame.t >= ready.t).every(frame => !frame.stall && frame.visibleRows > 0), 'no notice left once the history painted');
	},
	verify: neverCleared('bottom'),
	...(fail ? { allow: [{ kind: 'failed_requests', status: 503, url: /\/events(\?|$)/, reason: 'the case answers the held history with a server error on purpose (#913)' }] } : {})
});

await runJourney({
	name: 'open-unloaded-chat',
	cases: [
		{ name: 'past-ceiling-error-retry', viewports: ['desktop'], throttles: ['fast'], ...pastCeilingSwitch({ fail: true }) },
		{ name: 'long-from-chat', viewports: ['desktop'], throttles: ['fast'], setup: fromChat('no_project'), act: viaSidebar('long'), verify: composer('bottom') },
		{ name: 'long-deep-link', viewports: ['desktop'], throttles: ['fast'], setup: fromNew, act: viaDeepLink('long'), verify: composer('centre', 'bottom') },
		// The link lands in /mobile/, which docks the composer under the hero, so
		// it stays there and there is no move to declare.
		...(mobileShell ? [{ name: 'cleared-deep-link-phone-shell', viewports: ['phone'], setup: fromNew, act: viaDeepLink('cleared'), verify: composer('centre', 'bottom') }] : [])
	],
	allow: [...DEV_INSTANCE_NOISE]
});
