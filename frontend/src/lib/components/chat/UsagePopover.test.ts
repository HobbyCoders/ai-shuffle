/**
 * The desktop usage popover, opened from the ring with readings in the real
 * stores: the plan this chat runs on first, its context apart from it, and
 * everything else one or two panes in. How a reading becomes a row is covered
 * by the ContextUsageBar tests; the same rows are drawn here.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import ContextUsageBar from './ContextUsageBar.svelte';
import { leadSlot, slotName, usageFigure, type UsageAccount, type UsageSlot } from './usage-account';
import { rateLimit, type ProviderUsageEntry } from '$lib/stores/rate-limit';
import type { PreferenceAdapter } from '$lib/services/preference-sync';

const mocks = vi.hoisted(() => {
	const DEFAULT = {
		sessionId: 'sample-chat' as string | null, isStreaming: false, executionMode: null,
		modelOverride: 'fable' as string | null, contextWindowChoice: null as string | null, liveProvider: null as string | null,
		messages: [] as unknown[], historyPartial: false, profile: null, contextUsed: null as number | null,
		totalTokensIn: 0, totalTokensOut: 0, totalCacheCreationTokens: 0, totalCacheReadTokens: 0,
		liveContextUsage: null as Record<string, unknown> | null,
	};
	let state = { ...DEFAULT };
	const subs = new Set<(v: typeof DEFAULT) => void>();
	return {
		DEFAULT,
		adapters: new Map<string, PreferenceAdapter>(),
		getContextUsage: vi.fn(),
		activeSession: {
			get current() { return state; },
			loadFullHistory: vi.fn(async () => true),
			subscribe(fn: (v: typeof DEFAULT) => void) { fn(state); subs.add(fn); return () => subs.delete(fn); },
			set(next: typeof DEFAULT) { state = next; subs.forEach((fn) => fn(state)); },
		},
	};
});

vi.mock('$lib/services/preferences', () => ({ preferenceSync: {
	register: (key: string, adapter: PreferenceAdapter) => mocks.adapters.set(key, adapter), registerPrefix: vi.fn(), save: vi.fn(),
} }));
vi.mock('$lib/stores/active-session', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(), activeSession: mocks.activeSession,
}));
vi.mock('$lib/api/sessions', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(), getContextUsage: mocks.getContextUsage,
}));
vi.mock('$lib/constants/models', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(), getClaudeAuth: () => ({ auth_kind: 'subscription', plan_type: 'max' }),
}));

const T0 = Date.UTC(2026, 10, 23, 12);
const at = (seconds: number) => String(T0 / 1000 + seconds);
const HOUR = 3600;

const row = (over: Partial<ProviderUsageEntry> & { provider_id: string }): ProviderUsageEntry =>
	({ provider_name: over.provider_id, status: 'fresh', fetched_at: T0, windows: [], credits: null, ...over });
const FAL = row({ provider_id: 'fal-ai', provider_name: 'fal.ai', provider_type: 'fal', credits: { balance_remaining: 18.11 } });
const CHATGPT = row({ provider_id: 'codex', provider_type: 'chatgpt', plan_type: 'plus',
	windows: [{ type: 'five_hour', utilization: 12, resets_at: at(3 * HOUR) }, { type: 'seven_day', utilization: 55, resets_at: at(48 * HOUR) }] });

/** This install's Claude plan (percent left) and the other accounts. */
function readings(claude: { five?: number; week?: number; fable?: number } | null, providers: ProviderUsageEntry[] = [CHATGPT, FAL]) {
	const windows = claude ? [
		{ type: 'five_hour', utilization: claude.five, resets_at: at(2 * HOUR), observed_at: T0 },
		{ type: 'seven_day', utilization: claude.week, resets_at: at(96 * HOUR), observed_at: T0 },
		{ type: 'seven_day_overage_included', utilization: claude.fable, resets_at: at(96 * HOUR), observed_at: T0 },
	].filter((w): w is typeof w & { utilization: number } => w.utilization != null) : [];
	rateLimit.applySnapshot({ available: claude != null, fetched_at: T0 / 1000, windows, providers,
		usage_links: [{ provider_id: 'openai', provider_name: 'OpenAI', provider_type: 'openai', kind: 'openai_api',
			note: 'Credit balance is shown only on the OpenAI Platform', dashboard_url: 'https://platform.openai.com/usage', subscription: false }] });
}
function context(used: number, max: number | null) {
	mocks.getContextUsage.mockResolvedValue({ available: true, source: 'persisted', captured_at: new Date(T0).toISOString(), usage: {
		categories: [
			{ name: 'Messages', tokens: used, color: '#123456' },
			{ name: 'Free space', tokens: Math.max((max ?? 0) - used, 0), color: '#444' },
			{ name: 'MCP tools (deferred)', tokens: 31_000, color: '#888', isDeferred: true },
		],
		totalTokens: used, maxTokens: max, rawMaxTokens: max, percentage: max ? used / max * 100 : null, model: 'sample', isAutoCompactEnabled: true,
	} });
}

