/**
 * The phone's Usage sheet: the desktop popover's panel, drawn as a sheet's page
 * (docs/specs/usage-panel.md). The sheet's header names the open pane, and its
 * back arrow, Android Back and Escape go back one pane at a time. What each
 * state says is the popover's (UsagePopover.test.ts) and the agreement with the
 * status line is ComposerLine.payer.test.ts.
 */
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { tick } from 'svelte';
import type { ComposerSheetProps } from '../composer-shell';
import type { PreferenceAdapter } from '$lib/services/preference-sync';
import { rateLimit } from '$lib/stores/rate-limit';
import MobileComposerControlsSheet from './MobileComposerControlsSheet.svelte';
import { hero, limits, line, panel, press, text } from '$lib/test-stubs/usage-panel';
import { page } from '$app/state';
import { platform } from '$lib/stores/platform.svelte';
import { appHistory } from '$lib/navigation/app-history.svelte';
import '$lib/test-stubs/composer-dom';

const mocks = vi.hoisted(() => {
	let val = {
		sessionId: null, isStreaming: false, executionMode: null, modelOverride: null, contextWindowChoice: null,
		profile: null, contextUsed: null, totalTokensIn: 0, totalTokensOut: 0, totalCacheCreationTokens: 0,
		totalCacheReadTokens: 0, liveContextUsage: null, messages: [], activeTasks: []
	};
	return {
		adapters: new Map<string, PreferenceAdapter>(),
		activeSession: {
			get current() { return val; },
			subscribe(fn: (v: typeof val) => void) { fn(val); return () => {}; },
			set(v: typeof val) { val = v; }
		}
	};
});

