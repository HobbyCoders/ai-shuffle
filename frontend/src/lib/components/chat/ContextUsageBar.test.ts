/**
 * ContextUsageBar — render + interaction behaviour for the MERGED pill.
 *
 * One glass pill (context-window ring only) opens ONE popover with two
 * sections: the always-shown context-window breakdown and the resolved
 * install's plan usage limits. The pill is ALWAYS visible; the limits section
 * shows the resolved bucket's windows, or "No usage data yet" when empty.
 *
 * The `rateLimit` store is a singleton; each test resets it via
 * `__resetForTests` and clears localStorage between tests.
 */
import { render, fireEvent, waitFor, screen } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ContextUsageBar from './ContextUsageBar.svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { contextReading } from '$lib/stores/context-reading';
import { rateLimit } from '$lib/stores/rate-limit';
import { usageSections } from '$lib/stores/expansion-preferences';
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
		historyPartial: false,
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

/** Both usage groups open, so each test reads the sections inside them. */
const GROUPS_OPEN = { 'group:subscriptions': true, 'group:api': true };

const future = () => new Date(Date.now() + 3_600_000).toISOString();
const past = () => new Date(Date.now() - 1_000).toISOString();

function openPopover(container: HTMLElement) {
	const pill = container.querySelector('.usage-indicator') as HTMLButtonElement;
	return fireEvent.click(pill);
}

