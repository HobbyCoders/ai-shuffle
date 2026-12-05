import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn() }));
const identity = vi.hoisted(() => ({ epoch: 0, listeners: new Set<() => void>() }));
vi.mock('$lib/api/client', () => ({ api: transport, getErrorMessage: (_e: unknown, fallback: string) => fallback }));
vi.mock('$lib/stores/session-owner', () => ({
	sessionOwnerEpoch: () => identity.epoch,
	sessionOwnerBoundary: {
		subscribe(callback: () => void) {
			identity.listeners.add(callback);
			callback();
			return () => identity.listeners.delete(callback);
		}
	}
}));

import VoicePage from './VoicePage.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import { hotkeyPreferences } from '$lib/stores/hotkeyPreferences.svelte';
import { settingsNav } from '$lib/settings/navigation.svelte';
import { get } from 'svelte/store';

const settings = (voice = 'marin', minutes = 60) => ({
	voice_mode_enabled: true,
	voice_model: 'gpt-live-1',
	voice_voice: voice,
	voice_provider_id: null as string | null,
	voice_max_call_minutes: minutes,
	voice_app_tools_enabled: false,
	voice_input_model: 'fal-ai/whisper',
	voice_input_mode: 'auto' as 'auto' | 'toggle',
	voice_input_silence_seconds: 5,
	voice_input_models: [
		{ id: 'fal-ai/whisper', name: 'Whisper (Large v3)', provider: 'fal-ai' },
		{ id: 'openai/gpt-4o-mini-transcribe', name: 'GPT-4o mini Transcribe', provider: 'openai' }
	],
	voice_options: { instructions: '', delegation_instructions: '' },
	model_details: {
		model: 'gpt-live-1',
		transport: 'stream' as const,
		voices: ['marin', 'cedar'].map((id) => ({ id, label: id })),
		runtime_settings: [],
		prompts: [
			{ label: 'Voice conversation prompt', key: 'instructions' as const, text: 'Talk', default_text: 'Talk' },
			{ label: 'Chat agent prompt', key: 'delegation_instructions' as const, text: 'Work', default_text: 'Work' }
		],
		prompt_note: 'Runtime context is appended.',
		preview_note: ''
	}
});
type Settings = ReturnType<typeof settings>;

let server: Settings;
let providers: { id: string; name: string; provider_type?: string }[];

function changeAccount() {
	identity.epoch++;
	for (const listener of identity.listeners) listener();
}

beforeEach(() => {
	transport.get.mockReset();
	transport.put.mockReset();
	changeAccount();
	server = settings();
	providers = [
		{ id: 'openai-key', name: 'OpenAI API key' },
		{ id: '__fal_voice__', name: 'fal.ai' }
	];
	transport.get.mockImplementation(async (path: string) => {
		if (path === '/settings/voice') return structuredClone(server);
		if (path === '/voice/providers') return providers;
		return [];
	});
	transport.put.mockImplementation(async (_path: string, patch: Partial<Settings>) => {
		server = { ...server, ...patch } as Settings;
		return structuredClone(server);
	});
	hotkeyPreferences.setGlobalSttEnabled(false);
	settingsNav.reset();
});
afterEach(() => {
	cleanup();
	resourceSync.clear();
});

async function mountPage() {
	const view = render(VoicePage);
	await waitFor(() => expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe(server.voice_voice));
	return {
		...view,
		remote(value: Settings) {
			server = value;
			resourceSync.invalidate(['settings']);
		}
	};
}

