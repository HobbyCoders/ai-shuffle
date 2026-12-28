/**
 * OpenAI's Ultrafast tier in the composer: the effort label names and animates
 * the tier in force, the corner bolt cycles three tiers only where the route
 * carries Ultrafast, and a model without it falls back to Fast.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { composerPreferences } from '$lib/stores/composer-preferences';
import { activeSession } from '$lib/stores/active-session';
import { hydrateModelRegistry } from '$lib/constants/models';
import ComposerControls from '$lib/test-stubs/ComposerControls.svelte';
import '$lib/test-stubs/composer-dom';
import { effortRegistryFixture } from '$lib/test-stubs/effort-registry';
import { installMobileShell } from './register';

installMobileShell();
const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }));
});
vi.mock('$lib/api/client', async (importOriginal) => {
	const actual = await importOriginal<typeof import('$lib/api/client')>();
	return { ...actual, api: { ...actual.api, get: mocks.get },
		getUsageLimits: vi.fn().mockResolvedValue({ available: false, buckets: {}, provider_buckets: {} }) };
});

/** The fixture with GPT-6 Astra flagged for Ultrafast, as a Pro plan's catalog would. */
const payload = {
	...effortRegistryFixture,
	providers: effortRegistryFixture.providers.map((p) => p.id !== 'codex' ? p : {
		...p, models: p.models.map((m) => m.id === 'gpt-6-astra' ? { ...m, ultrafast: true } : m)
	})
};
const ASTRA = 'prov:codex:gpt-6-astra';
const SOL = 'prov:codex:gpt-5.6-sol';

beforeEach(async () => {
	composerPreferences.set('modelEfforts', {});
	for (const model of [ASTRA, SOL]) composerPreferences.rememberFast(model, null);
	mocks.get.mockResolvedValue(payload);
	await hydrateModelRegistry();
	activeSession.newChat();
	activeSession.setModelOverride(ASTRA);
	activeSession.setEffortLevelOverride('high');
	await activeSession.setSpeed('standard');
});
afterEach(() => {
	cleanup();
	document.querySelectorAll('.mcp-portal').forEach((n) => n.remove());
});

const effortButton = () => document.querySelector<HTMLButtonElement>('[data-line="effort"]')!;

describe('the effort label shows the speed tier', () => {
	it('drops the tier as soon as the model falls back, and restores the pick per model', async () => {
		render(ComposerControls);
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: /^Effort:/ }));
		// The corner bolt cycles Standard -> Fast -> Ultrafast.
		await fireEvent.click(screen.getByRole('button', { name: 'Speed: Standard' }));
		await tick();
		await fireEvent.click(screen.getByRole('button', { name: 'Speed: Fast' }));
		await tick();
		expect(get(activeSession)).toMatchObject({ fastMode: true, ultrafastMode: true });
		expect(composerPreferences.speedForModel(ASTRA)).toBe('ultrafast');

		// A model with Fast but no Ultrafast: Fast, and the plain toggle again.
		activeSession.setModelOverride(SOL);
		await tick();
		expect(get(activeSession)).toMatchObject({ fastMode: true, ultrafastMode: false });
		expect(effortButton().getAttribute('aria-label')).toMatch(/, Fast$/);
		expect(screen.queryByRole('radiogroup', { name: 'Speed' })).toBeNull();
		expect(screen.getByRole('button', { name: 'Fast mode' }).getAttribute('aria-pressed')).toBe('true');

		// Back on Astra the owner's Ultrafast pick returns.
		activeSession.setModelOverride(ASTRA);
		await tick();
		expect(get(activeSession)).toMatchObject({ fastMode: true, ultrafastMode: true });
		expect(effortButton().getAttribute('aria-label')).toMatch(/, Ultrafast$/);
	});
});
