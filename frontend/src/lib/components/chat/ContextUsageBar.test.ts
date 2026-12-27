/**
 * ContextUsageBar — the ring and the readings behind it: the context window,
 * the resolved install's plan limits and each provider's usage. They are read
 * in the desktop popover, which shows what the phone's sheet shows; the layout
 * is UsagePopover.test.ts, the sheet's own part MobileComposerControlsSheet.usage.test.ts.
 *
 * The `rateLimit` store is a singleton; each test resets it via
 * `__resetForTests` and clears localStorage between tests.
 */
import { render, waitFor, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ContextUsageBar from './ContextUsageBar.svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { contextReading } from '$lib/stores/context-reading';
import { rateLimit } from '$lib/stores/rate-limit';
import { allAccounts, hero, limits, line, metaLine, openAccount, panel, press, pressRing, text, toMain } from '$lib/test-stubs/usage-panel';
import type { PreferenceAdapter } from '$lib/services/preference-sync';

// The breakdown now fetches on session load and the pill prefers the rich data, so
// the tests need to drive both the active session state and the /context-usage
// fetch. A tiny controllable store replaces `activeSession` (usage-target reads its
// `.current` + `.subscribe`); `getContextUsage` is a stub. Everything else in the
// active-session / sessions modules is preserved via importOriginal.
const mocks = vi.hoisted(() => {
	const DEFAULT = {
		sessionId: null as string | null,
		isStreaming: false,
		executionMode: null,
		modelOverride: null as string | null,
		contextWindowChoice: null as string | null,
		profile: null,
		contextUsed: null as number | null,
		totalTokensIn: 0,
		totalTokensOut: 0,
		totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0,
		liveContextUsage: null as Record<string, unknown> | null,
	};
	type State = typeof DEFAULT;
	function store(initial: State) {
		let val = initial;
		const subs = new Set<(v: State) => void>();
		return {
			get current() {
				return val;
			},
			subscribe(fn: (v: State) => void) {
				fn(val);
				subs.add(fn);
				return () => subs.delete(fn);
			},
			set(v: State) {
				val = v;
				subs.forEach((f) => f(val));
			},
		};
	}
	return {
		adapters: new Map<string, PreferenceAdapter>(),
		save: vi.fn(),
		DEFAULT,
		activeSession: store({ ...DEFAULT }),
		getContextUsage: vi.fn(),
		// Stands in for the hydrated registry's native-Claude auth block; the
		// real one needs a live `GET /models`. Reset in beforeEach, so every
		// other test in this file sees the un-hydrated (all-null) state.
		claudeAuth: { auth_kind: null as string | null, plan_type: null as string | null },
		claudeAuthenticated: false,
	};
});

vi.mock('$lib/services/preferences', () => ({ preferenceSync: {
 register: (key: string, adapter: PreferenceAdapter) => mocks.adapters.set(key, adapter), registerPrefix: vi.fn(), save: mocks.save
} }));

vi.mock('$lib/stores/active-session', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, activeSession: mocks.activeSession };
});
vi.mock('$lib/api/sessions', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, getContextUsage: mocks.getContextUsage };
});
vi.mock('$lib/constants/models', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, getClaudeAuth: () => mocks.claudeAuth };
});
vi.mock('$lib/stores/auth.svelte', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, claudeAuthenticated: {
		subscribe(fn: (value: boolean) => void) {
			fn(mocks.claudeAuthenticated);
			return () => {};
		},
	} };
});

const future = () => new Date(Date.now() + 3_600_000).toISOString();
const past = () => new Date(Date.now() - 1_000).toISOString();

/** The ring with its popover open. */
async function openPopover() {
	const view = render(ContextUsageBar);
	await pressRing();
	return view;
}

beforeEach(() => {
	vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
	localStorage.clear();
	mocks.adapters.get('context_usage_hidden_providers')!.apply(undefined);
	mocks.save.mockClear();
	// Full reset: clears every bucket AND the per-install generation guard.
	rateLimit.__resetForTests();
	mocks.activeSession.set({ ...mocks.DEFAULT });
	mocks.getContextUsage.mockReset();
	mocks.getContextUsage.mockResolvedValue({ available: false, reason: 'not_connected' });
	mocks.claudeAuth = { auth_kind: null, plan_type: null };
	mocks.claudeAuthenticated = false;
});

describe('ContextUsageBar — immediate usage numbers', () => {
	it('shows current values on reopen and live updates', async () => {
		const snapshot = (balance: number, used = 40) => rateLimit.applySnapshot({
			available: true, windows: [{ type: 'five_hour', utilization: 24, resets_at: future() }],
			providers: [
				{ provider_id: 'credits', provider_type: 'fal', provider_name: 'fal.ai',
					credits: { balance_remaining: balance } },
				{ provider_id: 'codex', provider_type: 'chatgpt', provider_name: 'ChatGPT',
					windows: [{ type: 'five_hour', utilization: used, resets_at: future() }] },
			],
		});
		snapshot(22.91);
		await openPopover();
		expect(await allAccounts()).toEqual(['Claude In this chat 24% left', 'OpenAI 60% left', 'fal.ai $22.91 left']);
		await pressRing();
		snapshot(21.50);
		snapshot(20.44, 50);
		rateLimit.applyLiveEvent({ rate_limit_type: 'five_hour', utilization: 0.82, resets_at: future() });
		await pressRing();
		expect(hero()).toContain('18% left');
		expect(await allAccounts()).toEqual(['Claude In this chat 18% left', 'OpenAI 50% left', 'fal.ai $20.44 left']);

		// A refresh landing while open must also show the new reading immediately.
		snapshot(19.25, 55);
		await tick();
		expect(text(panel())).toContain('$19.25 left');
		expect(text(panel())).toContain('45% left');
		expect(text(panel())).not.toContain('$20.44 left');
	});
});