beforeEach(() => {
	vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
	localStorage.clear();
	mocks.adapters.get('context_breakdown_open')!.apply(undefined);
	mocks.adapters.get('context_usage_sections')!.apply(GROUPS_OPEN);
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

describe('ContextUsageBar — collapsed Claude row and passed resets', () => {
	function threeLimits(fableReset: string) {
		rateLimit.applySnapshot({
			available: true,
			windows: [
				{ type: 'five_hour', utilization: 90, resets_at: future(), observed_at: Date.now() },
				{ type: 'seven_day', utilization: 60, resets_at: future(), observed_at: Date.now() },
				{ type: 'seven_day_overage_included', utilization: 19, resets_at: fableReset,
					observed_at: Date.now() - 6 * 86_400_000 },
			],
		});
	}

	function rowFor(container: HTMLElement, label: string) {
		return Array.from(container.querySelectorAll('.popover-row')).find(
			(el) => el.querySelector('.row-label')?.textContent === label,
		) as HTMLElement | undefined;
	}

	it('collapsed summary is the 5-hour window, not the lowest limit; expanded keeps all three', async () => {
		threeLimits(new Date(Date.now() + 2 * 86_400_000).toISOString());
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(rowFor(container, '5-hour limit')?.querySelector('.row-pct')?.textContent).toBe('90% left');
		expect(rowFor(container, 'Weekly (all models)')?.querySelector('.row-pct')?.textContent).toBe('60% left');
		expect(rowFor(container, 'Fable 5 limit')?.querySelector('.row-pct')?.textContent).toBe('19% left');
		await fireEvent.click(container.querySelector('[aria-label="Plan usage limits — collapse"]')!);
		expect(container.querySelector('.sec-summary')?.textContent).toBe('90% left');
	});
});

describe('ContextUsageBar — immediate usage numbers', () => {
	it.each([false, true])('shows current values on reopen and live updates without flipping (expanded=%s)', async (expanded) => {
		usageSections.set({ ...GROUPS_OPEN, plan: expanded, 'provider:credits': expanded, 'provider:codex': expanded });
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.textContent).toContain('24% left');
		expect(container.textContent).toContain('$22.91 left');
		expect(container.textContent).toContain('60% left');
		await openPopover(container);
		snapshot(21.50);
		snapshot(20.44, 50);
		rateLimit.applyLiveEvent({ rate_limit_type: 'five_hour', utilization: 0.82, resets_at: future() });
		await openPopover(container);
		expect(container.textContent).toContain('18% left');
		expect(container.textContent).toContain('$20.44 left');
		expect(container.textContent).toContain('50% left');
		expect(container.textContent).not.toContain('24% left');
		expect(container.textContent).not.toContain('$22.91 left');
		expect(container.querySelector('[class*="usage-flip"], .usage-number')).toBeNull();

		// A refresh landing while open must also show the new reading immediately.
		snapshot(19.25, 55);
		await tick();
		expect(container.textContent).toContain('$19.25 left');
		expect(container.textContent).toContain('45% left');
		expect(container.textContent).not.toContain('$20.44 left');
		expect(container.querySelector('[class*="usage-flip"], .usage-number')).toBeNull();
		expect(localStorage.getItem('aihub.usageLastShown.v1')).toBeNull();
	});
});

describe('ContextUsageBar — popover positioning', () => {
	it('updates mounted expansion controls from remote preferences without closing the popover or echoing', async () => {
		rateLimit.applySnapshot({ available: true, windows: [] });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		mocks.adapters.get('context_breakdown_open')!.apply(false);
		mocks.adapters.get('context_usage_sections')!.apply({ ...GROUPS_OPEN, plan: false });
		await waitFor(() => expect(container.querySelector('.ctx-header')?.getAttribute('aria-expanded')).toBe('false'));
		expect(container.querySelector('.usage-popover')).not.toBeNull();
		expect(container.querySelector('.sec-header')?.getAttribute('aria-expanded')).toBe('false');
		expect(mocks.save).not.toHaveBeenCalled();
		mocks.adapters.get('context_breakdown_open')!.apply(undefined);
		mocks.adapters.get('context_usage_sections')!.apply(GROUPS_OPEN);
		await waitFor(() => expect(container.querySelector('.ctx-header')?.getAttribute('aria-expanded')).toBe('true'));
		expect(container.querySelector('.sec-header')?.getAttribute('aria-expanded')).toBe('true');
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
	const headerValue = (container: HTMLElement) =>
		container.querySelector('.ctx-value')?.textContent?.replace(/\s+/g, ' ').trim();

	it('shows a saved 200k window on a 1M-capable model as 200k everywhere', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', modelOverride: 'fable', contextWindowChoice: 'standard' });
		const { container } = render(ContextUsageBar);
		expect(pillOf(container).getAttribute('title')).toContain('0 / 200k tokens');
		await openPopover(container);
		expect(headerValue(container)).toBe('0 / 200k (0%)');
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
		await openPopover(container);
		expect(headerValue(container)).toBe('100k / 200k (50%)');
		const free = Array.from(container.querySelectorAll('.breakdown-row')).find((row) =>
			row.querySelector('.breakdown-label')?.textContent?.trim() === 'Free space');
		expect(free?.querySelector('.breakdown-value')?.textContent).toContain('100k');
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		await waitFor(() => expect(headerValue(container)).toBe('300k / 1M (30%)'));
		expect(container.querySelector('.ctx-next')?.textContent).toBe('This turn uses 1M · 200k from the next turn');
		expect(pillOf(container).getAttribute('title')).toContain('200k from the next turn');

		// The turn ends: the next one runs at 200k, which 300k no longer fits.
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: false });
		await waitFor(() => expect(headerValue(container)).toBe('300k / 200k (over limit)'));
		expect(container.querySelector('.ctx-next')).toBeNull();
		expect(container.querySelector('.ctx-pct')?.classList.contains('danger')).toBe(true);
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

		const sheet = render(ContextUsageBar, { props: { inline: true } });
		await waitFor(() => expect(headerValue(sheet.container)).toBe('80k / 200k (40%)'));
		await tick();
		expect(headerValue(sheet.container)).toBe('80k / 200k (40%)');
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
		await openPopover(container);
		expect(headerValue(container)).toBe('50k / 200k (25%)');
		expect(container.querySelector('.ctx-next')).toBeNull();
	});
});