const text = (el: Element | null) => (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
const popover = () => screen.getByRole('dialog', { name: 'Context and usage' });
const part = (name: 'Plan usage' | 'This chat') => within(popover()).queryByRole('region', { name });
const ring = () => screen.getByRole('button', { name: /^Context and usage/ });
const line = (id: string) => popover().querySelector<HTMLButtonElement>(`[data-pane="${id}"]`)!;
const back = () => popover().querySelector<HTMLButtonElement>('.back')!;
async function press(el: Element) {
	await fireEvent.click(el);
	await tick();
	await tick();
}
async function open() {
	render(ContextUsageBar);
	await waitFor(() => expect(mocks.getContextUsage).toHaveBeenCalled());
	await press(ring());
}

beforeEach(() => {
	vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
	vi.setSystemTime(T0);
	localStorage.clear();
	mocks.adapters.get('context_usage_hidden_providers')?.apply(undefined);
	rateLimit.__resetForTests();
	mocks.activeSession.set({ ...mocks.DEFAULT });
	mocks.getContextUsage.mockReset();
	context(380_000, 1_000_000);
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

describe('the main screen', () => {
	it('gives the plan first under its provider, then its accounts, and the chat’s context in its own part', async () => {
		readings({ five: 72, week: 64, fable: 5 });
		await open();
		const plan = part('Plan usage')!;
		expect(text(line('plan'))).toBe('Claude Max 72% left 5-hour limit, resets in 2h 0m');
		expect(text(plan)).toMatch(/Week 64% left All accounts 4$/);
		// A model-only limit belongs to the details, however low it is.
		expect(text(plan)).not.toContain('5% left ');
		await waitFor(() => expect(text(part('This chat'))).toBe('Context This chat, 380k of 1M 38% full'));
		// The two never share a part.
		expect(plan.textContent).not.toMatch(/Context|full/);
		expect(plan.compareDocumentPosition(part('This chat')!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
	});

	it('leads with the weekly window when that one runs lower, and names an account that ran out', async () => {
		readings({ five: 60, week: 6 }, [CHATGPT, { ...FAL, credits: { balance_remaining: -1.25 } }]);
		await open();
		expect(text(line('plan'))).toContain('6% left Weekly limit');
		expect(line('plan').querySelector('.big .danger')).not.toBeNull();
		expect(text(part('Plan usage'))).toContain('5-hour 60% left');
		expect(text(line('all'))).toBe('All accounts fal.ai -$1.25');
	});

	it('says there is no reading yet, and which account needs a sign-in', async () => {
		readings({}, [{ ...CHATGPT, status: 'unavailable', fetched_at: null, windows: [], last_error_kind: 'missing_credentials' }]);
		await open();
		expect(text(line('plan'))).toBe('Claude Max No reading yet Appears after the next Claude turn');
		expect(text(line('all'))).toBe('All accounts OpenAI needs sign-in');
	});

	it('leads with the balance of the key a chat runs on', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, modelOverride: null, liveProvider: 'fal-ai' });
		readings({ five: 72 });
		await open();
		expect(text(line('provider:fal-ai'))).toBe('fal.ai $18.11 left Account balance');
		expect(part('This chat')).not.toBeNull();
	});

	it('leads with the context when no reading covers this chat’s model, the accounts still apart from it', async () => {
		mocks.activeSession.set({ ...mocks.DEFAULT, modelOverride: null, liveProvider: 'unread' });
		readings({ five: 72 });
		await open();
		expect(text(part('This chat'))).toContain('38% full Context window, 380k of');
		expect(text(part('Plan usage'))).toBe('All accounts 4');
	});

	it('shows the context alone without any account', async () => {
		await open();
		expect(part('Plan usage')).toBeNull();
		expect(text(part('This chat'))).toContain('% full Context window');
	});

	it('says a running turn keeps its window, and an over-full one is over', async () => {
		readings({ five: 72 });
		mocks.getContextUsage.mockResolvedValue({ available: false, reason: 'not_connected' });
		mocks.activeSession.set({ ...mocks.DEFAULT, contextWindowChoice: 'standard', isStreaming: true, liveContextUsage: {
			categories: [{ name: 'Messages', tokens: 1_200_000, color: '#123456' }], totalTokens: 1_200_000, maxTokens: 1_000_000,
			rawMaxTokens: 1_000_000, percentage: 100, model: 'sample', isAutoCompactEnabled: true } });
		await open();
		await waitFor(() => expect(text(part('This chat')))
			.toBe('Context This chat, 1.2M of 1M Over This turn uses 1M. The next turn gets 200k.'));
	});

	it('gives tokens, never a percentage, when the model’s window is unknown', async () => {
		context(41_200, null);
		mocks.activeSession.set({ ...mocks.DEFAULT, modelOverride: 'prov:sample:unlisted' });
		readings({ five: 72 });
		await open();
		await waitFor(() => expect(text(part('This chat'))).toBe('41.2k used Context window size unknown'));
		await press(line('context'));
		expect(text(popover())).toContain('This model has no advertised context length');
		expect(text(popover())).not.toContain('%');
	});
});

describe('the panes', () => {
	it('Context lists the parts of the window and the model', async () => {
		readings({ five: 72 });
		await open();
		await waitFor(() => expect(text(part('This chat'))).toContain('38% full'));
		await press(line('context'));
		const meter = within(popover()).getByRole('meter', { name: 'Context used' });
		expect(meter.getAttribute('aria-valuenow')).toBe('38');
		expect(meter.querySelectorAll('i')).toHaveLength(1);
		expect(Array.from(popover().querySelectorAll('.category'), text)).toEqual([
			'Messages 380k 38.0%', 'Free space 620k 62.0%', 'MCP tools, deferred 31k —', expect.stringMatching(/^Model ?Fable/)]);
	});

	it('All accounts lists plans, then keys, and an account opens its limits, note and dashboard', async () => {
		readings({ five: 72, week: 64, fable: 5 });
		await open();
		await press(line('all'));
		expect(Array.from(popover().querySelectorAll('.account'), text)).toEqual([
			'Claude Max In this chat 72% left', 'OpenAI Plus 88% left', 'fal.ai $18.11 left', 'OpenAI API On dashboard']);
		await press(line('plan'));
		expect(within(popover()).getAllByRole('meter').map((m) => `${m.getAttribute('aria-label')}: ${m.getAttribute('aria-valuetext')}`)).toEqual([
			'5-hour limit: 72% left, resets in 2h 0m', 'Weekly (all models): 64% left, resets in 4d 0h', 'Fable 5 limit: 5% left, resets in 4d 0h']);
		expect(text(popover())).toContain('Checked just now');
		expect(within(popover()).getByRole('link', { name: 'See all usage on claude.ai' }).getAttribute('href')).toBe('https://claude.ai/settings/usage');
		await press(back());
		await press(line('provider:openai'));
		expect(text(popover())).toContain('Credit balance is shown only on the OpenAI Platform');
	});

	it('hides an account and brings it back', async () => {
		readings({ five: 72 });
		await open();
		await press(line('all'));
		await press(line('provider:fal-ai'));
		await press(within(popover()).getByRole('button', { name: 'Hide fal.ai usage' }));
		expect(line('provider:fal-ai')).toBeNull();
		await press(within(popover()).getByRole('button', { name: 'Show fal.ai usage' }));
		expect(document.activeElement).toBe(line('provider:fal-ai'));
	});

	it('returns to a pane that still exists when an open account goes away', async () => {
		readings({ five: 72 });
		await open();
		await press(line('all'));
		await press(line('provider:fal-ai'));
		readings({ five: 72 }, [CHATGPT]);
		await tick();
		expect(text(back())).toBe('Back from All accounts');
	});

	it('moves focus into a pane and back to its row; Escape closes and returns to the ring', async () => {
		readings({ five: 72 });
		await open();
		await press(line('all'));
		expect(document.activeElement).toBe(back());
		await press(back());
		expect(document.activeElement).toBe(line('all'));
		await fireEvent.keyDown(document, { key: 'Escape' });
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(document.activeElement).toBe(ring());
		// The next opening starts over.
		await press(ring());
		expect(line('plan')).not.toBeNull();
	});
});

describe('the one figure an account shows', () => {
	const slot = (type: string, pct: number | null, severity: UsageSlot['severity'] = 'neutral', label = type): UsageSlot =>
		({ type, label, pct, left: pct, severity, resetText: '' });
	const account = (over: Partial<UsageAccount>) => ({ main: [], balance: null, balanceLeads: false, note: null, suffix: ' left', ...over }) as UsageAccount;

	it('keeps the first window unless another is in a worse state', () => {
		expect(leadSlot([slot('five_hour', 50), slot('seven_day', 40)])?.type).toBe('five_hour');
		expect(leadSlot([slot('five_hour', 25, 'warning'), slot('seven_day', 5, 'danger')])?.type).toBe('seven_day');
		expect(leadSlot([slot('five_hour', null), slot('seven_day', 40)])?.type).toBe('seven_day');
	});
	it('puts an account balance before a window, a key limit after it, and a reason before a dash', () => {
		const balance = { amount: '$5.00', onKey: true, danger: false };
		expect(usageFigure(account({ main: [slot('day', 40)], balance })).text).toBe('40%');
		expect(usageFigure(account({ main: [slot('day', 40)], balance, balanceLeads: true })).text).toBe('$5.00');
		expect(usageFigure(account({ note: 'Key refused' }))).toMatchObject({ kind: 'none', text: 'Key refused', suffix: '' });
		expect(usageFigure(account({})).text).toBe('—');
	});
	it('names a window for its line', () => {
		expect([slotName(slot('seven_day', 1), false), slotName(slot('seven_day', 1), true)]).toEqual(['Weekly limit', 'Week']);
		expect(slotName(slot('x', 1, 'neutral', 'Gemini Models, weekly'), true)).toBe('Week');
	});
});