describe('ContextUsageBar — pill', () => {
	it('sources the pill title denominator from the rich breakdown, not the local model context max', async () => {
		mocks.getContextUsage.mockResolvedValue({
			available: true,
			source: 'live',
			usage: {
				categories: [
					{ name: 'Messages', tokens: 180_000, color: '#333' },
					{ name: 'Free space', tokens: 820_000, color: '#444' },
				],
				totalTokens: 180_000,
				maxTokens: 1_000_000,
				rawMaxTokens: 1_000_000,
				percentage: 18,
				model: 'claude-x',
				isAutoCompactEnabled: true,
			},
		});
		// Pin the local model to Haiku 4.5 (200k) — current Claude aliases are natively 1M,
		// which would make this assertion pass for the wrong reason.
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'claude-haiku-4-5' });
		const { container } = render(ContextUsageBar);
		const pill = container.querySelector('.usage-indicator') as HTMLButtonElement;

		// The local model (Haiku 4.5) has a 200k window — if the title fell back to it,
		// it would read "200k". It must read the breakdown's 1M instead.
		await waitFor(() => expect(pill.getAttribute('title')).toContain('1M'));
		expect(pill.getAttribute('title')).not.toContain('200k');
	});
});

describe('ContextUsageBar — the chat\'s picked context window', () => {
	const report = (totalTokens: number, maxTokens: number) => ({
		categories: [
			{ name: 'Messages', tokens: totalTokens, color: '#333' },
			{ name: 'Free space', tokens: Math.max(maxTokens - totalTokens, 0), color: '#444' },
		],
		totalTokens,
		maxTokens,
		rawMaxTokens: maxTokens,
		percentage: (totalTokens / maxTokens) * 100,
		model: 'claude-x',
		isAutoCompactEnabled: true,
	});
	const persisted = (totalTokens: number, maxTokens: number) => ({
		available: true, source: 'persisted', captured_at: new Date().toISOString(), usage: report(totalTokens, maxTokens),
	});
	const pillOf = (container: HTMLElement) => container.querySelector('.usage-indicator') as HTMLButtonElement;
	/** What the main screen says of the window: with no account it leads with it. */
	const windowText = () => hero().replace('Context window, ', '');

	it('shows a saved 200k window on a 1M-capable model as 200k everywhere', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable', contextWindowChoice: 'standard' });
		const { container } = render(ContextUsageBar);
		expect(pillOf(container).getAttribute('title')).toContain('0 / 200k tokens');
		await pressRing();
		expect(windowText()).toBe('0% full 0 of 200k');
		expect(container.textContent).not.toContain('1M');
	});

	it('shows the model capacity when no window is saved', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable' });
		const { container } = render(ContextUsageBar);
		expect(pillOf(container).getAttribute('title')).toContain('0 / 1M tokens');
	});

	it('caps a 1M preference at what the model can hold', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'claude-haiku-4-5', contextWindowChoice: '1m' });
		const { container } = render(ContextUsageBar);
		expect(pillOf(container).getAttribute('title')).toContain('0 / 200k tokens');
	});

	it('moves to an acknowledged pick at once, re-measuring the last turn\'s numbers', async () => {
		mocks.getContextUsage.mockResolvedValue(persisted(100_000, 1_000_000));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable', contextWindowChoice: '1m' });
		const { container } = render(ContextUsageBar);
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('100k / 1M tokens'));
		expect(pillOf(container).getAttribute('aria-label')).toMatch(/10% of context window used/);

		// What activeSession.setContextWindowChoice publishes once the PUT is acknowledged.
		mocks.activeSession.set({ ...mocks.activeSession.current, contextWindowChoice: 'standard' });
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('100k / 200k tokens'));
		expect(pillOf(container).getAttribute('aria-label')).toMatch(/50% of context window used/);
		await pressRing();
		expect(windowText()).toBe('50% full 100k of 200k');
		await press(line('context'));
		expect(text(panel())).toContain('Free space 100k 50.0%');
		expect(mocks.getContextUsage).toHaveBeenCalledTimes(1);
	});

	it('honours the saved window restored on reload over an older 1M report', async () => {
		// After a full reload the switcher hydrates the choice from /live metadata;
		// the persisted breakdown still carries the previous turn's window.
		mocks.getContextUsage.mockResolvedValue(persisted(40_000, 1_000_000));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable', contextWindowChoice: 'standard' });
		const { container } = render(ContextUsageBar);
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('40k / 200k tokens'));
		expect(pillOf(container).getAttribute('aria-label')).toMatch(/20% of context window used/);
	});

	it('carries nothing over when switching to another chat', async () => {
		mocks.getContextUsage.mockImplementation(async (sid: string) =>
			sid === 'chat-a' ? persisted(150_000, 1_000_000) : { available: false, reason: 'not_connected' });
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 'chat-a', modelOverride: 'fable', contextWindowChoice: 'standard' });
		const { container } = render(ContextUsageBar);
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('150k / 200k tokens'));

		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 'chat-b', modelOverride: 'fable', contextWindowChoice: '1m' });
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('0 / 1M tokens'));
		expect(pillOf(container).getAttribute('title')).not.toContain('150k');

		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 'chat-a', modelOverride: 'fable', contextWindowChoice: 'standard' });
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('150k / 200k tokens'));
	});

	it('keeps a running turn on its own window and says when the pick takes over', async () => {
		mocks.activeSession.set({
			...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable', contextWindowChoice: 'standard',
			isStreaming: true, liveContextUsage: report(300_000, 1_000_000),
		});
		const { container } = await openPopover();
		await waitFor(() => expect(windowText()).toBe('30% full 300k of 1M'));
		expect(text(container.querySelector('.next'))).toBe('This turn uses 1M. The next turn gets 200k.');
		expect(pillOf(container).getAttribute('title')).toContain('200k from the next turn');

		// The turn ends: the next one runs at 200k, which 300k no longer fits.
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: false });
		await waitFor(() => expect(windowText()).toBe('Over the limit 300k of 200k'));
		expect(container.querySelector('.next')).toBeNull();
		expect(container.querySelector('.hero .danger')).not.toBeNull();
		expect(container.querySelector('svg.usage-ring')?.classList.contains('danger')).toBe(true);
		expect(pillOf(container).getAttribute('aria-label')).toBe('Context and usage — over the limit, 300k / 200k tokens');
	});

	// A turn's last pushed snapshot stays on the session after the turn-end read
	// replaced it. The phone's sheet mounts its copy then: it must not put the
	// older snapshot back over the final count, in the sheet or in the ring.
	it('keeps the turn-end reading when a second copy mounts after the turn', async () => {
		mocks.getContextUsage.mockResolvedValueOnce(persisted(40_000, 200_000));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', isStreaming: true });
		const ring = render(ContextUsageBar);
		await waitFor(() => expect(pillOf(ring.container).getAttribute('title')).toContain('40k / 200k tokens'));

		mocks.activeSession.set({ ...mocks.activeSession.current, liveContextUsage: report(50_000, 200_000) });
		await waitFor(() => expect(pillOf(ring.container).getAttribute('title')).toContain('50k / 200k tokens'));

		mocks.getContextUsage.mockResolvedValue(persisted(80_000, 200_000));
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: false });
		await waitFor(() => expect(pillOf(ring.container).getAttribute('title')).toContain('80k / 200k tokens'));

		render(ContextUsageBar, { props: { inline: true } });
		await waitFor(() => expect(windowText()).toBe('40% full 80k of 200k'));
		await tick();
		expect(windowText()).toBe('40% full 80k of 200k');
		expect(pillOf(ring.container).getAttribute('title')).toContain('80k / 200k tokens');
	});

	it('gives up a chat\'s reading when the chat is left', async () => {
		mocks.getContextUsage.mockResolvedValue(persisted(40_000, 200_000));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 'chat-a' });
		render(ContextUsageBar);
		await waitFor(() => expect(get(contextReading)?.sessionId).toBe('chat-a'));

		// The next chat has no reading to give: the one left behind must not wait
		// in the store for a return to chat-a.
		mocks.getContextUsage.mockResolvedValue({ available: false });
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 'chat-b' });
		await waitFor(() => expect(get(contextReading)).toBeNull());
	});

	it('does not treat the previous turn\'s report as the running turn\'s window', async () => {
		mocks.getContextUsage.mockResolvedValue(persisted(50_000, 1_000_000));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable', contextWindowChoice: 'standard' });
		const { container } = render(ContextUsageBar);
		await waitFor(() => expect(pillOf(container).getAttribute('title')).toContain('50k / 200k tokens'));
		// A turn starts after the pick; no per-call snapshot yet.
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: true });
		await pressRing();
		expect(windowText()).toBe('25% full 50k of 200k');
		expect(container.querySelector('.next')).toBeNull();
	});
});

