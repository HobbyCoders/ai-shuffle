/**
 * ContextUsageBar — how each usage state renders: fresh, stale (from the
 * backend, and a persisted "fresh" row that has aged), error, cooldown,
 * `providers: null`, a refresh in progress, and the Claude edge readings.
 * The clock is faked (Date + the popover's one-second tick) so countdowns
 * and ageing are deterministic.
 */
import { render, cleanup } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ContextUsageBar from './ContextUsageBar.svelte';
import { rateLimit, type ProviderUsageEntry } from '$lib/stores/rate-limit';
import { allAccounts, hero, limits, metaLine, openAccount, panel, pressRing, text } from '$lib/test-stubs/usage-panel';
import type { PreferenceAdapter } from '$lib/services/preference-sync';
import { api } from '$lib/api/client';
import { hydrateModelRegistry } from '$lib/constants/models';

const mocks = vi.hoisted(() => {
	const DEFAULT = {
		sessionId: null as string | null,
		isStreaming: false,
		executionMode: null,
		modelOverride: null as string | null,
		profile: null,
		contextUsed: null as number | null,
		totalTokensIn: 0,
		totalTokensOut: 0,
		totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0,
		liveContextUsage: null as Record<string, unknown> | null,
	};
	type State = typeof DEFAULT;
	let val: State = { ...DEFAULT };
	const subs = new Set<(v: State) => void>();
	return {
		adapters: new Map<string, PreferenceAdapter>(),
		DEFAULT,
		activeSession: {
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
		},
		getContextUsage: vi.fn(),
		claudePlan: 'max' as string | null,
		claudeAuthKind: 'subscription' as 'subscription' | 'api',
		usageTarget: store<string | null>(null),
	};

	function store<T>(initial: T) {
		let value = initial;
		const fns = new Set<(v: T) => void>();
		return {
			subscribe(fn: (v: T) => void) {
				fn(value);
				fns.add(fn);
				return () => fns.delete(fn);
			},
			set(v: T) {
				value = v;
				fns.forEach((f) => f(value));
			},
		};
	}
});

vi.mock('$lib/services/preferences', () => ({
	preferenceSync: {
		register: (key: string, adapter: PreferenceAdapter) => mocks.adapters.set(key, adapter),
		registerPrefix: vi.fn(),
		save: vi.fn(),
	},
}));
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
	return { ...actual, getClaudeAuth: () => ({ auth_kind: mocks.claudeAuthKind, plan_type: mocks.claudePlan }) };
});
vi.mock('$lib/stores/usage-target', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, usageTargetInstance: mocks.usageTarget };
});
vi.mock('$lib/stores/auth.svelte', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return {
		...actual,
		claudeAuthenticated: {
			subscribe(fn: (value: boolean) => void) {
				fn(true);
				return () => {};
			},
		},
	};
});

const T0 = Date.UTC(2026, 8, 25, 12, 0, 0);

function row(overrides: Partial<ProviderUsageEntry> & { provider_id: string }): ProviderUsageEntry {
	return {
		provider_name: overrides.provider_id,
		provider_type: 'openrouter',
		status: 'fresh',
		fetched_at: T0,
		windows: [],
		credits: null,
		...overrides,
	};
}

function snapshot(providers: ProviderUsageEntry[] | null, extra: Record<string, unknown> = {}) {
	rateLimit.applySnapshot({ available: false, windows: [], providers, ...extra });
}

async function open() {
	render(ContextUsageBar);
	await pressRing();
}

