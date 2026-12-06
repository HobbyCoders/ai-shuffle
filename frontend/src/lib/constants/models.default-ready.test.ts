/**
 * The composer's default model is the server's (`/api/models` `default`)
 * while its provider can run. An older worker that names none, or a server
 * default whose provider is not ready, falls back to the local choice, which
 * follows which providers can run (`agent_gate.ready_providers`).
 */
import { describe, it, expect, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get } }));

import {
	getDefaultModel,
	hydrateModelRegistry,
	resolveDefaultModel,
	setReadyProviders,
	type ModelOption,
	type ProviderEntry
} from './models.svelte';

const claudeModels: ModelOption[] = [
	{ value: 'haiku', label: 'Haiku', family: 'haiku' },
	{ value: 'sonnet', label: 'Sonnet', family: 'sonnet' },
];
const entry = (over: Partial<ProviderEntry> & Pick<ProviderEntry, 'id' | 'provider_type'>): ProviderEntry => ({
	name: over.id, models: [], default_model: null, auth_kind: 'api', plan_type: null, ...over,
});
const openaiKey = entry({ id: 'oa-key', provider_type: 'openai', models: [{ id: 'gpt-5.5', label: 'GPT-5.5' }] });
const chatgpt = entry({ id: 'oa-sub', provider_type: 'chatgpt', auth_kind: 'subscription', models: [{ id: 'gpt-5.5-codex', label: 'Codex' }], default_model: 'gpt-5.5-codex' });
const gateway = entry({ id: 'gw1', provider_type: 'anthropic', models: [{ id: 'my-model', label: 'Mine' }] });