describe('ContextUsageBar — native vendor meters', () => {
	// A check that ran and was refused, and one that could not be completed,
	// read differently; neither says "Not checked yet".
	it.each([
		{ kind: 'billing_access_denied', credits: 'Balance unavailable for this key', meta: 'Key refused 5m ago', summary: 'Key refused' },
		{ kind: 'unavailable', credits: 'Balance unavailable right now', meta: 'Check failed 5m ago', summary: 'Check failed' },
		{ kind: 'timeout', credits: 'Balance unavailable right now', meta: 'Check failed 5m ago', summary: 'Check failed' },
	] as const)('Kimi balance with no reading after a $kind check', async ({ kind, credits, meta, summary }) => {
		rateLimit.applySnapshot({ windows: [], available: false, providers: [
			{ provider_id: 'kimi-key', provider_type: 'kimi_balance', provider_name: 'Kimi', status: 'unavailable',
				last_error_kind: kind, last_attempt_at: Date.now() - 5 * 60_000 },
		] });
		await openPopover();
		expect(await allAccounts()).toEqual([`Kimi ${summary}`]);
		const details = await openAccount('Kimi');
		expect(details).toContain(credits);
		expect(metaLine()).toBe(meta);
		expect(details).not.toMatch(/Not checked yet|Billing access required/);
	});

	it.each([
		{ kind: 'billing_access_denied', meta: 'Key refused 5m ago' },
		{ kind: 'unavailable', meta: 'Check failed 5m ago' },
	] as const)('MiniMax plan with no reading after a $kind check', async ({ kind, meta }) => {
		rateLimit.applySnapshot({ windows: [], available: false, providers: [
			{ provider_id: 'minimax-plan', provider_type: 'minimax_plan', provider_name: 'MiniMax', status: 'unavailable',
				last_error_kind: kind, last_attempt_at: Date.now() - 5 * 60_000 },
		] });
		await openPopover();
		const details = await openAccount('MiniMax');
		expect(metaLine()).toBe(meta);
		expect(details).not.toMatch(/Not checked yet|Billing access required/);
	});

	it('keeps the last good reading and its check time after a failed refresh', async () => {
		const fetched = Date.now() - 3 * 3_600_000;
		rateLimit.applySnapshot({ windows: [], available: false, providers: [
			{ provider_id: 'kimi-key', provider_type: 'kimi_balance', provider_name: 'Kimi', status: 'stale',
				last_error_kind: 'unavailable', fetched_at: fetched, last_attempt_at: Date.now() - 60_000,
				credits: { balance_remaining: 7.25, currency: 'USD' } },
		] });
		await openPopover();
		expect(await openAccount('Kimi')).toContain('Balance left $7.25');
		expect(metaLine()).toBe('Checked 3h ago');
	});
});

