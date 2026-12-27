/**
 * What the phone says about the plan: the composer's line and the Usage sheet it
 * opens. Both speak of the account and quota that pay for this chat's next
 * message, or say nothing (docs/specs/usage-panel.md). The line gets what the
 * real sheet measures, and the resolver, the usage store and the model registry
 * are the real ones; only what the server and the chat itself say is staged.
 */
import { cleanup, render } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import ComposerLine from './ComposerLine.svelte';
import MobileComposerControlsSheet from './MobileComposerControlsSheet.svelte';
import type { ComposerSheetProps, ComposerUsageState } from '../composer-shell';
import { hydrateModelRegistry, setReadyProviders } from '$lib/constants/models';
import { rateLimit, type ProviderUsageEntry, type SnapshotInstance } from '$lib/stores/rate-limit';
import type { PreferenceAdapter } from '$lib/services/preference-sync';
import { allAccounts, hero, openAccount, panel, text, toMain } from '$lib/test-stubs/usage-panel';
import '$lib/test-stubs/composer-dom';

const mocks = vi.hoisted(() => {
	function store<T>(value: T) {
		const subs = new Set<(v: T) => void>();
		return {
			get current() { return value; },
			subscribe(fn: (v: T) => void) { fn(value); subs.add(fn); return () => subs.delete(fn); },
			set(next: T) { value = next; subs.forEach((fn) => fn(value)); },
		};
	}
	const CHAT = {
		sessionId: 'sample-chat' as string | null, isStreaming: false, modelOverride: null as string | null, contextWindowChoice: null,
		liveProvider: null as string | null, liveModel: null as string | null, liveRequestedModel: null as string | null,
		deviceIntent: null as { id: string; name: string } | null, worktreeIntent: 'local', worktreeMode: 'new', worktreeBranch: '',
		isRemote: undefined as boolean | undefined, ownerDeviceName: undefined as string | undefined, profile: null,
		messages: [] as unknown[], activeTasks: [], historyPartial: false, contextUsed: null, liveContextUsage: null,
		totalTokensIn: 0, totalTokensOut: 0, totalCacheCreationTokens: 0, totalCacheReadTokens: 0,
	};
	return {
		CHAT, get: vi.fn(), adapters: new Map<string, PreferenceAdapter>(),
		sessions: store<Record<string, unknown>[]>([]),
		chat: store(CHAT),
	};
});
vi.mock('$lib/services/preferences', () => ({ preferenceSync: {
	register: (key: string, adapter: PreferenceAdapter) => mocks.adapters.set(key, adapter), registerPrefix: vi.fn(), save: vi.fn(),
} }));
vi.mock('$lib/stores/active-session', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(), activeSession: Object.assign(mocks.chat, { loadFullHistory: vi.fn(async () => true) }),
}));
vi.mock('$lib/stores/app-data.svelte', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(), sessions: mocks.sessions,
}));
vi.mock('$lib/api/client', async (importOriginal) => {
	const actual = await importOriginal<{ api: object }>();
	return { ...actual, api: { ...actual.api, get: mocks.get } };
});
vi.mock('$lib/api/sessions', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(), getContextUsage: vi.fn(async () => ({ available: false })),
}));
vi.mock('$lib/stores/watches', async () => {
	const { writable } = await import('svelte/store');
	return { watches: { ...writable({ list: [], preferredWorkerId: null }), track: () => () => {} } };
});
vi.mock('$lib/stores/worker-presence', async () => {
	const { writable } = await import('svelte/store');
	return { workerInstalls: writable([{ is_self: true, device_name: 'Here' }]), refreshWorkerPresence: vi.fn(async () => {}) };
});
vi.mock('$app/navigation', () => ({ pushState: () => { throw new Error('No router in this component test'); } }));
// Only the Usage page is under test; the other pages' hosted components are not.
vi.mock('$lib/components/chat/ContextPillBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/settings/ModelPickerPanel.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

const T0 = Date.UTC(2026, 10, 23, 12);
const MIN = 60_000;
const at = (hours: number) => new Date(T0 + hours * 60 * MIN).toISOString();

// ── What the server and the chat say ─────────────────────────────────────
const chat = (over: Partial<typeof mocks.CHAT>) => mocks.chat.set({ ...mocks.CHAT, ...over });
/** The open chat runs on this worker, or on "Studio". */
const runsOn = (owner: string | null) =>
	mocks.sessions.set([{ id: 'sample-chat', instance_id: null, owner_device_id: owner, device_name: owner ? 'Studio' : null }]);
const toStudio = { sessionId: null, deviceIntent: { id: 'studio', name: 'Studio' } };

type Windows = Record<string, number>;
const claude = (id: string, left: Windows, over: Partial<SnapshotInstance> = {}): SnapshotInstance => ({
	instance_id: id, available: true, fetched_at: T0,
	windows: Object.entries(left).map(([type, utilization]) => ({ type, utilization, resets_at: at(type === 'five_hour' ? 2 : 90), observed_at: T0 })), ...over });
const self = (left: Windows) => claude('self', left, { device_id: 'dev_self' });
const studio = (left: Windows) => claude('studio', left, { device_id: 'dev_studio', device_name: 'Studio' });
const row = (over: Partial<ProviderUsageEntry> & { provider_id: string }): ProviderUsageEntry =>
	({ provider_name: over.provider_id, status: 'fresh', fetched_at: T0, windows: [], credits: null, ...over });
function readings(providers: ProviderUsageEntry[], snapshots: SnapshotInstance[] = [self({ five_hour: 80 })]) {
	rateLimit.applySnapshot({ available: true, windows: [], snapshots, self_instance_id: 'self', self_device_id: 'dev_self', providers });
}
async function registry(...providers: Record<string, unknown>[]) {
	mocks.get.mockResolvedValue({ models: [{ value: 'opus', label: 'Opus', family: 'opus' }], default: 'opus', legacy_map: {},
		claude: { auth_kind: 'subscription', plan_type: 'max' }, providers: providers.map((p) => ({ models: [], default_model: null, ...p })) });
	await hydrateModelRegistry();
}

/** The Antigravity agent reports what is used; these are what is left. */
const agy = (gemini: number, claudeAndGpt: [weekly: number, fiveHour: number]) => row({
	provider_id: 'agy', provider_type: 'antigravity', provider_name: 'Antigravity', windows: [
		{ type: 'antigravity_gemini-weekly', label: 'Gemini Models, weekly', utilization: 100 - gemini, resets_at: at(90) },
		{ type: 'antigravity_3p-weekly', label: 'Claude and GPT models, weekly', utilization: 100 - claudeAndGpt[0], resets_at: at(90) },
		{ type: 'antigravity_3p-5h', label: 'Claude and GPT models, 5-hour', utilization: 100 - claudeAndGpt[1], resets_at: at(2) },
	] });
const agyRow = (over: Record<string, unknown> = {}) => ({ id: 'agy', name: 'Antigravity', provider_type: 'antigravity',
	auth_mode: 'oauth-personal', auth_kind: 'subscription', plan_type: 'Personal', ...over });
const agyKey = agyRow({ auth_mode: 'gemini-api-key', auth_kind: 'api', plan_type: null });
const key = (id: string, dollars: number, over: Partial<ProviderUsageEntry> = {}) =>
	row({ provider_id: id, provider_type: 'openrouter', provider_name: 'OpenRouter', credits: { limit_remaining: dollars }, ...over });
const refused = { status: 'stale' as const, fetched_at: T0 - 3 * 1440 * MIN, last_error_kind: 'billing_access_denied' as const, last_attempt_at: T0 - 5 * MIN };
const account = row({ provider_id: 'openrouter-account:router', provider_type: 'openrouter_account', provider_name: 'OpenRouter', credits: { balance_remaining: 99 } });

// ── What the phone shows ─────────────────────────────────────────────────
const word = () => document.querySelector<HTMLElement>('[data-line="usage"]')!;
/** What the line says about the plan, or null. */
const warns = () => word().querySelector('.plan')?.textContent ?? null;
/** What the sheet leads with for this chat: the account, its figure and the quota it is of. */
const leads = () => hero().split(', ')[0];
/** The accounts marked as this chat's, with the figure each shows in the list. */
async function marked() {
	const rows = (await allAccounts()).filter((row) => row.includes('In this chat'));
	await toMain();
	return rows;
}

/** The composer's line, fed by the sheet as ChatInput feeds it, with the sheet open on Usage. */
let measured: ComposerUsageState | null = null;
let line: ReturnType<typeof render>;
async function phone() {
	line = render(ComposerLine, { newChat: false, sheetOpen: true, usage: null });
	const sheet: ComposerSheetProps = {
		open: true, sheet: 'usage', onClose: vi.fn(), modelOptions: [], modelValue: 'opus', modelLabel: 'Opus', onModelSelect: vi.fn(),
		contextChoice: 'standard', onContextChoiceSelect: vi.fn(), effortValue: null, permissionOptions: [], permissionValue: 'default', onPermissionSelect: vi.fn(),
		onUsageChange: (usage) => { measured = usage; },
	};
	render(MobileComposerControlsSheet, sheet);
	await settle();
}
async function settle() {
	for (let i = 0; i < 3; i++) await tick();
	await line.rerender({ usage: measured });
}
/** The same open phone, after the chat or the readings changed. */
async function then(change: () => void) {
	change();
	await settle();
}

beforeEach(async () => {
	vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
	vi.setSystemTime(T0);
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
	localStorage.clear();
	for (const adapter of mocks.adapters.values()) adapter.apply(undefined);
	rateLimit.__resetForTests();
	setReadyProviders(null);
	chat({});
	runsOn(null);
	await registry();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

describe('the plan of the chat, on the line and in the sheet it opens', () => {
	it('is the lowest quota the chat spends, from 10% down', async () => {
		readings([], [self({ five_hour: 60, seven_day: 6 })]);
		await phone();
		expect(warns()).toBe('Plan 6% left');
		expect(word().getAttribute('aria-label')).toBe('Usage, Plan 6% left');
		expect(leads()).toBe('Claude Max 6% left Weekly limit');
		await then(() => readings([], [self({ five_hour: 4, seven_day: 8 })]));
		expect(warns()).toBe('Plan 4% left');
		expect(leads()).toBe('Claude Max 4% left 5-hour limit');
		await then(() => readings([], [self({ five_hour: 11, seven_day: 60 })]));
		expect(warns()).toBeNull();
		// Above that the sheet leads as the desktop popover does, not with the lowest.
		await then(() => readings([], [self({ five_hour: 60, seven_day: 40 })]));
		expect(leads()).toBe('Claude Max 60% left 5-hour limit');
		await then(() => readings([], [self({ five_hour: 0, seven_day: 60 })]));
		expect(warns()).toBe('Plan used up');
		expect(await marked()).toEqual(['Claude Max In this chat 0% left']);
	});

	it.each([[10.4, null], [10.01, null], [10, 'Plan 10% left'], [9.6, 'Plan 10% left'], [9.4, 'Plan 9% left'], [0.3, 'Plan 1% left']])(
		'compares what is left before it is rounded: %s%%', async (left, said) => {
			readings([], [self({ five_hour: left, seven_day: 60 })]);
			await phone();
			expect(warns()).toBe(said);
			// The same for a provider that reports what is used, here a $10 key.
			await then(() => { chat({ liveProvider: 'router' }); readings([key('router', left / 10, { credits: { limit: 10, limit_remaining: left / 10 },
				windows: [{ type: 'credit_limit', utilization: (1 - left / 100) * 100, resets_at: at(9) }] })]); });
			expect(warns() !== null).toBe(said !== null);
		});

	it('leads with the lower of two quotas that round to the same number', async () => {
		readings([], [self({ five_hour: 5.4, seven_day: 4.6 })]);
		await phone();
		expect([warns(), leads()]).toEqual(['Plan 5% left', 'Claude Max 5% left Weekly limit']);
	});

	it('counts a weekly limit of the chat’s own model, and never another model’s', async () => {
		readings([], [self({ five_hour: 80, seven_day: 60, seven_day_opus: 5, seven_day_sonnet: 2 })]);
		chat({ modelOverride: 'opus' });
		await phone();
		expect(warns()).toBe('Plan 5% left');
		expect(leads()).toBe('Claude Max 5% left Weekly Opus');
		await then(() => chat({ modelOverride: 'haiku' }));
		expect(warns()).toBeNull();
		expect(leads()).toBe('Claude Max 80% left 5-hour limit');
	});

	it('is the picked worker’s while a new chat is unsent', async () => {
		readings([], [self({ five_hour: 6 }), studio({ five_hour: 80 })]);
		chat({ sessionId: null, modelOverride: 'opus' });
		await phone();
		expect([warns(), leads()]).toEqual(['Plan 6% left', 'Claude Max 6% left 5-hour limit']);
		await then(() => chat({ ...toStudio, modelOverride: 'opus' }));
		expect([warns(), leads()]).toEqual([null, 'Claude Studio 80% left 5-hour limit']);
		await then(() => readings([], [self({ five_hour: 80 }), studio({ five_hour: 6 })]));
		expect([warns(), leads()]).toEqual(['Plan 6% left', 'Claude Studio 6% left 5-hour limit']);
		expect(await marked()).toEqual(['Claude Studio In this chat 6% left']);
	});

	it('is not known for an Antigravity sign-in another worker keeps itself', async () => {
		await registry(agyRow());
		runsOn('dev_studio');
		readings([agy(5, [5, 5])], [self({ five_hour: 80 }), studio({ five_hour: 80 })]);
		chat({ modelOverride: 'prov:agy:gemini-3.8-flash' });
		await phone();
		expect(warns()).toBeNull();
		expect(leads()).toBe('Antigravity Personal Not reported Studio uses its own Google sign-in');
		expect(await marked()).toEqual(['Antigravity Personal In this chat Not reported']);
		expect(await openAccount('Antigravity')).toContain('Not reported from Studio');
		expect(text(panel())).not.toContain('5% left');
	});

	it('is the reading of an Antigravity API key on every worker', async () => {
		await registry(agyKey);
		runsOn('dev_studio');
		readings([agy(5, [80, 80])], [self({ five_hour: 80 }), studio({ five_hour: 80 })]);
		chat({ modelOverride: 'prov:agy:gemini-3.8-flash' });
		await phone();
		expect(warns()).toBe('Plan 5% left');
		expect(leads()).toBe('Antigravity 5% left Gemini Models');
	});

	it('is the Antigravity quota group of the chat’s model', async () => {
		await registry(agyRow());
		readings([agy(80, [40, 6])]);
		chat({ modelOverride: 'prov:agy:claude-opus-5-5' });
		await phone();
		expect(warns()).toBe('Plan 6% left');
		expect(leads()).toBe('Antigravity Personal 6% left Claude and GPT models');
		expect(await marked()).toEqual(['Antigravity Personal In this chat 6% left']);
		await then(() => chat({ modelOverride: 'prov:agy:gemini-3.8-flash' }));
		expect(warns()).toBeNull();
		// No group names this model, so no figure is its own.
		await then(() => { readings([agy(2, [2, 2])]); chat({ modelOverride: 'prov:agy:mystery-1' }); });
		expect(warns()).toBeNull();
		expect(await marked()).toEqual(['Antigravity Personal In this chat Not reported']);
	});

	it('is the active account’s once the one the chat is pinned to is switched off', async () => {
		await registry({ id: 'b', name: 'Second key', provider_type: 'openrouter', auth_kind: 'api', account_ids: ['a'] });
		chat({ liveProvider: 'a' });
		readings([key('a', 0), key('b', 12)]);
		await phone();
		expect(warns()).toBeNull();
		expect(leads()).toBe('Second key $12.00 left On this key');
		await then(() => readings([key('a', 12), key('b', 0)]));
		expect(warns()).toBe('Credits used up');
		expect(leads()).toBe('Second key $0.00 left On this key');
	});

	it.each([['used up when last read', key('router', 0, refused)], ['never read', key('router', 0, { ...refused, fetched_at: null, credits: null })]])(
		'is a refused key, not the figure it had (%s)', async (_, refusedKey) => {
			chat({ liveProvider: 'router' });
			readings([refusedKey]);
			await phone();
			expect(warns()).toBe('Key refused');
			expect(word().getAttribute('aria-label')).toBe('Usage, Key refused');
			expect(leads()).toMatch(/^OpenRouter Key refused/);
		});

	it('says nothing about a sign-in whose usage may not be read any more', async () => {
		await registry({ id: 'codex', name: 'ChatGPT', provider_type: 'chatgpt', auth_kind: 'subscription', plan_type: 'plus' });
		chat({ liveProvider: 'codex' });
		readings([row({ provider_id: 'codex', provider_type: 'chatgpt', plan_type: 'plus', ...refused,
			windows: [{ type: 'seven_day', utilization: 95, resets_at: at(48) }] })]);
		await phone();
		expect(warns()).toBeNull();
		expect(leads()).toMatch(/^OpenAI Plus Access refused/);
	});

	it('is the key’s, not the balance a management key reads beside it', async () => {
		chat({ liveProvider: 'router' });
		readings([key('router', 12, refused), account]);
		await phone();
		expect(warns()).toBe('Key refused');
		expect(leads()).toMatch(/^OpenRouter API Key refused/);
		// The key works again but has spent its own limit: the account's $99 cannot pay for it.
		await then(() => readings([key('router', 0), account]));
		expect(warns()).toBe('Credits used up');
		expect(leads()).toBe('OpenRouter API $0.00 left On this key');
		expect(await marked()).toEqual(['OpenRouter API In this chat $0.00 left']);
	});

	it('is a limited key’s dollars, from 10% of its limit down, until the limit starts over', async () => {
		// As the worker reports what is left of a $10 limit: dollars and a window.
		const limited = (left: number, hours: number) => key('router', left, { credits: { limit: 10, limit_remaining: left },
			windows: [{ type: 'credit_limit', utilization: 100 - left * 10, resets_at: at(hours) }] });
		chat({ liveProvider: 'router' });
		readings([limited(5, 9)]);
		await phone();
		expect([warns(), leads()]).toEqual([null, 'OpenRouter $5.00 left On this key']);
		await then(() => readings([limited(0.4, 9)]));
		expect([warns(), leads()]).toEqual(['Key $0.40 left', 'OpenRouter $0.40 left On this key']);
		expect(panel().querySelector('.hero .danger')).not.toBeNull();
		await then(() => readings([limited(0, 9)]));
		expect(warns()).toBe('Credits used up');
		// The dollars are the last period's now.
		await then(() => readings([limited(0, -1)]));
		expect([warns(), leads()]).toEqual([null, 'OpenRouter 100% left Credit limit']);
	});

	it('is not known when the request names no model for another worker', async () => {
		readings([], [self({ five_hour: 6 }), studio({ five_hour: 6 })]);
		chat(toStudio);
		await phone();
		expect(warns()).toBeNull();
		expect(hero()).toBe('Studio Not reported Depends on Studio’s default model');
		expect(await marked()).toEqual([]);
		await then(() => chat({ ...toStudio, modelOverride: 'opus' }));
		expect(warns()).toBe('Plan 6% left');
		expect(text(panel())).not.toContain('Depends on');
	});

	it('never falls back to this worker between the send and the new chat’s id', async () => {
		readings([], [self({ five_hour: 6 }), studio({ five_hour: 80 })]);
		chat({ sessionId: null, isRemote: true, ownerDeviceName: 'Studio', modelOverride: 'opus', messages: [{ id: 'm', role: 'user' }] });
		await phone();
		expect(warns()).toBeNull();
		expect(text(panel())).not.toContain('6% left');
		expect(await marked()).toEqual(['Claude Studio In this chat —']);
		expect(hero()).toContain('Not reported from Studio yet');
	});
});
