/**
 * Which account the desktop popover leads with: the one that pays for this
 * chat's next message, or a plain "not known", never another account's number.
 * The resolver, the usage store and the model registry are the real ones; only
 * what the server and the chat itself say is staged.
 */
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import ContextUsageBar from './ContextUsageBar.svelte';
import { quotaGroupFor } from './usage-account';
import { hydrateModelRegistry } from '$lib/constants/models';
import { rateLimit, type ProviderUsageEntry, type SnapshotInstance } from '$lib/stores/rate-limit';
import type { PreferenceAdapter } from '$lib/services/preference-sync';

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
		liveProvider: null as string | null, deviceIntent: null as { id: string; name: string } | null,
		isRemote: undefined as boolean | undefined, ownerDeviceName: undefined as string | undefined,
		messages: [] as unknown[], historyPartial: false, contextUsed: null, liveContextUsage: null,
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

const T0 = Date.UTC(2026, 10, 23, 12);
const MIN = 60_000;
const DAY = 1440 * MIN;
const at = (hours: number) => new Date(T0 + hours * 60 * MIN).toISOString();

const chat = (over: Partial<typeof mocks.CHAT>) => mocks.chat.set({ ...mocks.CHAT, ...over });
/** Ordinary chats on this worker, or on "Studio". */
const runsOn = (owner: string | null) =>
	mocks.sessions.set([{ id: 'sample-chat', instance_id: null, owner_device_id: owner, device_name: owner ? 'Studio' : null }]);

const claude = (id: string, left: number, over: Partial<SnapshotInstance> = {}): SnapshotInstance => ({
	instance_id: id, available: true, fetched_at: T0,
	windows: [{ type: 'five_hour', utilization: left, resets_at: at(2), observed_at: T0 }], ...over });
const SELF = claude('self', 80, { device_id: 'dev_self' });
const STUDIO = claude('studio', 5, { device_id: 'dev_studio', device_name: 'Studio' });
const row = (over: Partial<ProviderUsageEntry> & { provider_id: string }): ProviderUsageEntry =>
	({ provider_name: over.provider_id, status: 'fresh', fetched_at: T0, windows: [], credits: null, ...over });
function readings(providers: ProviderUsageEntry[] = [], snapshots: SnapshotInstance[] = [SELF]) {
	rateLimit.applySnapshot({ available: true, windows: [], snapshots, self_instance_id: 'self', self_device_id: 'dev_self', providers });
}
async function registry(...providers: Record<string, unknown>[]) {
	mocks.get.mockResolvedValue({ models: [{ value: 'opus', label: 'Opus', family: 'opus' }], default: 'opus', legacy_map: {},
		claude: { auth_kind: 'subscription', plan_type: 'max' }, providers: providers.map((p) => ({ models: [], default_model: null, ...p })) });
	await hydrateModelRegistry();
}