describe('ContextUsageBar — native vendor meters', () => {
	// A check that ran and was refused, and one that could not be completed,
	// read differently; neither says "Not checked yet".
	it.each([
		{ kind: 'billing_access_denied', credits: 'Balance unavailable for this key', meta: 'Key refused 5m ago', summary: 'Balance unavailable' },
		{ kind: 'unavailable', credits: 'Balance unavailable right now', meta: 'Check failed 5m ago', summary: 'Check failed' },
		{ kind: 'timeout', credits: 'Balance unavailable right now', meta: 'Check failed 5m ago', summary: 'Check failed' },
	] as const)('Kimi balance with no reading after a $kind check', async ({ kind, credits, meta, summary }) => {
		rateLimit.applySnapshot({ windows: [], available: false, providers: [
			{ provider_id: 'kimi-key', provider_type: 'kimi_balance', provider_name: 'Kimi', status: 'unavailable',
				last_error_kind: kind, last_attempt_at: Date.now() - 5 * 60_000 },
		] });
		const { container, getByRole } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.usage-credits')?.textContent).toBe(credits);
		expect(container.querySelector('.usage-meta-text')?.textContent).toBe(meta);
		expect(container.textContent).not.toContain('Not checked yet');
		expect(container.textContent).not.toContain('Billing access required');
		await fireEvent.click(getByRole('button', { name: 'Kimi usage — collapse' }));
		expect(container.querySelector('.sec-summary')?.textContent).toBe(summary);
	});

	it.each([
		{ kind: 'billing_access_denied', meta: 'Key refused 5m ago' },
		{ kind: 'unavailable', meta: 'Check failed 5m ago' },
	] as const)('MiniMax plan with no reading after a $kind check', async ({ kind, meta }) => {
		rateLimit.applySnapshot({ windows: [], available: false, providers: [
			{ provider_id: 'minimax-plan', provider_type: 'minimax_plan', provider_name: 'MiniMax', status: 'unavailable',
				last_error_kind: kind, last_attempt_at: Date.now() - 5 * 60_000 },
		] });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.usage-meta-text')?.textContent).toBe(meta);
		expect(container.querySelector('.provider-status')).toBeNull();
		expect(container.textContent).not.toContain('Not checked yet');
		expect(container.textContent).not.toContain('Billing access required');
	});

	// "Not checked yet" appears, in the text or the tooltip, only when no check
	// has been recorded. Every error kind the backend writes, with nothing
	// read yet, says how the check ended.
	const KINDS = ['billing_access_denied', 'missing_credentials', 'timeout', 'unavailable', 'unsupported'] as const;
	const GUIDANCE: Record<string, string> = {
		missing_credentials: 'Sign in to view usage',
		unsupported: 'Not supported for this credential; polling paused',
	};
	const keyRead = (kind: string) => kind === 'billing_access_denied' ? 'Key refused 5m ago' : 'Check failed 5m ago';

	it('keeps the last good reading and its check time after a failed refresh', async () => {
		const fetched = Date.now() - 3 * 3_600_000;
		rateLimit.applySnapshot({ windows: [], available: false, providers: [
			{ provider_id: 'kimi-key', provider_type: 'kimi_balance', provider_name: 'Kimi', status: 'stale',
				last_error_kind: 'unavailable', fetched_at: fetched, last_attempt_at: Date.now() - 60_000,
				credits: { balance_remaining: 7.25, currency: 'USD' } },
		] });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.usage-credits')?.textContent).toBe('$7.25 left');
		expect(container.querySelector('.usage-meta-text')?.textContent).toBe('Checked 3h ago');
	});
});