describe('ContextUsageBar — context breakdown', () => {
	it('renders one segment per in-bar category, excluding Free space AND Output tokens', async () => {
		mocks.activeSession.set({
			...mocks.DEFAULT,
			sessionId: 's1',
			contextUsed: 100_000,
			totalTokensIn: 20_000,
			totalTokensOut: 5_000,
			totalCacheCreationTokens: 30_000,
			totalCacheReadTokens: 50_000,
		});
		const { container } = await openPopover();
		await press(line('context'));

		const segs = Array.from(container.querySelectorAll<HTMLElement>('.context-details .bar i'));
		// Input + cacheRead + cacheCreation segments only. Output tokens are
		// session-cumulative and NOT part of totalUsed, so — unlike Free space,
		// which is the bare track — it renders no segment at all.
		expect(segs.length).toBe(3);
		// The rows still include both Output tokens and Free space, and end with the model.
		expect(container.querySelectorAll('.category').length).toBe(6);
		// Segment widths (as fractions of contextMax) sum to the total the main screen reports.
		const contextMax = 1_000_000; // default model (sonnet) is natively 1M
		expect(Math.round(segs.reduce((sum, seg) => sum + (parseFloat(seg.style.width) / 100) * contextMax, 0))).toBe(100_000);
	});

	it('retries a failed session read on popover open without refetching a loaded breakdown', async () => {
		mocks.getContextUsage.mockRejectedValueOnce(new Error('offline'));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1' });
		render(ContextUsageBar);
		await waitFor(() => expect(mocks.getContextUsage).toHaveBeenCalledTimes(1));
		await tick();
		mocks.getContextUsage.mockResolvedValue({
			available: true, source: 'persisted', usage: {
				categories: [{ name: 'Retry messages', tokens: 10_000, color: '#333' }],
				totalTokens: 10_000, maxTokens: 200_000, rawMaxTokens: 200_000,
				percentage: 5, model: 'claude-x', isAutoCompactEnabled: true,
			},
		});
		await pressRing();
		await press(line('context'));
		await waitFor(() => expect(text(panel())).toContain('Retry messages'));
		expect(mocks.getContextUsage).toHaveBeenCalledTimes(2);
		await pressRing();
		await pressRing();
		expect(mocks.getContextUsage).toHaveBeenCalledTimes(2);
	});

	it('never leaves a stale breakdown on screen when the session switches mid-fetch (abort race)', async () => {
		const deferred: { resolve: ((v: unknown) => void) | null } = { resolve: null };
		const signals = new Map<string, AbortSignal>();
		mocks.getContextUsage.mockImplementation((sid: string, options: { signal: AbortSignal }) => {
			signals.set(sid, options.signal);
			if (sid === 's1') {
				return new Promise<unknown>((resolve) => {
					deferred.resolve = resolve;
				});
			}
			return Promise.resolve({
				available: true,
				source: 'live',
				usage: {
					categories: [
						{ name: 'Messages', tokens: 10_000, color: '#333' },
						{ name: 'Free space', tokens: 190_000, color: '#444' },
					],
					totalTokens: 10_000,
					maxTokens: 200_000,
					rawMaxTokens: 200_000,
					percentage: 5,
					model: 'claude-x',
					isAutoCompactEnabled: true,
				},
			});
		});

		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1' });
		const { container } = await openPopover();
		await press(line('context'));

		// Switch sessions before the s1 fetch resolves — the effect aborts s1's
		// in-flight controller and kicks off a fetch for s2.
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's2' });
		await waitFor(() => expect(container.textContent).toContain('Messages'));
		expect(signals.get('s1')!.aborted).toBe(true);
		expect(signals.get('s2')!.aborted).toBe(false);

		// Now let the stale s1 promise resolve — its continuation must be a no-op
		// (aborted-signal guard) and must NOT overwrite s2's breakdown.
		deferred.resolve?.({
			available: true,
			source: 'live',
			usage: {
				categories: [
					{ name: 'Old session data', tokens: 199_000, color: '#111' },
					{ name: 'Free space', tokens: 1_000, color: '#444' },
				],
				totalTokens: 199_000,
				maxTokens: 200_000,
				rawMaxTokens: 200_000,
				percentage: 99,
				model: 'claude-x',
				isAutoCompactEnabled: true,
			},
		});
		await Promise.resolve();
		await Promise.resolve();

		expect(container.textContent).not.toContain('Old session data');
		expect(container.textContent).toContain('Messages');
	});

	// The phone mounts the ring and, inside its sheet, an inline copy: both show
	// one reading, and opening the sheet costs no second read.
	it('shares one reading between the ring and a copy mounted after it', async () => {
		mocks.getContextUsage.mockResolvedValue({
			available: true, source: 'persisted', usage: {
				categories: [{ name: 'Shared messages', tokens: 10_000, color: '#333' }],
				totalTokens: 10_000, maxTokens: 200_000, rawMaxTokens: 200_000,
				percentage: 5, model: 'claude-x', isAutoCompactEnabled: true,
			},
		});
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1' });
		const ring = render(ContextUsageBar);
		await waitFor(() => expect(ring.container.querySelector('.usage-indicator')?.getAttribute('aria-label')).toContain('5%'));
		expect(mocks.getContextUsage).toHaveBeenCalledTimes(1);

		const sheet = render(ContextUsageBar, { props: { inline: true } });
		await waitFor(() => expect(hero()).toContain('5% full'));
		await press(line('context'));
		expect(sheet.container.textContent).toContain('Shared messages');
		expect(mocks.getContextUsage).toHaveBeenCalledTimes(1);

		// With every copy gone the reading goes too: the next mount reads again.
		sheet.unmount();
		ring.unmount();
		const later = render(ContextUsageBar);
		await waitFor(() => expect(mocks.getContextUsage).toHaveBeenCalledTimes(2));
		later.unmount();
	});

	it('colors the toolbar ring from chat context, not account plan usage', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [{ type: 'five_hour', utilization: 2, resets_at: future() }],
		});
		mocks.activeSession.set({
			...mocks.DEFAULT,
			contextUsed: 10_000,
			totalTokensIn: 10_000,
		});

		const { container } = render(ContextUsageBar);
		const pill = container.querySelector('.usage-indicator') as HTMLButtonElement;
		const ring = container.querySelector('svg.usage-ring') as SVGElement;

		expect(ring).not.toBeNull();
		expect(ring.classList.contains('warning')).toBe(false);
		expect(ring.classList.contains('danger')).toBe(false);
		// 10k used over sonnet's native 1M window (no reserve folded in).
		expect(pill.getAttribute('aria-label')).toMatch(/1% of context window used/);

		await pressRing();
		expect(text(container.querySelector('.hero .danger'))).toBe('2% left');
	});
});