it('switches engines, shows xAI funding and server-provided voices without retaining the OpenAI pin', async () => {
 providers.push({ id: 'xai-key', name: 'xAI API key', provider_type: 'xai' });
 transport.put.mockImplementation(async (_path: string, patch: Partial<Settings>) => {
  server = { ...server, ...patch, voice_voice: 'eve', model_details: {
   ...server.model_details, model: 'grok-voice-latest', voices: [{ id: 'eve', label: 'Eve' }, { id: 'ara', label: 'Ara' }]
  }};
  return structuredClone(server);
 });
 await mountPage();
 await fireEvent.click(screen.getByRole('button', { name: 'Voice engine' }));
 const grok = screen.getByRole('option', { name: 'Grok Voice', description: 'xAI API key' });
 expect(grok.querySelector('[data-provider-logo="grok"]')).toBeTruthy();
 await fireEvent.click(grok);
 await waitFor(() => expect(transport.put).toHaveBeenCalledWith('/settings/voice', { voice_model: 'grok-voice-latest', voice_provider_id: null }));
 await waitFor(() => expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe('eve'));
 expect(screen.getByRole('option', { name: 'Ara' })).toBeTruthy();
 expect(screen.getByText('xAI API key · server VAD')).toBeTruthy();
 expect(screen.getByText('Uses an API key')).toBeTruthy();
 expect(screen.getByRole('button', { name: /Calls run on xAI API key/ })).toBeTruthy();
});

const field = (name: string) => screen.getByLabelText(name) as HTMLInputElement;

describe('Voice page', () => {
	it('saves voice selection without changing the model, provider or capability settings', async () => {
		await mountPage();
		await fireEvent.change(screen.getByRole('combobox', { name: 'Voice' }), { target: { value: 'cedar' } });
		expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_voice: 'cedar' });
	});

	it('saves 0 as no call limit and says so under the label', async () => {
		await mountPage();
		expect(screen.getByText('0 means no limit')).toBeTruthy();
		await fireEvent.input(field('Max call length'), { target: { value: '0' } });
		await fireEvent.blur(field('Max call length'));
		expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_max_call_minutes: 0 });
		expect(await screen.findByText('No limit')).toBeTruthy();
		expect(field('Max call length').value).toBe('0');
		expect(screen.queryByText('0 means no limit')).toBeNull();
	});

	it('rounds a small positive limit up to 1 minute, never to unlimited', async () => {
		await mountPage();
		await fireEvent.input(field('Max call length'), { target: { value: '0.4' } });
		await fireEvent.blur(field('Max call length'));
		expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_max_call_minutes: 1 });
		await fireEvent.input(field('Max call length'), { target: { value: '12.6' } });
		await fireEvent.blur(field('Max call length'));
		expect(transport.put).toHaveBeenLastCalledWith('/settings/voice', { voice_max_call_minutes: 13 });
	});
});

describe('Calls run on', () => {
	it('offers a select when several providers can fund calls, showing the first by name until one is pinned', async () => {
		providers = [
			{ id: 'zeta', name: 'Zeta key' },
			{ id: 'alpha', name: 'Alpha key' }
		];
		await mountPage();
		const select = (await screen.findByRole('combobox', { name: 'Calls run on' })) as HTMLSelectElement;
		expect(select.value).toBe('alpha');
		await fireEvent.change(select, { target: { value: 'zeta' } });
		expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_provider_id: 'zeta' });
	});
});

describe('mounted voice settings synchronization', () => {
	it('refreshes controls without sending settings writes', async () => {
		const view = await mountPage();
		view.remote(settings('cedar', 90));
		await waitFor(() => expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe('cedar'));
		expect(field('Max call length').value).toBe('90');
		expect(transport.put).not.toHaveBeenCalled();
	});

	it('keeps an uncommitted minutes field while other controls refresh', async () => {
		const view = await mountPage();
		await fireEvent.input(field('Max call length'), { target: { value: '123' } });
		view.remote(settings('cedar', 90));
		await waitFor(() => expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe('cedar'));
		expect(field('Max call length').value).toBe('123');
		expect(transport.put).not.toHaveBeenCalled();
	});

	it('prevents an old editor from saving after an account change', async () => {
		await mountPage();
		await fireEvent.input(field('Max call length'), { target: { value: '123' } });
		changeAccount();
		await fireEvent.blur(field('Max call length'));
		expect(transport.put).not.toHaveBeenCalled();
	});
});