describe('ContextUsageBar — context breakdown', () => {
	it('renders one segment per in-bar category, excluding Free space AND Output tokens (breakdown expanded)', async () => {
		mocks.activeSession.set({
			...mocks.DEFAULT,
			sessionId: 's1',
			contextUsed: 100_000,
			totalTokensIn: 20_000,
			totalTokensOut: 5_000,
			totalCacheCreationTokens: 30_000,
			totalCacheReadTokens: 50_000,
		});
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.ctx-header')?.getAttribute('aria-expanded')).toBe('true');

		const segs = Array.from(container.querySelectorAll('.ctx-seg'));
		// Input + cacheRead + cacheCreation segments only. Output tokens are
		// session-cumulative and NOT part of totalUsed, so — unlike Free space,
		// which is the bare track — it renders no segment at all.
		expect(segs.length).toBe(3);
		// The rows still include both Output tokens and Free space (5 category rows
		// total, plus the trailing Model row), but neither is a segment.
		expect(container.querySelectorAll('.breakdown-row:not(.model-row)').length).toBe(5);
		// Segment widths (as fractions of contextMax) sum to the same total the
		// header reports — the bar-sum invariant.
		const contextMax = 1_000_000; // default model (sonnet) is natively 1M
		const segTokens = Math.round(
			segs.reduce(
				(sum, s) => sum + (parseFloat((s as HTMLElement).style.width) / 100) * contextMax,
				0
			)
		);
		expect(segTokens).toBe(20_000 + 50_000 + 30_000); // input + cacheRead + cacheCreation
		expect(segTokens).toBe(100_000); // === totalUsed / the header total
	});

	it('retries a failed session read on popover open without refetching a loaded breakdown', async () => {
		mocks.getContextUsage.mockRejectedValueOnce(new Error('offline'));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1' });
		const { container } = render(ContextUsageBar);
		await waitFor(() => expect(mocks.getContextUsage).toHaveBeenCalledTimes(1));
		await tick();
		mocks.getContextUsage.mockResolvedValue({
			available: true, source: 'persisted', usage: {
				categories: [{ name: 'Retry messages', tokens: 10_000, color: '#333' }],
				totalTokens: 10_000, maxTokens: 200_000, rawMaxTokens: 200_000,
				percentage: 5, model: 'claude-x', isAutoCompactEnabled: true,
			},
		});
		await openPopover(container);
		await waitFor(() => expect(container.textContent).toContain('Retry messages'));
		expect(mocks.getContextUsage).toHaveBeenCalledTimes(2);
		await fireEvent.keyDown(document, { key: 'Escape' });
		await openPopover(container);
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);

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
		await waitFor(() => expect(sheet.container.textContent).toContain('Shared messages'));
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

		await openPopover(container);
		const planPct = container.querySelector('.popover-row .row-pct') as HTMLElement;
		expect(planPct.textContent).toBe('2% left');
		expect(planPct.classList.contains('danger')).toBe(true);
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.ctx-header')).not.toBeNull();
		expect(Array.from(container.querySelectorAll('.section-device'), e => e.textContent)).toEqual(['OpenAI']);
		expect(container.textContent).toContain('70% left');
		expect(container.querySelectorAll('.popover-divider')).toHaveLength(1);
	});

	it('updates Claude visibility when credentials become available or are removed', async () => {
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		rateLimit.applySnapshot({ available: true, windows: [] });
		await waitFor(() => expect(container.querySelector('.section-device')?.textContent).toBe('Claude'));
		rateLimit.applySnapshot({ available: false, windows: [] });
		await waitFor(() => expect(container.querySelector('.popover-section')).toBeNull());
	});

	it('warns from low remaining Claude quota, not high remaining quota', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [{ type: 'five_hour', utilization: 9, resets_at: future() }],
		});
		const { container } = render(ContextUsageBar);
		await openPopover(container);

		const pct = container.querySelector('.popover-row .row-pct') as HTMLElement;
		expect(pct.textContent).toBe('9% left');
		expect(pct.classList.contains('danger')).toBe(true);
	});

	it('converts a live SDK used fraction into the remaining percentage', async () => {
		rateLimit.applyLiveEvent({
			status: 'allowed',
			rate_limit_type: 'five_hour',
			utilization: 0.25, // 25% of the window used → 75% left
			resets_at: future(),
		});
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.popover-row .row-pct')?.textContent).toBe('75% left');
	});

	it('shows a Claude window past its reset as refilled while it awaits another report', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [{ type: 'five_hour', utilization: 42, resets_at: past(), observed_at: Date.now() }],
		});
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.querySelector('.popover-row .row-pct')?.textContent).toBe('100% left');
		expect(container.textContent).not.toContain('resets in now');
		expect(container.querySelector('.popover-row .row-reset-inline')?.textContent?.trim()).toBe(
			'reset · awaiting next report'
		);
	});

	it('says when a stale Claude reading was checked in the meta line only, without "not live"', async () => {
		rateLimit.applySnapshot({
			available: true, windows: [], self_instance_id: 'self',
			snapshots: [{ instance_id: 'self', available: true, fetched_at: Date.now() - 2 * 86_400_000,
				windows: [{ type: 'five_hour', utilization: 42, resets_at: future(), observed_at: Date.now() - 2 * 86_400_000 }] }],
		});
		const { container, getByRole } = render(ContextUsageBar);
		await openPopover(container);
		const header = getByRole('button', { name: /Plan usage limits/ });
		expect(header.textContent).not.toMatch(/reported|Checked/i);
		expect(container.querySelector('.usage-meta-text')?.textContent).toBe('Checked 2d ago');
		expect(container.textContent).not.toMatch(/not live|Last reported/);
		// The figure stays the last report's.
		expect(container.querySelector('.popover-row .row-pct')?.textContent).toBe('42% left');
		// Collapsed, the header shows the figure, not the age.
		await fireEvent.click(header);
		expect(container.querySelector('.sec-summary')?.textContent).toBe('42% left');
		expect(header.textContent).not.toMatch(/reported|Checked/i);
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		// The weekly window is still two days old.
		expect(container.querySelector('.usage-meta-text')?.textContent).toBe('Checked 2d ago');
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
		const { container, getByRole } = render(ContextUsageBar);
		await openPopover(container);
		const header = getByRole('button', { name: /Plan usage limits/ });
		expect(header.textContent).not.toMatch(/unknown|Checked/);
		expect(container.querySelector('.usage-meta-text')?.textContent).toBe('Check time unknown');
		const rows = [...container.querySelectorAll('.popover-row')];
		const fable = rows.find((row) => row.textContent?.includes('Fable 5 limit'))!;
		// The value is shown as reported, not inverted.
		expect(fable.querySelector('.row-pct')?.textContent).toBe('64% left');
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		// A single section + reported row for the resolved (self) install only.
		expect(container.querySelectorAll('.popover-section').length).toBe(1);
		expect(container.querySelectorAll('.popover-row:not(.placeholder)').length).toBe(1);
		// Header is "Claude" + the resolved device name; the account email is never shown.
		expect(container.querySelector('.section-device')?.textContent).toBe('Claude');
		expect(container.textContent).toContain('Studio');
		expect(container.textContent).not.toContain('a@example.com');
		expect(container.textContent).not.toContain('Worker');
		expect(container.textContent).not.toContain('b@example.com');
		expect(container.querySelector('.popover-row .row-pct')?.textContent).toBe('12% left');
		expect(container.textContent).not.toContain('88%');
	});
});