describe('ContextUsageBar — plan usage limits', () => {
	it('hides Claude without an account while keeping other providers visible', async () => {
		// The registry defaults to subscription metadata even without an account.
		mocks.claudeAuth = { auth_kind: 'subscription', plan_type: null };
		rateLimit.applySnapshot({ available: false, windows: [], providers: [
			{ provider_id: 'codex-1', provider_type: 'chatgpt', provider_name: 'ChatGPT',
				windows: [{ type: 'five_hour', utilization: 30, resets_at: future() }] },
		] });
		await openPopover();
		expect(hero()).toContain('Context window');
		expect(await allAccounts()).toEqual(['OpenAI 70% left']);
	});

	it('updates Claude visibility when credentials become available or are removed', async () => {
		await openPopover();
		rateLimit.applySnapshot({ available: true, windows: [] });
		await waitFor(() => expect(hero()).toMatch(/^Claude/));
		rateLimit.applySnapshot({ available: false, windows: [] });
		await waitFor(() => expect(panel().querySelector('[aria-label="Plan usage"]')).toBeNull());
	});

	it('converts a live SDK used fraction into the remaining percentage', async () => {
		rateLimit.applyLiveEvent({
			status: 'allowed',
			rate_limit_type: 'five_hour',
			utilization: 0.25, // 25% of the window used → 75% left
			resets_at: future(),
		});
		await openPopover();
		expect(hero()).toContain('75% left');
	});

	it('shows a Claude window past its reset as refilled while it awaits another report', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [{ type: 'five_hour', utilization: 42, resets_at: past(), observed_at: Date.now() }],
		});
		await openPopover();
		expect(hero()).toBe('Claude 100% left 5-hour limit, reset, waiting for a new report');
	});

	it('says when a stale Claude reading was checked in the meta line only, without "not live"', async () => {
		rateLimit.applySnapshot({
			available: true, windows: [], self_instance_id: 'self',
			snapshots: [{ instance_id: 'self', available: true, fetched_at: Date.now() - 2 * 86_400_000,
				windows: [{ type: 'five_hour', utilization: 42, resets_at: future(), observed_at: Date.now() - 2 * 86_400_000 }] }],
		});
		await openPopover();
		expect(text(panel())).not.toMatch(/reported|Checked/i);
		// The figure stays the last report's.
		expect(hero()).toContain('42% left');
		expect(await openAccount('Claude')).not.toMatch(/not live|Last reported/);
		expect(metaLine()).toBe('Checked 2d ago');
	});

	it('keeps the as-of line when a live event refreshes only one window', async () => {
		const twoDaysAgo = Date.now() - 2 * 86_400_000;
		rateLimit.applySnapshot({
			available: true, windows: [], self_instance_id: 'self',
			snapshots: [{ instance_id: 'self', available: true, fetched_at: twoDaysAgo,
				windows: [
					{ type: 'five_hour', utilization: 42, resets_at: future(), observed_at: twoDaysAgo },
					{ type: 'seven_day', utilization: 60, resets_at: future(), observed_at: twoDaysAgo },
				] }],
		});
		rateLimit.applyLiveEvent({ rate_limit_type: 'five_hour', utilization: 0.5, resets_at: future(), instance_id: 'self' });
		await openPopover();
		await openAccount('Claude');
		// The weekly window is still two days old.
		expect(metaLine()).toBe('Checked 2d ago');
	});

	it('says the check time is unknown for an undated Claude window instead of borrowing a newer report (#1661)', async () => {
		const now = Date.now();
		rateLimit.applySnapshot({
			available: true, windows: [], self_instance_id: 'self',
			snapshots: [{ instance_id: 'self', available: true, fetched_at: now,
				windows: [
					{ type: 'five_hour', utilization: 42, resets_at: future(), observed_at: now },
					// Persisted before windows were dated: no observed_at.
					{ type: 'seven_day_overage_included', utilization: 64, resets_at: future() },
				] }],
		});
		await openPopover();
		await openAccount('Claude');
		expect(metaLine()).toBe('Check time unknown');
		// The value is shown as reported, not inverted.
		expect(limits().at(-1)).toContain('Fable 5 limit: 64% left');
	});

	it('shows ONLY the resolved (self) install — never other installs windows', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			self_instance_id: 'primary',
			snapshots: [
				{
					instance_id: 'primary',
					device_name: 'Studio',
					available: true,
					windows: [{ type: 'five_hour', utilization: 12, resets_at: future() }],
				},
				{
					instance_id: 'worker',
					device_name: 'Worker',
					available: true,
					windows: [{ type: 'five_hour', utilization: 88, resets_at: future() }],
				},
			],
		});
		await openPopover();
		expect(await allAccounts()).toEqual(['Claude Studio In this chat 12% left']);
		expect(await openAccount('Claude')).not.toMatch(/88%|Worker/);
		expect(limits()[0]).toContain('5-hour limit: 12% left');
	});
});