const text = (el: Element | null) => (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
const popover = () => screen.getByRole('dialog', { name: 'Context and usage' });
const hero = () => text(popover().querySelector('.hero'));
const line = (id: string) => popover().querySelector<HTMLButtonElement>(`[data-pane="${id}"]`)!;
const accountRows = () => Array.from(popover().querySelectorAll('.account'), text);
async function press(el: Element) {
	await fireEvent.click(el);
	await tick();
	await tick();
}
async function open() {
	render(ContextUsageBar);
	await press(screen.getByRole('button', { name: /^Context and usage/ }));
}
const phone = () => render(ContextUsageBar, { inline: true }).container;

beforeEach(async () => {
	vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
	vi.setSystemTime(T0);
	localStorage.clear();
	for (const adapter of mocks.adapters.values()) adapter.apply(undefined);
	rateLimit.__resetForTests();
	chat({});
	runsOn(null);
	await registry();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

describe('the worker a chat runs on', () => {
	it('is the one picked in "Runs on" while a new chat is unsent', async () => {
		chat({ sessionId: null });
		readings([], [SELF, STUDIO]);
		await open();
		expect(hero()).toContain('80% left');
		// The pick moves the open popover too, by install id or network device id.
		for (const id of ['studio', 'dev_studio']) {
			chat({ sessionId: null, deviceIntent: { id, name: 'Studio' } });
			await tick();
			expect(hero()).toContain('5% left');
			expect(hero()).not.toContain('80%');
		}
		chat({ sessionId: null, deviceIntent: { id: 'self', name: 'Here' } });
		await tick();
		expect(hero()).toContain('80% left');
	});

	it('says so when the picked worker has reported nothing, instead of this one’s number', async () => {
		chat({ sessionId: null, deviceIntent: { id: 'studio', name: 'Studio' } });
		readings([], [SELF]);
		await open();
		expect(hero()).toBe('Claude Studio No reading yet Not reported from Studio yet');
	});

	it('stays the other worker after sending, before its row is in the chat list', async () => {
		mocks.sessions.set([]);
		chat({ sessionId: 'just-sent', isRemote: true, ownerDeviceName: 'Studio' });
		readings([], [SELF, STUDIO]);
		await open();
		expect(hero()).not.toContain('80%');
		expect(hero()).toContain('Not reported from Studio yet');
		chat({ sessionId: 'just-sent', isRemote: false });
		await tick();
		expect(hero()).toContain('80% left');
	});

	it('leaves the phone page on this worker for an unsent or unlisted chat', async () => {
		readings([], [SELF, STUDIO]);
		mocks.sessions.set([]);
		for (const over of [{ sessionId: null, deviceIntent: { id: 'studio', name: 'Studio' } }, { sessionId: 'just-sent', isRemote: true }]) {
			chat(over);
			const page = phone();
			expect(text(page)).toContain('80% left');
			expect(text(page)).not.toContain('5% left');
			cleanup();
		}
	});
});

const AGY_WINDOWS = [
	{ type: 'antigravity_gemini-weekly', label: 'Gemini Models, weekly', utilization: 20, resets_at: at(90) },
	{ type: 'antigravity_gemini-5h', label: 'Gemini Models, 5-hour', utilization: 65, resets_at: at(2) },
	{ type: 'antigravity_3p-weekly', label: 'Claude and GPT models, weekly', utilization: 75, resets_at: at(90) },
	{ type: 'antigravity_3p-5h', label: 'Claude and GPT models, 5-hour', utilization: 90, resets_at: at(2) },
	{ type: 'antigravity_gemini-argon-wtu-weekly', label: 'Gemini 4 Argon, weekly', utilization: 100, resets_at: at(90) },
];
const AGY = row({ provider_id: 'agy', provider_type: 'antigravity', provider_name: 'Antigravity', windows: AGY_WINDOWS });
const agyRow = (over: Record<string, unknown> = {}) => ({ id: 'agy', name: 'Antigravity', provider_type: 'antigravity',
	auth_mode: 'oauth-personal', auth_kind: 'subscription', plan_type: 'Personal', ...over });

describe('an Antigravity chat', () => {
	it('on another worker says the reading is not that worker’s, for a sign-in each worker keeps itself', async () => {
		await registry(agyRow());
		runsOn('dev_studio');
		chat({ modelOverride: 'prov:agy:gemini-3.8-flash' });
		readings([AGY], [SELF, STUDIO]);
		await open();
		expect(hero()).toBe('Antigravity Personal Not reported Studio uses its own Google sign-in');
		await press(line('all'));
		expect(accountRows()).toContain('Antigravity Personal In this chat Not reported');
		await press(line('provider:agy'));
		expect(text(popover())).toContain('Not reported from Studio');
		expect(popover().textContent).not.toMatch(/%|Checked/);
	});

	it('on another worker keeps the reading of an API key, which every worker shares', async () => {
		await registry(agyRow({ auth_mode: 'gemini-api-key', auth_kind: 'api', plan_type: null }));
		runsOn('dev_studio');
		chat({ modelOverride: 'prov:agy:gemini-3.8-flash' });
		readings([AGY], [SELF, STUDIO]);
		await open();
		expect(hero()).toContain('80% left');
	});

	it.each([
		['claude-opus-5-5', '25% left Claude and GPT models, weekly', '5-hour 10% left'],
		['gpt-oss-120b', '25% left Claude and GPT models, weekly', '5-hour 10% left'],
		['gemini-3.8-flash', '80% left Gemini Models, weekly', '5-hour 35% left'],
		['gemini-4-argon', '0% left Gemini 4 Argon, weekly', null],
	])('leads with the quota its model %s spends', async (model, answer, second) => {
		await registry(agyRow());
		chat({ modelOverride: `prov:agy:${model}` });
		readings([AGY]);
		await open();
		expect(hero()).toContain(answer);
		expect(text(popover().querySelector('button.line:not(.account)')) || null).toBe(second);
	});

	it('uses the account’s own default model, and leads with no quota when none is known to cover the model', async () => {
		await registry(agyRow({ default_model: 'claude-opus-5-5' }));
		chat({ liveProvider: 'agy' });
		readings([AGY]);
		await open();
		expect(hero()).toContain('25% left Claude and GPT models');
		chat({ modelOverride: 'prov:agy:mystery-1' });
		await tick();
		expect(hero()).toBe('Antigravity Personal Not reported No limit reported for mystery-1');
	});

	it('keeps the Gemini weekly figure where it is not this chat’s account', async () => {
		await registry(agyRow());
		readings([AGY]);
		await open();
		await press(line('all'));
		expect(accountRows()).toContain('Antigravity Personal 80% left');
	});
});

describe('quotaGroupFor', () => {
	const groups = ['Gemini Models', 'Claude and GPT models', 'Gemini 4 Argon'];
	it('prefers the model’s own group, then its family’s, and never guesses', () => {
		expect(quotaGroupFor(groups, 'gemini-4-argon')).toBe('Gemini 4 Argon');
		expect(quotaGroupFor(groups, 'gemini-4-hydrogen', 'Gemini 4 Hydrogen')).toBe('Gemini Models');
		expect(quotaGroupFor(['Gemini 4 Argon'], 'gemini-3.8-flash')).toBeNull();
		// Its label names Argon, its id does not: either quota could be the one.
		expect(quotaGroupFor(groups, 'gemini-pro-orchestrator-g1-pro', 'Orchestrator (Argon)')).toBeNull();
		expect(quotaGroupFor(groups, null)).toBeNull();
	});
});

describe('a chat pinned to a switched-off account', () => {
	const key = (id: string, name: string, dollars: number) => row({ provider_id: id, provider_type: 'openrouter', provider_name: name, credits: { limit_remaining: dollars } });

	it('leads with the account of the slot that is on, which the worker runs and bills', async () => {
		await registry({ id: 'b', name: 'Second key', provider_type: 'openrouter', auth_kind: 'api', account_ids: ['a'] });
		chat({ liveProvider: 'a' });
		readings([key('a', 'First key', 50), key('b', 'Second key', 3)]);
		await open();
		expect(hero()).toContain('$3.00 left');
		expect(hero()).not.toContain('$50');
	});

	it('never moves to an account the worker does not name: another slot or an independent gateway', async () => {
		await registry({ id: 'other', name: 'Other key', provider_type: 'openrouter', auth_kind: 'api', account_ids: ['c'] },
			{ id: 'gateway', name: 'Gateway', provider_type: 'custom', auth_kind: 'api' });
		chat({ liveProvider: 'a' });
		readings([key('other', 'Other key', 3), row({ provider_id: 'gateway', provider_type: 'custom', windows: [{ type: 'day', utilization: 40 }] })]);
		await open();
		expect(hero()).toMatch(/Context window/);
	});
});

describe('a refused credential', () => {
	const refused = { status: 'stale' as const, fetched_at: T0 - 3 * DAY, last_error_kind: 'billing_access_denied' as const, last_attempt_at: T0 - 5 * MIN };
	const KEY = row({ provider_id: 'router', provider_type: 'openrouter', provider_name: 'OpenRouter', credits: { limit_remaining: 14.2 }, ...refused });

	it('outranks the older good reading, which stays only as history', async () => {
		chat({ liveProvider: 'router' });
		readings([KEY]);
		await open();
		expect(hero()).toContain('Key refused');
		expect(hero()).not.toContain('14.20');
		await press(line('all'));
		expect(accountRows()).toContain('OpenRouter In this chat Key refused');
		await press(line('provider:router'));
		expect(text(popover())).toContain('Last reading 3d ago: $14.20 left');
		expect(text(popover())).toContain('Key refused 5m ago');
		expect(text(popover())).not.toContain('Checked');
	});

	it('outranks a subscription’s old windows too', async () => {
		chat({ liveProvider: 'codex' });
		readings([row({ provider_id: 'codex', provider_type: 'chatgpt', plan_type: 'plus', ...refused,
			// The 5-hour window has reset since: history keeps the figure as it was read.
			windows: [{ type: 'five_hour', utilization: 12, resets_at: at(-70) }, { type: 'seven_day', utilization: 55, resets_at: at(48) }] })]);
		await open();
		expect(hero()).toContain('Access refused');
		expect(hero()).not.toContain('%');
		await press(line('provider:codex'));
		expect(text(popover())).toContain('Last reading 3d ago: 88% left');
	});

	it('of OpenRouter’s account credits leaves the key’s own good reading in place', async () => {
		chat({ liveProvider: 'router' });
		readings([{ ...KEY, status: 'fresh', fetched_at: T0, last_error_kind: null },
			row({ provider_id: 'openrouter-account:router', provider_type: 'openrouter_account', provider_name: 'OpenRouter', credits: { balance_remaining: 99 }, ...refused })]);
		await open();
		expect(hero()).toContain('$14.20 left');
		expect(hero()).not.toContain('99');
	});

	it('is what the phone’s row says as well', async () => {
		readings([KEY]);
		const page = phone();
		await press(within(page).getByRole('button', { name: /^API keys/ }));
		const header = () => page.querySelector('.provider-header')!;
		await press(header().querySelector('.sec-header')!);
		expect(text(header())).toContain('Key refused');
		expect(text(page)).not.toContain('$14.20 left Key');
		await press(header().querySelector('.sec-header')!);
		expect(text(page)).toContain('Last reading 3d ago: $14.20 left');
	});
});

describe('two accounts of one brand and kind', () => {
	const name = (id: string, rowName: string) => agyRow({ id, name: rowName, auth_mode: 'gemini-api-key', auth_kind: 'api', plan_type: null });
	const usage = (id: string, rowName: string, used: number) => row({ provider_id: id, provider_type: 'antigravity', provider_name: rowName,
		windows: [{ type: 'antigravity_gemini-weekly', label: 'Gemini Models, weekly', utilization: used, resets_at: at(90) }] });

	it('go by their configured names in the list, their pages and the hide and restore controls', async () => {
		await registry(name('w', 'Work'), name('p', 'Antigravity Personal'));
		readings([usage('w', 'Work', 97), usage('p', 'Antigravity Personal', 30)]);
		await open();
		// The account that ran low is named where only it has room.
		expect(text(line('all'))).toBe('All accounts Antigravity Work 3%');
		await press(line('all'));
		expect(accountRows()).toEqual(expect.arrayContaining(['Antigravity Work 3% left', 'Antigravity Personal 70% left']));
		await press(line('provider:w'));
		expect(screen.getByRole('button', { name: 'Back from Antigravity Work' })).toBeTruthy();
		await press(within(popover()).getByRole('button', { name: 'Hide Antigravity · Work usage' }));
		expect(within(popover()).getByRole('button', { name: 'Show Antigravity · Work usage' })).toBeTruthy();
		expect(accountRows()).toContain('Antigravity Personal 70% left');
	});

	it('keep the plain name while there is only one', async () => {
		await registry(name('w', 'Work'));
		readings([usage('w', 'Work', 30)]);
		await open();
		await press(line('all'));
		expect(accountRows()).toContain('Antigravity 70% left');
	});
});
