/**
 * ContextUsageBar — the accounts marked "In this chat": the plan or key the
 * chat runs on, and, on a plan, the paid API its tools last billed.
 */
import { render, cleanup } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import ContextUsageBar from './ContextUsageBar.svelte';
import { rateLimit, type ProviderUsageEntry, type ProviderUsageLinkEntry, type UsageSourceInfo } from '$lib/stores/rate-limit';
import { allAccounts, pressRing } from '$lib/test-stubs/usage-panel';
import type { PreferenceAdapter } from '$lib/services/preference-sync';
import type { ChatMessage } from '$lib/stores/types';

const mocks = vi.hoisted(() => {
	const state = {
		sessionId: 'sample-chat' as string | null,
		isStreaming: false,
		executionMode: null,
		modelOverride: null as string | null,
		liveProvider: null as string | null,
		messages: [] as unknown[],
		olderHistory: null as string | null,
		historyPartial: false,
		profile: null,
		contextUsed: null as number | null,
		totalTokensIn: 0,
		totalTokensOut: 0,
		totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0,
		liveContextUsage: null as Record<string, unknown> | null,
	};
	return {
		state,
		claudeAuth: { auth_kind: 'subscription' as 'subscription' | 'api' | null, plan_type: null as string | null },
		/** The install owning the chat; null is this one. */
		target: null as string | null,
		adapters: new Map<string, PreferenceAdapter>(),
		activeSession: {
			get current() {
				return state;
			},
			loadFullHistory: vi.fn(async () => true),
			subscribe(fn: (v: typeof state) => void) {
				fn(state);
				return () => {};
			},
		},
		getContextUsage: vi.fn(),
	};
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
vi.mock('$lib/constants/models', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, getClaudeAuth: () => mocks.claudeAuth };
});
vi.mock('$lib/stores/usage-target', () => {
	const store = (get: () => string | null) => ({
		get current() {
			return get();
		},
		subscribe(fn: (v: string | null) => void) {
			fn(get());
			return () => {};
		},
	});
	return { UNLISTED_OWNER: '__unlisted_owner__', usageTargetInstance: store(() => mocks.target), usageTargetDeviceName: store(() => null) };
});
vi.mock('$lib/api/sessions', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, getContextUsage: mocks.getContextUsage };
});

const T0 = Date.UTC(2026, 10, 23, 12, 0, 0);
const inHour = () => new Date(T0 + 3_600_000).toISOString();
const OPENAI_USAGE = 'https://platform.openai.com/usage';

const FAL: ProviderUsageEntry = {
	provider_id: 'fal-ai',
	provider_name: 'fal.ai',
	provider_type: 'fal',
	source: 'fal_balance',
	source_info: { id: 'fal_balance', dashboard_url: 'https://fal.ai/dashboard/billing' } as UsageSourceInfo,
	status: 'fresh',
	fetched_at: T0,
	windows: [],
	credits: { balance_remaining: 8.4, currency: 'USD' },
};
const KIMI_API: ProviderUsageEntry = {
	...FAL,
	provider_id: 'kimi-api',
	provider_name: 'Sample Kimi API',
	provider_type: 'kimi_balance',
	source: 'kimi_balance',
	source_info: { id: 'kimi_balance', dashboard_url: 'https://platform.kimi.ai/console/account' } as UsageSourceInfo,
	credits: { balance_remaining: 12.5, currency: 'USD' },
};
const OPENAI_LINK: ProviderUsageLinkEntry = {
	provider_id: 'sample-openai', provider_name: 'Sample OpenAI', provider_type: 'openai', kind: 'openai_api',
	note: 'Credit balance is shown only on the OpenAI Platform', dashboard_url: OPENAI_USAGE, subscription: false,
};

function snapshot() {
	rateLimit.applySnapshot({
		available: true,
		fetched_at: T0 / 1000,
		windows: [
			{ type: 'five_hour', utilization: 70, resets_at: inHour(), observed_at: T0 },
			{ type: 'seven_day', utilization: 40, resets_at: inHour(), observed_at: T0 },
		],
		providers: [FAL, KIMI_API],
		usage_links: [OPENAI_LINK],
	});
}

function falImage(): ChatMessage {
	return {
		id: 'tool-1', role: 'assistant', type: 'tool_use', content: '',
		toolName: 'mcp__ai-tools__generateImage', toolStatus: 'complete',
		toolResult: JSON.stringify({ status: 'completed', choice: { source: 'fal', account: 'fal-ai' }, result: { success: true } }),
	} as ChatMessage;
}

async function open() {
	render(ContextUsageBar);
	await pressRing();
}
/** The accounts the open panel marks as this chat's. */
async function marked() {
	await open();
	return (await allAccounts()).filter((row) => row.includes('In this chat')).map((row) => row.replace(' In this chat', ''));
}

