/**
 * ControlsDock — the usage popover re-reads the cached usage rows when the
 * session's own turn ends while it is open (provider quotas such as Codex
 * headers are captured from that turn's responses and are not broadcast), and
 * on the phone, whose status line warns about the plan with the sheet closed.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import ControlsDock from './ControlsDock.svelte';
import ComposerLine from './phone/ComposerLine.svelte';
import MobileComposerControlsSheet from './phone/MobileComposerControlsSheet.svelte';
import { registerComposerShell, type ComposerUsageState } from './composer-shell';
import '../../test-stubs/composer-dom';
import { api, getUsageLimits } from '$lib/api/client';
import { getModels, hydrateModelRegistry } from '$lib/constants/models';
import { activeSession } from '$lib/stores/active-session';
import { rateLimit } from '$lib/stores/rate-limit';

const streaming = vi.hoisted(() => {
	let value = false;
	const listeners = new Set<() => void>();
	return {
		get value() {
			return value;
		},
		set(next: boolean) {
			value = next;
			listeners.forEach((fn) => fn());
		},
		listeners,
	};
});

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) }));
});

vi.mock('$lib/api/client', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return { ...actual, getUsageLimits: vi.fn() };
});

// The real active session, with `isStreaming` driven by the test.
vi.mock('$lib/stores/active-session', async (importOriginal) => {
	const actual = await importOriginal<Record<string, any>>();
	const real = actual.activeSession;
	const view = (state: Record<string, unknown>) => ({ ...state, isStreaming: streaming.value });
	const activeSession = new Proxy(real, {
		get(target, prop, receiver) {
			if (prop === 'current') return view(target.current);
			if (prop === 'subscribe') {
				return (fn: (v: unknown) => void) => {
					let last: Record<string, unknown> = target.current;
					const unsubscribe = target.subscribe((v: Record<string, unknown>) => {
						last = v;
						fn(view(v));
					});
					const onToggle = () => fn(view(last));
					streaming.listeners.add(onToggle);
					return () => {
						streaming.listeners.delete(onToggle);
						unsubscribe();
					};
				};
			}
			return Reflect.get(target, prop, receiver);
		},
	});
	return { ...actual, activeSession };
});

const snapshot = { windows: [], available: false, provider_refreshing: false, providers: [] };

beforeEach(async () => {
	const registryGet = vi.spyOn(api, 'get').mockResolvedValue({
		models: getModels(), providers: [], claude: { auth_kind: 'subscription', plan_type: null },
	});
	await hydrateModelRegistry();
	registryGet.mockRestore();
	vi.mocked(getUsageLimits).mockReset();
	vi.mocked(getUsageLimits).mockResolvedValue(snapshot);
	streaming.set(false);
});

async function settle() {
	for (let i = 0; i < 5; i++) await tick();
	await new Promise((r) => setTimeout(r, 0));
}

describe('ControlsDock usage refresh at turn end', () => {
	it('re-reads the cached rows (no forced refresh) when a turn ends with the popover open', async () => {
		const view = render(ControlsDock, { props: {} });
		await settle();
		await fireEvent.click(view.container.querySelector('.usage-indicator')!);
		await settle();
		const before = vi.mocked(getUsageLimits).mock.calls.length;
		streaming.set(true);
		await settle();
		expect(getUsageLimits).toHaveBeenCalledTimes(before);
		streaming.set(false);
		await settle();
		expect(getUsageLimits).toHaveBeenCalledTimes(before + 1);
		expect(getUsageLimits).toHaveBeenLastCalledWith(false, true);
	});
});

describe('the phone’s line at turn end, with the Usage sheet closed', () => {
	const PLAN = { id: 'codex', name: 'ChatGPT', provider_type: 'chatgpt', auth_mode: 'codex-oauth', auth_kind: 'subscription', plan_type: 'plus',
		models: [{ id: 'gpt-6-sample', label: 'GPT Sample' }], default_model: 'gpt-6-sample' };
	/** What the worker has saved for the plan, and every request for it. */
	let left = 11;
	let asked: string[] = [];

	beforeEach(async () => {
		registerComposerShell({ ControlsSheet: MobileComposerControlsSheet });
		rateLimit.__resetForTests();
		const actual = await vi.importActual<typeof import('$lib/api/client')>('$lib/api/client');
		vi.mocked(getUsageLimits).mockImplementation(actual.getUsageLimits);
		left = 11;
		asked = [];
		vi.mocked(fetch).mockImplementation(async (input) => {
			const url = String(input instanceof Request ? input.url : input);
			if (!url.includes('/usage/limits')) return { ok: false, status: 404, headers: new Headers(), json: async () => ({}), text: async () => '' } as Response;
			asked.push(url.replace(/^.*\/usage/, '/usage'));
			return new Response(JSON.stringify({ ...snapshot, providers: [{ provider_id: 'codex', provider_type: 'chatgpt', provider_name: 'ChatGPT',
				plan_type: 'plus', status: 'fresh', fetched_at: Date.now(), credits: null,
				windows: [{ type: 'seven_day', utilization: 100 - left, resets_at: new Date(Date.now() + 9e7).toISOString() }] }] }),
				{ status: 200, headers: { 'content-type': 'application/json' } });
		});
		const registryGet = vi.spyOn(api, 'get').mockResolvedValue({ models: getModels(), providers: [PLAN], claude: { auth_kind: 'subscription', plan_type: null } });
		await hydrateModelRegistry();
		registryGet.mockRestore();
	});
	afterEach(() => {
		cleanup();
		registerComposerShell({ ControlsSheet: null });
		activeSession.setModelOverride(null);
	});

	async function open(model: string) {
		activeSession.setModelOverride(model);
		let usage: ComposerUsageState | null = null;
		render(ControlsDock, { onUsageChange: (state) => { usage = state; } });
		const line = render(ComposerLine, { newChat: false, sheetOpen: false, usage: null });
		await settle();
		return async () => {
			await line.rerender({ usage });
			return line.container.querySelector('[data-line="usage"] .plan')?.textContent ?? null;
		};
	}
	/** A turn whose response reports what is left of the plan now. */
	async function turn(now: number) {
		streaming.set(true);
		await settle();
		left = now;
		streaming.set(false);
		await settle();
	}

	it('says the plan runs low once the turn that used it up ends, after one plain read a turn', async () => {
		const warns = await open('prov:codex:gpt-6-sample');
		expect(await warns()).toBeNull();
		const before = asked.length;
		await turn(9);
		expect(await warns()).toBe('Plan 9% left');
		await turn(7);
		expect(await warns()).toBe('Plan 7% left');
		expect(asked.slice(before)).toEqual(['/usage/limits', '/usage/limits']);
	});

	it('asks for nothing on Claude, whose readings the worker sends, or on the desktop', async () => {
		await open('opus');
		let before = asked.length;
		await turn(9);
		expect(asked).toHaveLength(before);
		cleanup();
		registerComposerShell({ ControlsSheet: null });
		await open('prov:codex:gpt-6-sample');
		before = asked.length;
		await turn(9);
		expect(asked).toHaveLength(before);
	});
});