describe('ContextUsageBar — provider usage (non-Claude)', () => {
	it('renders a provider section header + one row per window with the right label/percent', async () => {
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);

		// The Claude header always renders (self, empty windows → just "Claude").
		// Both are subscriptions, so they sort alphabetically: Claude first.
		expect(container.querySelectorAll('.popover-section').length).toBe(2);
		// A ChatGPT-subscription row displays under the OpenAI brand.
		const deviceLabels = Array.from(container.querySelectorAll('.section-device')).map(
			(e) => e.textContent
		);
		expect(deviceLabels).toEqual(['Claude', 'OpenAI']);
		// The only .section-account belongs to the provider header (Claude self is unlabeled).
		expect(container.querySelector('.section-account')?.textContent).toBe('PROLITE');

		// One row per provider window (the empty Claude section's placeholder
		// rows are not counted here).
		const rows = container.querySelectorAll('.popover-row:not(.placeholder)');
		expect(rows.length).toBe(2);
		expect(rows[0].querySelector('.row-label')?.textContent).toBe('5-hour limit');
		expect(rows[0].querySelector('.row-pct')?.textContent).toBe('70% left');
		expect(rows[1].querySelector('.row-label')?.textContent).toBe('Weekly (all models)');
		expect(rows[1].querySelector('.row-pct')?.textContent).toBe('88% left');
		// Each window row draws a bar fill sized to its percent.
		expect(rows[0].querySelector('.row-fill')).not.toBeNull();
	});

	it('shows one remaining account balance instead of a duplicate key-spend row', async () => {
        rateLimit.applySnapshot({ available: false, windows: [], providers: [
            { provider_id: 'or-key', provider_type: 'openrouter', provider_name: 'OpenRouter',
              credits: { usage: 3, limit: 10 }, source: 'OpenRouter key API', scope: 'This model key spend', fetched_at: 1000 },
            { provider_id: 'openrouter-account:or-key', provider_type: 'openrouter_account', provider_name: 'OpenRouter',
              credits: { balance_remaining: 20.75 }, source: 'OpenRouter management API', scope: 'Account credit ledger (USD)', fetched_at: 2000 }
        ] });
        const { container } = render(ContextUsageBar);
        await openPopover(container);
        // Key and account rows share the provider's name; only the balance row shows.
        expect(screen.getAllByRole('button', { name: 'OpenRouter usage — collapse' })).toHaveLength(1);
        expect(container.textContent).not.toContain('Source:');
        expect(container.textContent).not.toContain('Account credit ledger (USD)');
        expect(container.textContent).not.toContain('Last successful update:');
        expect(container.textContent).toContain('$20.75 left');
        expect(container.textContent).not.toContain('$3.00 used');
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);

		const labels = Array.from(container.querySelectorAll('.section-device')).map(
			(e) => e.textContent
		);
		const accounts = Array.from(container.querySelectorAll('.section-account:not(.provider-status)')).map(
			(e) => e.textContent
		);
		// Subscriptions A–Z (Claude, Grok, OpenAI), then API accounts A–Z,
		// ignoring case (fal.ai before OpenRouter). Claude is ordered by the
		// rule like any other provider, not pinned first.
		expect(labels).toEqual(['Claude', 'Grok', 'OpenAI', 'fal.ai', 'OpenRouter']);
		expect(accounts).toEqual(['SuperGrok', 'PROLITE', 'API', 'API']);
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.textContent).not.toContain('$0.00');
		expect(container.textContent).not.toContain('Credits: $');
	});

	it('renders a muted credits line and NO bar for a null-limit provider (OpenRouter-style)', async () => {
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			providers: [
				{
					provider_id: 'or-1',
					provider_name: 'OpenRouter',
					provider_type: 'openrouter',
					windows: [],
					credits: { usage: 3.1, limit_remaining: 6.9, unlimited: false },
				},
			],
		});
		const { container } = render(ContextUsageBar);
		await openPopover(container);

		// [0] is the always-present Claude header; [1] is the OpenRouter provider.
		const deviceLabels = Array.from(container.querySelectorAll('.section-device')).map(
			(e) => e.textContent
		);
		expect(deviceLabels).toEqual(['Claude', 'OpenRouter']);
		// Empty windows → no provider window rows and no bars; the only rows are
		// the empty Claude section's placeholders.
		expect(container.querySelectorAll('.popover-row:not(.placeholder)').length).toBe(0);
		expect(container.querySelectorAll('.row-bar').length).toBe(container.querySelectorAll('.popover-row.placeholder').length);
		// The credits line renders from usage / limit_remaining.
		expect(container.textContent).toContain('$6.90 left on this key');
	});

	it('collapsed credits-only provider (no windows) shows a compact credits summary on the header', async () => {
		// Persisted-collapsed before render so the header renders in its collapsed state.
		usageSections.set({ ...GROUPS_OPEN, 'provider:or-credits': false });
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			providers: [
				{
					provider_id: 'or-credits',
					provider_name: 'OpenRouter',
					provider_type: 'openrouter',
					windows: [],
					credits: { usage: 12.34, limit_remaining: 87.66, unlimited: false },
				},
			],
		});
		const { container } = render(ContextUsageBar);
		await openPopover(container);

		// No windows → no pct chip; the credits summary rides the collapsed header.
		const chip = container.querySelector('.sec-credits');
		expect(chip).not.toBeNull();
		expect(chip?.textContent).toBe('$87.66 left on this key');
		// It is a header summary, not a severity pct chip.
		expect(container.querySelector('.row-pct.sec-summary')).toBeNull();
		// Collapsed → the full body credits line is hidden.
		expect(container.querySelector('.usage-credits')).toBeNull();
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);

		// Balance outranks the key-scoped usage/limit_remaining pair.
		expect(container.textContent).toContain('$20.75 left');
		expect(container.textContent).not.toContain('$6.90 left on this key');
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		await waitFor(() =>
			expect(container.querySelector('.ctx-pct')?.textContent).toContain('20%')
		);

		mocks.activeSession.set({
			...mocks.activeSession.current,
			liveContextUsage: live(150_000),
		});
		await tick();
		expect(container.querySelector('.ctx-pct')?.textContent).toBe('(75%)');
		expect(container.querySelector('.ctx-pct')?.children).toHaveLength(0);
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		await waitFor(() =>
			expect(container.querySelector('.ctx-pct')?.textContent).toContain('10%')
		);

		// Streaming → idle is what triggers the refresh fetch.
		mocks.getContextUsage.mockResolvedValue({
			available: true,
			source: 'live',
			usage: live(180_000),
		});
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: false });
		await waitFor(() =>
			expect(container.querySelector('.ctx-pct')?.textContent).toContain('90%')
		);
	});

	// A long chat's short first load can land before the opening read, and its
	// older turns bring the same snapshot again later.
	it.each(['the snapshot', 'the opening read'])('ends on the measured number in a long chat when %s lands first', async (first) => {
		let land!: (value: unknown) => void;
		mocks.getContextUsage.mockReturnValue(new Promise((resolve) => (land = resolve)));
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', historyPartial: true });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		const shown = () => container.querySelector('.ctx-pct')?.textContent;
		const steps = [
			() => mocks.activeSession.set({ ...mocks.activeSession.current, liveContextUsage: live(20_000) }),
			() => land({ available: true, source: 'live', usage: live(24_000) }),
		];
		for (const step of first === 'the snapshot' ? steps : steps.reverse()) { step(); await new Promise((r) => setTimeout(r, 5)); }
		expect(shown()).toBe('(10%)');
		mocks.activeSession.set({ ...mocks.activeSession.current, historyPartial: false, liveContextUsage: live(20_000) });
		await tick();
		expect(shown()).toBe('(10%)');
	});

	it('keeps the turn-end reading when the older turns bring the last snapshot again', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, sessionId: 's1', isStreaming: true, historyPartial: true, liveContextUsage: live(20_000) });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		const shown = () => container.querySelector('.ctx-pct')?.textContent;
		await waitFor(() => expect(shown()).toBe('(10%)'));
		mocks.getContextUsage.mockResolvedValue({ available: true, source: 'live', usage: live(24_000) });
		mocks.activeSession.set({ ...mocks.activeSession.current, isStreaming: false });
		await waitFor(() => expect(shown()).toBe('(12%)'));
		mocks.activeSession.set({ ...mocks.activeSession.current, historyPartial: false, liveContextUsage: live(20_000) });
		await tick();
		expect(shown()).toBe('(12%)');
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
		const { container } = render(ContextUsageBar, { props: { showPercent: true } });
		const pill = container.querySelector('.usage-indicator')!;
		await waitFor(() =>
			expect(pill.getAttribute('aria-label')).toBe(
				'Context and usage — 12.3k tokens used, context window unknown'
			)
		);
		expect(pill.getAttribute('title')).toContain('context window unknown');
		expect(container.querySelector('.usage-ring')?.classList.contains('unknown')).toBe(true);
		expect(container.querySelector('.ring-progress')).toBeNull();
		expect(container.querySelector('.usage-percent')?.textContent).toBe('12.3k');
	});

	it('a null report keeps the unknown state rather than a fallback', async () => {
		unknownSession();
		mocks.getContextUsage.mockResolvedValue({ available: true, source: 'persisted', usage: report(9_000, null) });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		await waitFor(() => expect(container.querySelector('.ctx-value')?.textContent).toContain('9k used'));
		expect(container.querySelector('.ctx-unknown')).not.toBeNull();
	});

	it('the server-resolved bound gives the same model its percentage back', async () => {
		unknownSession();
		mocks.getContextUsage.mockResolvedValue({ available: true, source: 'persisted', usage: report(65_536, 131_072) });
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		await waitFor(() => expect(container.querySelector('.ctx-pct')?.textContent).toContain('50%'));
		expect(container.querySelector('.ctx-value')?.textContent).toContain('65.5k / 131.1k');
		expect(container.querySelector('.ctx-unknown')).toBeNull();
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
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		expect(container.textContent).not.toMatch(/Source:|Reports:|Last successful update:/);
		expect(container.textContent).not.toContain('Unofficial');
		expect(container.textContent).not.toContain('Last attempt');
		expect(screen.getByRole('link', { name: 'See all usage on claude.ai' }).getAttribute('href'))
			.toBe('https://claude.ai/settings/usage');
		// One link to the usage page, not a second "compare" link for Claude.
		expect(screen.queryByRole('link', { name: 'Compare on the provider dashboard' })).toBeNull();
	});
});