beforeEach(() => {
	vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
	vi.setSystemTime(T0);
	// Reduced motion: usage numbers render without the flip animation.
	vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
	localStorage.clear();
	mocks.adapters.get('context_usage_hidden_providers')?.apply(undefined);
	rateLimit.__resetForTests();
	mocks.activeSession.set({ ...mocks.DEFAULT });
	mocks.claudePlan = 'max';
	mocks.claudeAuthKind = 'subscription';
	mocks.usageTarget.set(null);
	mocks.getContextUsage.mockReset();
	mocks.getContextUsage.mockResolvedValue({ available: false, reason: 'not_connected' });
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

describe('provider rows', () => {
	it('error: one provider’s failure is labelled and the others still render', async () => {
		snapshot([
			row({ provider_id: 'Broken', provider_type: 'grok', status: 'unavailable', fetched_at: null, last_error_kind: 'billing_access_denied' }),
			row({ provider_id: 'Router', credits: { limit_remaining: 2 } }),
		]);
		await open();
		// Grok rows carry the brand name.
		expect(await openAccount('Grok')).toContain('Billing access required');
		expect(await openAccount('Router')).toContain('Left on this key $2.00');
	});

	it('providers: null keeps the rows already shown', async () => {
		snapshot([row({ provider_id: 'Router', credits: { limit_remaining: 2 } })]);
		snapshot(null);
		await open();
		expect(await openAccount('Router')).toContain('Left on this key $2.00');
	});

	it('refreshing: progressive rows render while the pass is still running', async () => {
		snapshot([row({ provider_id: 'Router', credits: { limit_remaining: 2 } })], { provider_refreshing: true });
		await open();
		await openAccount('Router');
		snapshot([row({ provider_id: 'Router', credits: { limit_remaining: 3 } })], { provider_refreshing: true });
		await vi.advanceTimersByTimeAsync(0);
		expect(text(panel())).toContain('Left on this key $3.00');
	});
});

describe('Claude rows', () => {
	it('a nearly exhausted window reads 1% left, and a passed reset says so', async () => {
		rateLimit.applySnapshot({
			available: true,
			fetched_at: T0 / 1000,
			windows: [
				{ type: 'five_hour', utilization: 0.4, resets_at: '2026-09-25T13:00:00' },
				{ type: 'seven_day', utilization: 30, resets_at: String(Math.floor(T0 / 1000) - 60) },
			],
		});
		await open();
		await openAccount('Claude');
		// Zone-less reset is UTC: one hour from T0 in every browser zone. The
		// weekly window reset: refilled, not its pre-reset 30%.
		expect(limits()).toEqual(['5-hour limit: 1% left, resets in 1h 0m', 'Weekly (all models): 100% left, reset since the last report']);
	});

	it('a live event from the session’s own turn updates the open panel', async () => {
		rateLimit.applySnapshot({ available: true, fetched_at: T0 / 1000, windows: [
			{ type: 'five_hour', utilization: 80, resets_at: String(Math.floor(T0 / 1000) + 3600) },
		] });
		await open();
		expect(hero()).toContain('80% left');
		rateLimit.applyLiveEvent({ rate_limit_type: 'five_hour', utilization: 0.35, resets_at: String(Math.floor(T0 / 1000) + 3600) });
		await vi.advanceTimersByTimeAsync(0);
		expect(hero()).toContain('65% left');
	});
});

describe('plans without a 5-hour window', () => {
	const ago = (sec: number) => String(Math.floor(T0 / 1000) - sec);
	const ahead = (sec: number) => String(Math.floor(T0 / 1000) + sec);
	const claudeWindows = (fiveHourResetsAt: string) => [
		{ type: 'five_hour', utilization: 64, resets_at: fiveHourResetsAt, observed_at: T0 - 172_800_000 },
		{ type: 'seven_day', utilization: 58, resets_at: ahead(5 * 86_400), observed_at: T0 },
	];

	it('Claude Ultra: a rolled-over 5-hour window is hidden and the weekly window leads', async () => {
		mocks.claudePlan = 'ultra';
		rateLimit.applySnapshot({ available: true, fetched_at: T0 / 1000, windows: claudeWindows(ago(2 * 86_400)) });
		await open();
		expect(hero()).toContain('58% left Weekly limit');
		await openAccount('Claude');
		expect(limits()).toEqual(['Weekly (all models): 58% left, resets in 5d 0h']);
	});

	it('Claude Ultra: a live 5-hour window is still shown, first, and leads', async () => {
		mocks.claudePlan = 'ultra';
		rateLimit.applySnapshot({ available: true, fetched_at: T0 / 1000, windows: [
			{ type: 'seven_day', utilization: 58, resets_at: ahead(5 * 86_400), observed_at: T0 },
			{ type: 'five_hour', utilization: 72, resets_at: ahead(3600), observed_at: T0 },
		] });
		await open();
		expect(hero()).toContain('72% left 5-hour limit, resets in 1h 0m');
		await openAccount('Claude');
		expect(limits().map((limit) => limit.split(':')[0])).toEqual(['5-hour limit', 'Weekly (all models)']);
	});

	it('the Ultra plan applies to this install only: another device keeps its 5-hour row', async () => {
		mocks.claudePlan = 'ultra';
		mocks.usageTarget.set('office-pc');
		rateLimit.applySnapshot({
			available: true, windows: [], self_instance_id: 'self',
			snapshots: [
				{ instance_id: 'self', available: false, fetched_at: T0 / 1000, windows: [] },
				{ instance_id: 'office-pc', device_name: 'Office PC', available: true, fetched_at: T0 / 1000, windows: claudeWindows(ago(2 * 86_400)) },
			],
		});
		await open();
		await openAccount('Claude');
		expect(limits()[0]).toBe('5-hour limit: 100% left, reset since the last report');
	});

	/** A chat on another device, signed in to the same Claude account as this install. */
	function sharedAccount() {
		mocks.usageTarget.set('office-pc');
		const weekly = { type: 'seven_day', utilization: 72, resets_at: ago(-5 * 86_400), observed_at: T0 };
		rateLimit.applySnapshot({
			available: true, windows: [], self_instance_id: 'self',
			snapshots: [
				{ instance_id: 'self', available: true, account_key: 'acct', windows: [] },
				{ instance_id: 'office-pc', device_name: 'Office PC', available: true, account_key: 'acct', windows: [weekly] },
			],
			accounts: [{ account_key: 'acct', instance_ids: ['self', 'office-pc'], available: true, fetched_at: T0,
				windows: [{ ...weekly, instance_id: 'office-pc', device_name: 'Office PC' }] }],
		});
	}

	it('another device on the same Claude account shows the plan, and the line below names the device', async () => {
		mocks.claudePlan = 'ultra';
		sharedAccount();
		await open();
		await openAccount('Claude Ultra');
		expect(limits()).toEqual(['Weekly (all models): 72% left, resets in 5d 0h']);
		expect(metaLine()).toBe('Checked just now, from Office PC');
	});

	it('this install on a cloud provider does not make another device’s plan read "Cloud"', async () => {
		mocks.claudePlan = null;
		mocks.claudeAuthKind = 'api';
		sharedAccount();
		await open();
		expect((await allAccounts())[0]).toMatch(/^Claude Office PC .*72% left$/);
	});

	const chatgpt = (plan_type: string, windows: ProviderUsageEntry['windows']) => row({
		provider_id: `codex-${plan_type}`, provider_type: 'chatgpt', plan_type, windows,
	});

	it('a legacy Codex row (registry type custom, auth_mode chatgpt) on Pro follows the same rule', async () => {
		const registry = (providers: unknown[]) => {
			const get = vi.spyOn(api, 'get').mockResolvedValue({ models: [], default: null, providers, claude: { auth_kind: 'subscription', plan_type: 'max' } });
			return hydrateModelRegistry().finally(() => get.mockRestore());
		};
		await registry([{
			id: 'codex-legacy', name: 'Codex', provider_type: 'custom', auth_mode: 'chatgpt',
			auth_kind: 'subscription', plan_type: 'pro', models: [],
		}]);
		try {
			snapshot([row({
				provider_id: 'codex-legacy', provider_type: 'chatgpt', plan_type: 'pro',
				windows: [
					{ type: 'five_hour', utilization: 90, resets_at: ago(3600) },
					{ type: 'seven_day', utilization: 12, resets_at: ahead(5 * 86_400) },
				],
			})]);
			await open();
			await openAccount('Codex');
			// Subscription windows read as quota left, like a `chatgpt` row.
			expect(limits()).toEqual(['Weekly (all models): 88% left, resets in 5d 0h']);
		} finally {
			await registry([]);
		}
	});

	it('ChatGPT Plus keeps the 5-hour placeholder', async () => {
		snapshot([chatgpt('plus', [{ type: 'seven_day', utilization: 40, resets_at: ahead(5 * 86_400) }])]);
		await open();
		await openAccount('OpenAI');
		expect(limits()).toEqual(['5-hour limit: not reported yet', 'Weekly (all models): 60% left, resets in 5d 0h']);
	});
});