describe('ContextUsageBar — provider usage (non-Claude)', () => {
	it('names a provider and gives one limit per window with the right label and percent', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			providers: [
				{
					provider_id: 'codex-1',
					provider_name: 'ChatGPT',
					provider_type: 'chatgpt',
					plan_type: 'prolite',
					windows: [
						{ type: 'five_hour', utilization: 30, resets_at: future() },
						{ type: 'seven_day', utilization: 12, resets_at: future() },
					],
					credits: null,
				},
			],
		});
		await openPopover();
		// A ChatGPT subscription shows under the OpenAI brand.
		expect(await allAccounts()).toEqual(['Claude In this chat —', 'OpenAI Prolite 70% left']);
		await openAccount('OpenAI');
		expect(limits()).toEqual([expect.stringMatching(/^5-hour limit: 70% left/), expect.stringMatching(/^Weekly \(all models\): 88% left/)]);
	});

	it('shows one remaining account balance instead of a duplicate key-spend row', async () => {
		rateLimit.applySnapshot({ available: false, windows: [], providers: [
			{ provider_id: 'or-key', provider_type: 'openrouter', provider_name: 'OpenRouter', credits: { usage: 3, limit: 10 }, fetched_at: 1000 },
			{ provider_id: 'openrouter-account:or-key', provider_type: 'openrouter_account', provider_name: 'OpenRouter',
				credits: { balance_remaining: 20.75 }, scope: 'Account credit ledger (USD)', fetched_at: 2000 },
		] });
		await openPopover();
		expect(await allAccounts()).toEqual(['OpenRouter $20.75 left']);
		expect(await openAccount('OpenRouter')).not.toMatch(/Source:|Account credit ledger|Last successful update/);
	});

	it('sorts subscriptions above API accounts, each alphabetically, Claude included (#1845)', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			providers: [
				{
					provider_id: 'or-1',
					provider_name: 'OpenRouter',
					provider_type: 'openrouter',
					windows: [],
					credits: { balance_remaining: 20.52 }
				},
				{
					provider_id: 'fal-ai',
					provider_name: 'fal.ai',
					provider_type: 'fal',
					windows: [],
					credits: { balance_remaining: 22.91 }
				},
				{
					provider_id: 'p-chatgpt',
					provider_name: 'ChatGPT',
					provider_type: 'chatgpt',
					plan_type: 'prolite',
					windows: [{ type: 'five_hour', utilization: 0, resets_at: future() }],
					credits: { balance: 0 }
				},
				{
					provider_id: 'p-grok',
					provider_name: 'Grok',
					provider_type: 'grok',
					plan_type: 'SuperGrok',
					windows: [{ type: 'seven_day', utilization: 4, resets_at: future() }],
					credits: null
				},
				{
					provider_id: 'openai-api',
					provider_name: 'OpenAI',
					provider_type: 'openai',
					windows: [],
					credits: { balance_remaining: 12.5 }
				}
			]
		});
		await openPopover();
		// Subscriptions A–Z (Claude, Grok, OpenAI), then API accounts A–Z,
		// ignoring case (fal.ai before OpenRouter).
		expect((await allAccounts()).map((row) => row.replace(/ \S+ left$| —$/, ''))).toEqual(
			['Claude In this chat', 'Grok SuperGrok', 'OpenAI Prolite', 'fal.ai', 'OpenRouter']);
	});

	it('does not show Codex extra-credit $0 on the ChatGPT subscription row', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			providers: [
				{
					provider_id: 'p-chatgpt',
					provider_name: 'ChatGPT',
					provider_type: 'chatgpt',
					plan_type: 'prolite',
					windows: [{ type: 'five_hour', utilization: 0, resets_at: future() }],
					credits: { has_credits: true, balance: 0 }
				}
			]
		});
		await openPopover();
		expect(await openAccount('OpenAI')).not.toMatch(/\$0\.00|Credits: \$/);
	});

	it('gives a key without a limit its dollars and no bar', async () => {
		rateLimit.applySnapshot({ available: true, windows: [], providers: [
			{ provider_id: 'or-1', provider_name: 'OpenRouter', provider_type: 'openrouter', windows: [],
				credits: { usage: 3.1, limit_remaining: 6.9, unlimited: false } },
		] });
		await openPopover();
		expect(await openAccount('OpenRouter')).toContain('Left on this key $6.90');
		expect(limits()).toEqual([]);
	});

	it('headlines the account balance when the provider reports balance_remaining', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			providers: [
				{
					provider_id: 'or-balance',
					provider_name: 'OpenRouter',
					provider_type: 'openrouter',
					windows: [],
					// /key figures (usage / limit_remaining) plus the /credits ledger.
					credits: {
						usage: 3.1,
						limit_remaining: 6.9,
						total_credits: 25,
						total_usage: 4.25,
						balance_remaining: 20.75,
					},
				},
			],
		});
		await openPopover();
		// Balance outranks the key-scoped usage/limit_remaining pair.
		expect(await openAccount('OpenRouter')).toContain('Balance left $20.75');
		expect(text(panel())).not.toContain('$6.90');
	});
});