describe('ContextUsageBar — collapsed Antigravity summary', () => {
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

	function antigravitySummary(container: HTMLElement): HTMLElement | null {
		const section = Array.from(container.querySelectorAll('.popover-section'))
			.find((s) => s.querySelector('.section-device')?.textContent === 'Antigravity');
		return section?.querySelector<HTMLElement>('.sec-summary') ?? null;
	}

	it('shows the Gemini Models weekly % left when collapsed, ignoring 5-hour, Claude/GPT and Argon buckets', async () => {
		usageSections.set({ ...GROUPS_OPEN, 'provider:agy-1': false });
		applyAntigravity([
			{ type: 'antigravity_gemini-weekly', label: 'Gemini Models, weekly', utilization: 20, resets_at: future() },
			{ type: 'antigravity_gemini-5h', label: 'Gemini Models, 5-hour', utilization: 65, resets_at: future() },
			{ type: 'antigravity_3p-weekly', label: 'Claude and GPT models, weekly', utilization: 75, resets_at: future() },
			{ type: 'antigravity_3p-5h', label: 'Claude and GPT models, 5-hour', utilization: 90, resets_at: future() },
			{ type: 'antigravity_gemini-argon-wtu-weekly', label: 'Gemini 4 Argon, weekly', utilization: 100, resets_at: future() },
		]);
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		const summary = antigravitySummary(container)!;
		expect(summary.textContent).toBe('80% left');
		expect(summary.classList.contains('row-pct')).toBe(true);
		expect(summary.classList.contains('neutral')).toBe(true);
		expect(summary.classList.contains('warning')).toBe(false);
		expect(summary.classList.contains('danger')).toBe(false);
	});

	it('picks the lowest remaining % when multiple split Gemini weekly windows exist', async () => {
		usageSections.set({ ...GROUPS_OPEN, 'provider:agy-1': false });
		applyAntigravity([
			{ type: 'antigravity_gemini-pro-weekly', label: 'Gemini Pro, weekly', utilization: 30, resets_at: future() },
			{ type: 'antigravity_gemini-flash-weekly', label: 'Gemini Flash, weekly', utilization: 75, resets_at: future() },
			{ type: 'antigravity_gemini-pro-5h', label: 'Gemini Pro, 5-hour', utilization: 95, resets_at: future() },
			{ type: 'antigravity_3p-weekly', label: 'Claude and GPT models, weekly', utilization: 98, resets_at: future() },
		]);
		const { container } = render(ContextUsageBar);
		await openPopover(container);
		const summary = antigravitySummary(container)!;
		expect(summary.textContent).toBe('25% left');
		expect(summary.classList.contains('warning')).toBe(true);
		const button = container.querySelector('button[aria-label^="Antigravity"]') as HTMLButtonElement;
		const descId = button.getAttribute('aria-describedby');
		expect(descId).toBeTruthy();
		expect(document.getElementById(descId!)?.textContent).toBe('Gemini Flash, weekly: 25% left');
	});
});