vi.mock('$lib/services/preferences', () => ({ preferenceSync: {
	register: (key: string, adapter: PreferenceAdapter) => mocks.adapters.set(key, adapter), registerPrefix: vi.fn(), save: vi.fn()
} }));
vi.mock('$lib/stores/active-session', async (importOriginal) => ({
	...(await importOriginal<Record<string, unknown>>()), activeSession: mocks.activeSession
}));
vi.mock('$lib/api/sessions', async (importOriginal) => ({
	...(await importOriginal<Record<string, unknown>>()), getContextUsage: vi.fn().mockResolvedValue({ available: false, reason: 'not_connected' })
}));
vi.mock('$lib/stores/watches', async () => {
	const { writable } = await import('svelte/store');
	return { watches: { ...writable({ list: [], preferredWorkerId: null }), track: () => () => {} } };
});
// Only the usage page is under test; the other pages' hosted components are not.
vi.mock('$lib/components/chat/ContextPillBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/settings/ModelPickerPanel.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

function props(): ComposerSheetProps {
	return {
		open: true, sheet: 'usage', onClose: vi.fn(), modelOptions: [], modelValue: 'sonnet', modelLabel: 'Sonnet', onModelSelect: vi.fn(),
		contextChoice: 'standard', onContextChoiceSelect: vi.fn(),
		effortValue: null, effortKnown: true,
		permissionOptions: [{ value: 'default', label: 'Ask', description: 'Ask first' }],
		permissionValue: 'default', onPermissionSelect: vi.fn()
	};
}

const sheet = () => document.querySelector<HTMLElement>('.mcp')!;
const title = () => text(sheet().querySelector('.phone-sheet-title'));
const backArrow = () => within(sheet()).queryByRole('button', { name: 'Back' });
const names = () => [...panel().querySelectorAll('.account')].map(text);
function tab(shiftKey = false) {
	const event = new KeyboardEvent('keydown', { key: 'Tab', shiftKey, bubbles: true, cancelable: true });
	(document.activeElement as HTMLElement).dispatchEvent(event);
	return event.defaultPrevented;
}

async function open() {
	const given = props();
	const view = render(MobileComposerControlsSheet, given);
	for (let i = 0; i < 3; i++) await tick();
	return { ...view, given };
}
const later = () => new Date(Date.now() + 2 * 3_600_000 + 30_000).toISOString();

/** Back pops the sheet's own entry, which it had pushed. */
async function androidBack() {
	await appHistory.settled();
	page.state = { mobileControls: true };
	await tick();
	page.state = {};
	for (let i = 0; i < 3; i++) await tick();
}

beforeEach(() => {
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
	page.state = {};
	rateLimit.__resetForTests();
	rateLimit.applySnapshot({ available: true, windows: [
		{ type: 'five_hour', utilization: 72, resets_at: later(), observed_at: Date.now() },
		{ type: 'seven_day', utilization: 64, resets_at: later(), observed_at: Date.now() }
	], providers: [{ provider_id: 'api', provider_type: 'fal', provider_name: 'fal.ai', windows: [], credits: { balance_remaining: 18.11 } }] });
});
afterEach(() => {
	cleanup();
	mocks.adapters.get('context_usage_hidden_providers')!.apply(undefined);
	vi.unstubAllGlobals();
});

describe('the main screen', () => {
	it('gives the plan first, then its week and the accounts, and the chat’s context in its own part', async () => {
		await open();
		expect(title()).toBe('Usage');
		expect(backArrow()).toBeNull();
		expect(hero()).toBe('Claude 72% left 5-hour limit, resets in 2h 0m');
		const plan = within(sheet()).getByRole('region', { name: 'Plan usage' });
		const chat = within(sheet()).getByRole('region', { name: 'This chat' });
		expect(text(plan)).toMatch(/Week 64% left All accounts 2$/);
		expect(text(chat)).toMatch(/^Context This chat, 0 of .* 0% full$/);
		expect(plan.contains(chat)).toBe(false);
	});
});

describe('the panes', () => {
	it('are named by the sheet’s header, whose arrow goes back one at a time to the row that opened each', async () => {
		await open();
		await press(line('all'));
		expect(title()).toBe('All accounts');
		expect(document.activeElement).toBe(backArrow());
		expect(names()).toEqual(['Claude In this chat 72% left', 'fal.ai $18.11 left']);
		await press(line('plan'));
		expect(title()).toBe('Claude');
		expect(sheet().getAttribute('aria-label')).toBe('Claude');
		expect(limits()).toEqual(['5-hour limit: 72% left, resets in 2h 0m', 'Weekly (all models): 64% left, resets in 2h 0m']);
		// One header: the panel draws none of its own.
		expect(panel().querySelector('.back')).toBeNull();
		await press(backArrow()!);
		expect(title()).toBe('All accounts');
		expect(document.activeElement).toBe(line('plan'));
		await press(backArrow()!);
		expect(title()).toBe('Usage');
		expect(backArrow()).toBeNull();
		await press(line('context'));
		expect(title()).toBe('Context');
		expect(text(panel())).toMatch(/^0% full This chat, 0 of .*Model/);
	});

	it('hide an account and show it again', async () => {
		await open();
		await press(line('all'));
		await press(line('provider:api'));
		await press(screen.getByRole('button', { name: 'Hide fal.ai usage' }));
		expect(title()).toBe('All accounts');
		expect(names()).toEqual(['Claude In this chat 72% left']);
		await press(screen.getByRole('button', { name: 'Show fal.ai usage' }));
		expect(document.activeElement).toBe(line('provider:api'));
	});

	it('Escape goes back one pane at a time, then closes the sheet', async () => {
		const { given } = await open();
		await press(line('all'));
		await press(line('plan'));
		for (const now of ['All accounts', 'Usage']) {
			await fireEvent.keyDown(window, { key: 'Escape' });
			await tick();
			expect(title()).toBe(now);
		}
		expect(given.onClose).not.toHaveBeenCalled();
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(given.onClose).toHaveBeenCalledOnce();
	});

	it('so does Android Back', async () => {
		const { given } = await open();
		await press(line('all'));
		await press(line('plan'));
		for (const now of ['All accounts', 'Usage']) {
			await androidBack();
			expect(title()).toBe(now);
			expect(given.onClose).not.toHaveBeenCalled();
		}
		await androidBack();
		expect(given.onClose).toHaveBeenCalledOnce();
	});

	it('takes the second tap of a double tap away from the pane that opened', async () => {
		platform.set('mobile');
		try {
			await open();
			const tapAt = async (el: HTMLElement) => {
				const down = new MouseEvent('pointerdown', { bubbles: true, clientX: 100, clientY: 100 });
				Object.defineProperty(down, 'pointerType', { value: 'touch' });
				el.dispatchEvent(down);
				el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, detail: 1 }));
				for (let i = 0; i < 3; i++) await tick();
			};
			await tapAt(line('all'));
			await tapAt(line('provider:api'));
			expect(title()).toBe('All accounts');
		} finally {
			platform.set('desktop');
		}
	});

	it('start over on the main screen at every opening', async () => {
		const { given, rerender } = await open();
		await press(line('all'));
		await rerender({ ...given, open: false });
		await rerender({ ...given, open: true });
		for (let i = 0; i < 3; i++) await tick();
		expect(title()).toBe('Usage');
		expect(hero()).toContain('72% left');
	});
});

describe('Tab stays in the sheet (#1407)', () => {
	it('wraps between Close, its first stop, and the last row', async () => {
		await open();
		const close = sheet().querySelector<HTMLElement>('.close')!;
		line('context').focus();
		expect(tab()).toBe(true);
		expect(document.activeElement).toBe(close);
		expect(tab(true)).toBe(true);
		expect(document.activeElement).toBe(line('context'));
	});
});