describe('ContextUsageBar — live per-call breakdown', () => {
	const live = (totalTokens: number) => ({
		categories: [
			{ name: 'Messages', tokens: totalTokens, color: '#333' },
			{ name: 'Free space', tokens: 200_000 - totalTokens, color: '#444' },
		],
		totalTokens,
		maxTokens: 200_000,
		rawMaxTokens: 200_000,
		percentage: (totalTokens / 200_000) * 100,
		model: 'claude-x',
		measured: true,
		isAutoCompactEnabled: false,
	});

	it('tracks successive model calls within one turn', async () => {
		mocks.activeSession.set({
			...mocks.DEFAULT,
			sessionId: 's1',
			isStreaming: true,
			liveContextUsage: live(40_000),
		});
		const { container } = await openPopover();
		await waitFor(() => expect(hero()).toContain('20%'));

		mocks.activeSession.set({
			...mocks.activeSession.current,
			liveContextUsage: live(150_000),
		});
		await tick();
		expect(hero()).toContain('75% full');
	});

	it('the turn-end fetch overrides the pushed snapshot', async () => {
		// The persisted final is authoritative — a live snapshot is only what
		// the last model call saw. The fetch is unavailable mid-turn, so the
		// bar runs on the pushed snapshot until the turn ends.
		mocks.activeSession.set({
			...mocks.DEFAULT,
			sessionId: 's1',
			isStreaming: true,
			liveContextUsage: live(20_000),
		});
		const { container } = await openPopover();
		await waitFor(() => expect(hero()).toContain('10%'));

		// Streaming → idle is what triggers the refresh fetch.
		mocks.getContextUsage.mockResolvedValue({
			available: true,
			source: 'live',
			usage: live(180_000),
		});
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: false });
		await waitFor(() => expect(hero()).toContain('90%'));
	});
});

describe('ContextUsageBar — unknown context window (#2274)', () => {
	// An OpenRouter/xAI model the registry knows no window for, with no
	// server-resolved bound: the meter must not measure it against 200k.
	const UNKNOWN = 'prov:prov-xai:x-ai/grok-unlisted';
	const report = (totalTokens: number, maxTokens: number | null) => ({
		categories: [{ name: 'Messages', tokens: totalTokens, color: '#333' }],
		totalTokens,
		maxTokens,
		rawMaxTokens: maxTokens,
		percentage: maxTokens ? (totalTokens / maxTokens) * 100 : null,
		model: 'x-ai/grok-unlisted',
		isAutoCompactEnabled: false,
	});

	function unknownSession(extra: Partial<typeof mocks.DEFAULT> = {}) {
		mocks.activeSession.set({
			...mocks.DEFAULT,
			sessionId: 's-grok',
			modelOverride: UNKNOWN,
			contextUsed: 12_345,
			totalTokensIn: 2_345,
			totalCacheReadTokens: 10_000,
			...extra,
		});
	}

	it('the pill shows tokens used with no ring fill and no percentage', async () => {
		unknownSession();
		const { container } = render(ContextUsageBar);
		const pill = container.querySelector('.usage-indicator')!;
		await waitFor(() =>
			expect(pill.getAttribute('aria-label')).toBe(
				'Context and usage — 12.3k tokens used, context window unknown'
			)
		);
		expect(pill.getAttribute('title')).toContain('context window unknown');
		expect(container.querySelector('.usage-ring')?.classList.contains('unknown')).toBe(true);
		expect(container.querySelector('.ring-progress')).toBeNull();
	});

	it('a null report keeps the unknown state rather than a fallback', async () => {
		unknownSession();
		mocks.getContextUsage.mockResolvedValue({ available: true, source: 'persisted', usage: report(9_000, null) });
		const { container } = await openPopover();
		await waitFor(() => expect(hero()).toBe('9k used Context window size unknown'));
	});

	it('the server-resolved bound gives the same model its percentage back', async () => {
		unknownSession();
		mocks.getContextUsage.mockResolvedValue({ available: true, source: 'persisted', usage: report(65_536, 131_072) });
		const { container } = await openPopover();
		await waitFor(() => expect(hero()).toBe('50% full Context window, 65.5k of 131.1k'));
		expect(container.querySelector('.ring-progress')).not.toBeNull();
	});
});