beforeEach(() => {
	vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
	vi.setSystemTime(T0);
	vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
	localStorage.clear();
	mocks.adapters.get('context_usage_hidden_providers')?.apply(undefined);
	rateLimit.__resetForTests();
	Object.assign(mocks.state, { modelOverride: null, liveProvider: null, messages: [], olderHistory: null, historyPartial: false });
	mocks.activeSession.loadFullHistory.mockClear();
	mocks.claudeAuth = { auth_kind: 'subscription', plan_type: null };
	mocks.target = null;
	mocks.getContextUsage.mockReset();
	mocks.getContextUsage.mockResolvedValue({ available: false, reason: 'not_connected' });
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

describe('accounts in this chat', () => {
	it('are the plan it runs on and the fal balance an image was billed to', async () => {
		snapshot();
		mocks.state.messages = [falImage()];
		expect(await marked()).toEqual(['Claude 70% left', 'fal.ai $8.40 left']);
	});

	it.each([
		['a long chat', { olderHistory: 'available' }],
		['a compacted chat', { olderHistory: null }],
	])('looks for the last paid charge in the turns %s opened without, once per opening', async (_what, history) => {
		snapshot();
		Object.assign(mocks.state, history, { historyPartial: true });
		render(ContextUsageBar);
		expect(mocks.activeSession.loadFullHistory).not.toHaveBeenCalled();
		await pressRing();
		expect(mocks.activeSession.loadFullHistory).toHaveBeenCalledTimes(1);
		cleanup();
		// The phone: the copy behind its status line reads nothing, the Usage sheet's own does.
		const line = render(ContextUsageBar);
		await tick();
		expect(mocks.activeSession.loadFullHistory).toHaveBeenCalledTimes(1);
		line.unmount();
		render(ContextUsageBar, { inline: true });
		await tick();
		expect(mocks.activeSession.loadFullHistory).toHaveBeenCalledTimes(2);
	});

	it('loads nothing when the newest turns already name the charge', async () => {
		snapshot();
		Object.assign(mocks.state, { olderHistory: 'available', historyPartial: true, messages: [falImage()] });
		await open();
		expect(mocks.activeSession.loadFullHistory).not.toHaveBeenCalled();
	});

	it('include an unread xAI key the tools billed', async () => {
		rateLimit.applySnapshot({
			available: true, fetched_at: T0 / 1000, windows: [], providers: [FAL],
			usage_links: [{
				provider_id: 'sample-xai', provider_name: 'Sample xAI', provider_type: 'xai', kind: 'xai_api',
				note: 'No balance reading for this key', dashboard_url: 'https://console.x.ai/', subscription: false,
			}],
		});
		mocks.state.messages = [{
			...falImage(),
			toolResult: JSON.stringify({ status: 'completed', choice: { source: 'xai', account: 'sample-xai' } }),
		} as ChatMessage];
		// xAI keys carry the Grok brand.
		expect(await marked()).toEqual(['Claude —', 'Grok On dashboard']);
	});

	it('a fal charge on a chat another worker runs is not pinned to this worker\'s fal balance', async () => {
		snapshot();
		mocks.target = 'other-worker';
		mocks.state.messages = [falImage()];
		expect(await marked()).toEqual(['Claude 70% left']);
	});

	it('a fal model another worker ran is not pinned to this worker\'s fal balance, even on a local chat', async () => {
		const falOn = (worker: string): ChatMessage => ({
			...falImage(),
			toolResult: JSON.stringify({ status: 'completed', choice: { source: 'fal', account: 'fal-ai', worker } }),
		} as ChatMessage);
		// A networked install's payload: per-install snapshots plus its own ids.
		rateLimit.applySnapshot({
			available: true, fetched_at: T0 / 1000, windows: [], providers: [FAL, KIMI_API], usage_links: [],
			self_instance_id: 'install-here', self_device_id: 'device-here',
			snapshots: [{ instance_id: 'install-here', available: false, windows: [] }],
		});
		mocks.state.messages = [falOn('device-other')];
		expect(await marked()).toEqual([]);
		cleanup();
		// The same charge run on this worker names its balance.
		mocks.state.messages = [falOn('device-here')];
		expect(await marked()).toEqual(['fal.ai $8.40 left']);
		cleanup();
		// A fal-only tool names no worker: on a networked install the chat may
		// have moved here after it ran elsewhere, so it is not pinned.
		mocks.state.messages = [{
			...falImage(), toolName: 'mcp__ai-tools__editImage',
			toolResult: JSON.stringify({ success: true, provider_used: 'fal-ai' }),
		} as ChatMessage];
		expect(await marked()).toEqual([]);
	});

	it('a fal-only tool names this worker\'s fal balance only when the backend says it is on no network', async () => {
		// A standalone install reports its registry id as both ids; a network
		// member may too (INSTANCE_ID set to its device id). Only
		// self_networked tells them apart.
		const ids = (selfNetworked: boolean) => rateLimit.applySnapshot({
			available: true, fetched_at: T0 / 1000, windows: [], providers: [FAL, KIMI_API], usage_links: [],
			self_instance_id: 'install-here', self_device_id: 'install-here', self_networked: selfNetworked,
			snapshots: [{ instance_id: 'install-here', available: false, windows: [] }],
		});
		mocks.state.messages = [{
			...falImage(), toolName: 'mcp__ai-tools__editImage',
			toolResult: JSON.stringify({ success: true, provider_used: 'fal-ai' }),
		} as ChatMessage];
		ids(false);
		expect(await marked()).toEqual(['fal.ai $8.40 left']);
		cleanup();
		ids(true);
		expect(await marked()).toEqual([]);
	});

	it('Claude on a cloud provider (API auth, "Cloud") is a key, not a plan', async () => {
		mocks.claudeAuth = { auth_kind: 'api', plan_type: null };
		snapshot();
		await open();
		expect(await allAccounts()).toEqual(['Claude Cloud In this chat 70% left', 'fal.ai $8.40 left', 'OpenAI On dashboard', 'Sample Kimi API $12.50 left']);
		// Nothing is a plan, so nothing parts plans from keys.
		expect(document.querySelector('.pane hr')).toBeNull();
	});

	it('are only the key of a chat that runs on one, not a tool account or a plan', async () => {
		snapshot();
		mocks.state.liveProvider = 'kimi-api';
		mocks.state.messages = [falImage()];
		expect(await marked()).toEqual(['Sample Kimi API $12.50 left']);
	});
});