describe('resolveDefaultModel', () => {
	it('keeps the server default when readiness is unknown or nothing is ready', () => {
		expect(resolveDefaultModel('sonnet', null, [openaiKey], claudeModels)).toBe('sonnet');
		expect(resolveDefaultModel('sonnet', [], [openaiKey], claudeModels)).toBe('sonnet');
	});

	it('picks a ready provider when only OpenAI is connected and the server still says Claude', () => {
		expect(resolveDefaultModel('sonnet', ['openai'], [openaiKey], claudeModels)).toBe('prov:oa-key:gpt-5.5');
		// A subscription row comes first, with its own default model.
		expect(resolveDefaultModel('sonnet', ['openai'], [openaiKey, chatgpt], claudeModels)).toBe('prov:oa-sub:gpt-5.5-codex');
	});

	it('uses a composite server default as is when its provider is ready', () => {
		expect(resolveDefaultModel('prov:oa-key:gpt-5.5', ['openai'], [openaiKey], claudeModels)).toBe('prov:oa-key:gpt-5.5');
		expect(resolveDefaultModel('prov:gw1:my-model', ['gw:gw1'], [gateway], claudeModels)).toBe('prov:gw1:my-model');
	});

	it('never falls back to an Antigravity row on its own; an explicit pick still runs', () => {
		const agyKey = entry({ id: 'agy-key', provider_type: 'antigravity', auth_mode: 'gemini-api-key', models: [{ id: 'gemini-3.1-pro', label: 'Gemini' }] });
		const agyPersonal = entry({ id: 'agy-me', provider_type: 'antigravity', auth_mode: 'oauth-personal', auth_kind: 'subscription', models: [{ id: 'gemini-3.1-pro', label: 'Gemini' }] });
		// Newest rows first, as the worker lists them: still not the default.
		expect(resolveDefaultModel('prov:gone:x', ['antigravity', 'openai', 'claude'], [agyPersonal, agyKey, openaiKey], claudeModels)).toBe('prov:oa-key:gpt-5.5');
		expect(resolveDefaultModel('prov:gone:x', ['antigravity', 'claude'], [agyKey], claudeModels)).toBe('sonnet');
		// Only Antigravity can run: the server default stays (the setup message), never the sign-in.
		expect(resolveDefaultModel('sonnet', ['antigravity'], [agyPersonal], claudeModels)).toBe('sonnet');
		// A composite the owner chose for it is kept while the row can run.
		expect(resolveDefaultModel('prov:agy-key:gemini-3.1-pro', ['antigravity'], [agyKey], claudeModels)).toBe('prov:agy-key:gemini-3.1-pro');
	});

	it('picks the oldest row of a brand, so a newly added key does not take over (#1522)', () => {
		const newerKey = entry({ id: 'oa-new', provider_type: 'openai', models: [{ id: 'gpt-6', label: 'GPT-6' }] });
		// Newest first, as `/api/models` lists them.
		expect(resolveDefaultModel('prov:gone:x', ['openai'], [newerKey, openaiKey], claudeModels)).toBe('prov:oa-key:gpt-5.5');
	});

	it("uses a row's default only when it lists it", () => {
		const stale = entry({ id: 'gw2', provider_type: 'custom', models: [{ id: 'a', label: 'A' }], default_model: 'gone' });
		expect(resolveDefaultModel('sonnet', ['gw:gw2'], [stale], claudeModels)).toBe('prov:gw2:a');
	});

	it('tries provider rows before Claude, as the worker does', () => {
		expect(resolveDefaultModel('prov:gone:x', ['claude', 'openai'], [openaiKey], claudeModels)).toBe('prov:oa-key:gpt-5.5');
		expect(resolveDefaultModel('prov:gone:x', ['claude'], [openaiKey], claudeModels)).toBe('sonnet');
	});

	it('moves off a composite default whose row the worker marks unusable', () => {
		const dead = { ...openaiKey, usable: false };
		expect(resolveDefaultModel('prov:oa-key:gpt-5.5', ['claude'], [dead], claudeModels)).toBe('sonnet');
		expect(resolveDefaultModel('prov:oa-key:gpt-5.5', ['gw:gw1'], [dead, gateway], claudeModels)).toBe('prov:gw1:my-model');
	});

	it("trusts a composite default whose row exists even when its brand is not in ready_providers", () => {
		expect(resolveDefaultModel('prov:oa-key:gpt-5.5', ['claude'], [openaiKey], claudeModels)).toBe('prov:oa-key:gpt-5.5');
		expect(resolveDefaultModel('prov:oa-key:gpt-5.5', ['gw:gw1'], [openaiKey, gateway], claudeModels)).toBe('prov:oa-key:gpt-5.5');
	});

	it('the local fallback skips rows the worker marks unusable', () => {
		const reauth = { ...chatgpt, usable: false };
		expect(resolveDefaultModel('sonnet', ['openai'], [openaiKey, reauth], claudeModels)).toBe('prov:oa-key:gpt-5.5');
	});

	// An older ChatGPT/Codex sign-in is a `custom` row with auth_mode 'chatgpt';
	// the worker counts it as `openai` (credential_gate.provider_id_for_row).
	const legacyCodex = entry({
		id: 'codex-old', provider_type: 'custom', auth_mode: 'chatgpt', auth_kind: 'subscription',
		models: [{ id: 'gpt-5.5-codex', label: 'Codex' }], default_model: 'gpt-5.5-codex',
	});

	it('keeps the server default on a legacy custom+chatgpt row next to an API-key row', () => {
		expect(resolveDefaultModel('prov:codex-old:gpt-5.5-codex', ['openai'], [legacyCodex, openaiKey], claudeModels))
			.toBe('prov:codex-old:gpt-5.5-codex');
		// Locally too, the legacy row is the OpenAI subscription and comes first.
		expect(resolveDefaultModel('sonnet', ['openai'], [openaiKey, legacyCodex], claudeModels))
			.toBe('prov:codex-old:gpt-5.5-codex');
	});

	it('maps a legacy custom+grok row to grok', () => {
		const legacyGrok = entry({ id: 'grok-old', provider_type: 'custom', auth_mode: 'grok', models: [{ id: 'grok-5', label: 'Grok 5' }] });
		expect(resolveDefaultModel('sonnet', ['grok'], [legacyGrok], claudeModels)).toBe('prov:grok-old:grok-5');
	});

	it('treats an explicit empty server default as final even when gw:claude-api is ready', () => {
		const claudeApi = entry({
			id: 'claude-api',
			provider_type: 'anthropic',
			models: [{ id: 'claude-sonnet-5', label: 'Sonnet 5' }],
			default_model: 'claude-sonnet-5',
			usable: true,
		});
		expect(resolveDefaultModel('', ['claude', 'gw:claude-api'], [claudeApi], [])).toBe('');
		expect(resolveDefaultModel('', ['claude', 'openai'], [openaiKey], [])).toBe('');
	});

	it('never falls back to gw:claude-api on its own; an explicit API-key default still runs', () => {
		const claudeApi = entry({
			id: 'claude-api',
			provider_type: 'anthropic',
			models: [{ id: 'claude-sonnet-5', label: 'Sonnet 5' }],
			default_model: 'claude-sonnet-5',
			usable: true,
		});
		expect(resolveDefaultModel('sonnet', ['gw:claude-api'], [claudeApi], claudeModels)).toBe('sonnet');
		expect(resolveDefaultModel('prov:claude-api:claude-sonnet-5', ['gw:claude-api'], [claudeApi], claudeModels))
			.toBe('prov:claude-api:claude-sonnet-5');
	});
});

describe('getDefaultModel', () => {
	const openaiRow = { id: 'oa-key', name: 'OpenAI', provider_type: 'openai', models: [{ id: 'gpt-5.5', label: 'GPT-5.5' }], default_model: 'gpt-5.5' };

	it('computes a default from the ready providers only when the server gives none (older worker)', async () => {
		mocks.get.mockResolvedValueOnce({ models: claudeModels, legacy_map: {}, providers: [openaiRow] });
		await hydrateModelRegistry();
		setReadyProviders(['openai']);
		expect(getDefaultModel()).toBe('prov:oa-key:gpt-5.5');
		setReadyProviders(['claude', 'openai']);
		expect(getDefaultModel()).toBe('sonnet');
		setReadyProviders(null);
	});
});