describe('ContextUsageBar — usage source details', () => {
	const grokSource = {
		id: 'grok_subscription', label: 'SuperGrok subscription billing endpoint', scope: 'subscription',
		scope_label: 'SuperGrok subscription allowance and plan; not xAI API billing',
		measure: 'subscription_allowance' as const, measure_label: 'Subscription allowance',
		collection: 'polled' as const, support: 'unofficial_subscription' as const,
		support_label: 'Unofficial, subscription-specific endpoint', dashboard_url: 'https://grok.com/',
		unavailable: ['xAI API spend'],
	};

	it('keeps only the Claude dashboard link below subscription usage', async () => {
		rateLimit.applySnapshot({
			windows: [{ type: 'five_hour', utilization: 80, resets_at: future() }],
			available: true, fetched_at: 100, attempted_at: null, last_error_kind: null,
			claude_source: { ...grokSource, id: 'claude_rate_limit_events', label: 'Claude Code rate-limit events',
				scope_label: 'Single plan window refreshed from the running session', collection: 'passive',
				support: 'response_metadata', support_label: 'Metadata on inference responses',
				dashboard_url: 'https://claude.ai/settings/usage', unavailable: [] },
		});
		await openPopover();
		expect(await openAccount('Claude')).not.toMatch(/Source:|Reports:|Last successful update:|Unofficial|Last attempt/);
		expect(screen.getByRole('link', { name: 'See all usage on claude.ai' }).getAttribute('href'))
			.toBe('https://claude.ai/settings/usage');
		// One link to the usage page, not a second "compare" link for Claude.
		expect(screen.queryByRole('link', { name: 'Compare on the provider dashboard' })).toBeNull();
	});
});

describe('ContextUsageBar — Antigravity in the list', () => {
	const agySource = {
		id: 'antigravity_usage', label: 'Antigravity CLI /usage', scope: 'subscription',
		scope_label: 'Subscription allowance', measure: 'subscription_allowance' as const,
		measure_label: 'Subscription allowance', collection: 'polled' as const,
		support: 'undocumented' as const, support_label: 'Undocumented',
		dashboard_url: 'https://antigravity.google/docs/faq', dashboard_label: 'Antigravity FAQ',
	};

	function applyAntigravity(
		windows: { type: string; label?: string | null; utilization: number; resets_at: string | null }[],
		overrides: Record<string, unknown> = {},
	) {
		rateLimit.applySnapshot({
			available: false,
			windows: [],
			providers: [{
				provider_id: 'agy-1',
				provider_name: 'Sample Antigravity',
				provider_type: 'antigravity',
				status: 'fresh',
				fetched_at: Date.now(),
				source_info: agySource,
				windows,
				credits: null,
				...overrides,
			}],
		});
	}

	it('shows the Gemini Models weekly % left, ignoring 5-hour, Claude/GPT and Argon buckets', async () => {
		applyAntigravity([
			{ type: 'antigravity_gemini-weekly', label: 'Gemini Models, weekly', utilization: 20, resets_at: future() },
			{ type: 'antigravity_gemini-5h', label: 'Gemini Models, 5-hour', utilization: 65, resets_at: future() },
			{ type: 'antigravity_3p-weekly', label: 'Claude and GPT models, weekly', utilization: 75, resets_at: future() },
			{ type: 'antigravity_3p-5h', label: 'Claude and GPT models, 5-hour', utilization: 90, resets_at: future() },
			{ type: 'antigravity_gemini-argon-wtu-weekly', label: 'Gemini 4 Argon, weekly', utilization: 100, resets_at: future() },
		]);
		await openPopover();
		expect(await allAccounts()).toEqual(['Antigravity 80% left']);
		expect(line('provider:agy-1').querySelector('.warning, .danger')).toBeNull();
	});

	it('picks the lowest remaining % when multiple split Gemini weekly windows exist', async () => {
		applyAntigravity([
			{ type: 'antigravity_gemini-pro-weekly', label: 'Gemini Pro, weekly', utilization: 30, resets_at: future() },
			{ type: 'antigravity_gemini-flash-weekly', label: 'Gemini Flash, weekly', utilization: 75, resets_at: future() },
			{ type: 'antigravity_gemini-pro-5h', label: 'Gemini Pro, 5-hour', utilization: 95, resets_at: future() },
			{ type: 'antigravity_3p-weekly', label: 'Claude and GPT models, weekly', utilization: 98, resets_at: future() },
		]);
		await openPopover();
		expect(await allAccounts()).toEqual(['Antigravity 25% left']);
		expect(line('provider:agy-1').querySelector('.warning')).not.toBeNull();
	});
});
