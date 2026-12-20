import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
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

const CODEX = 'gpt-live-1-codex';
const LABEL = 'GPT-Live-1.1 · ChatGPT subscription';
const CODEX_12 = 'gpt-live-1.2-codex';
const LABEL_12 = 'GPT-Live-1.2 · ChatGPT subscription';
const UNAVAILABLE =
	"ChatGPT voice isn't ready yet. Voice components are still installing; start a call to finish setup.";
const PREVIEW_NOTE = "Uses your ChatGPT subscription login. Samples count toward your usage.";
/** openai/codex RealtimeVoicesList::builtin().v3, mirrored by app.core.voice_models.CODEX_VOICES. */
const CODEX_VOICES = ['juniper', 'maple', 'spruce', 'ember', 'vale', 'breeze', 'arbor', 'sol', 'cove', 'aube', 'bubbie', 'haetsal', 'hanul', 'himari', 'leher', 'miko', 'neer', 'porto', 'rindo', 'rio', 'rivage', 'selva', 'sonna', 'tinta', 'viola'];
const cap = (id: string) => id.charAt(0).toUpperCase() + id.slice(1);
/** No warning framing anywhere on the page for the subscription engine. */
const SCARY = /unofficial|unsupported|may stop working|refuse access/i;

type Details = Record<string, unknown>;
let server: Record<string, unknown> & { voice_model: string; voice_voice: string; model_details: Details };
let providers: { id: string; name: string; provider_type?: string }[];
let runtimeAvailable: boolean;

/** Server rule: model_details describe the CURRENTLY selected engine only. */
function serve(patch: Record<string, unknown> = {}) {
	const next = { ...server, ...patch } as typeof server;
	const codex = next.voice_model === CODEX || next.voice_model === CODEX_12;
	server = {
		...next,
		voice_voice: codex ? (CODEX_VOICES.includes(next.voice_voice) ? next.voice_voice : 'cove') : next.voice_voice,
		voice_options: { ...(server.voice_options as object), ...((patch.voice_options as object) ?? {}) },
		model_details: codex
			? {
					...next.model_details,
					model: next.voice_model,
					label: next.voice_model === CODEX_12 ? LABEL_12 : LABEL,
					available: runtimeAvailable,
					unavailable_reason: runtimeAvailable ? null : UNAVAILABLE,
					voices: CODEX_VOICES.map((id) => ({ id, label: cap(id) })),
					preview_note: PREVIEW_NOTE
				}
			: { ...next.model_details, model: next.voice_model }
	};
	return structuredClone(server);
}

beforeEach(() => {
	transport.get.mockReset();
	transport.put.mockReset();
	identity.epoch++;
	for (const listener of identity.listeners) listener();
	runtimeAvailable = true;
	server = {
		voice_mode_enabled: true,
		voice_model: 'gpt-live-1',
		voice_voice: 'marin',
		voice_provider_id: null,
		voice_max_call_minutes: 60,
		voice_app_tools_enabled: false,
		voice_input_model: 'fal-ai/whisper',
		voice_input_mode: 'auto',
		voice_input_silence_seconds: 5,
		voice_input_models: [{ id: 'fal-ai/whisper', name: 'Whisper (Large v3)', provider: 'fal-ai' }],
		voice_options: { instructions: '', delegation_instructions: '', mic_threshold_db: -42 },
		model_details: {
			model: 'gpt-live-1',
			transport: 'stream',
			voices: [{ id: 'marin', label: 'marin' }],
			runtime_settings: [],
			prompts: [],
			prompt_note: '',
			preview_note: ''
		}
	};
	providers = [
		{ id: 'openai-key', name: 'OpenAI API key', provider_type: 'openai' },
		{ id: 'xai-key', name: 'xAI API key', provider_type: 'xai' },
		{ id: 'chatgpt-login', name: 'ChatGPT Plus', provider_type: 'chatgpt' }
	];
	transport.get.mockImplementation(async (path: string) => {
		if (path === '/settings/voice') return structuredClone(server);
		if (path === '/voice/providers') return providers;
		return [];
	});
	transport.put.mockImplementation(async (_path: string, patch: Record<string, unknown>) => serve(patch));
	hotkeyPreferences.setGlobalSttEnabled(false);
	settingsNav.reset();
});
afterEach(() => {
	cleanup();
	resourceSync.clear();
	vi.unstubAllGlobals();
});

async function mountPage() {
	const view = render(VoicePage);
	await waitFor(() => expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe(server.voice_voice));
	await waitFor(() => expect(transport.get.mock.calls.some(([path]) => path === '/voice/providers')).toBe(true));
	return view;
}

const engine = () => screen.getByRole('button', { name: 'Voice engine' });
const engineOptions = () => within(screen.getByRole('listbox', { name: 'Voice engine' })).getAllByRole('option');
async function selectEngine(id: string) {
	if (engine().getAttribute('aria-expanded') !== 'true') await fireEvent.click(engine());
	await fireEvent.click(engineOptions().find((option) => option.dataset.value === id)!);
}
const rowOf = (el: HTMLElement) => el.closest('[data-setting-anchor]') as HTMLElement;

describe('GPT-Live-1.1 · ChatGPT subscription', () => {
	it('plays and stops the selected login’s sample, caching only for the same login and model', async () => {
		providers.push({ id: 'chatgpt-2', name: 'ChatGPT Pro', provider_type: 'chatgpt' });
		serve({ voice_model: CODEX_12, voice_voice: 'sol', voice_provider_id: 'chatgpt-2' });
		const play = vi.fn().mockResolvedValue(undefined);
		const pause = vi.fn();
		vi.stubGlobal('Audio', class { play = play; pause = pause; });
		const revoke = vi.fn();
		vi.stubGlobal('URL', class extends URL {
			static createObjectURL = vi.fn(() => 'blob:sample');
			static revokeObjectURL = revoke;
		});
		const fetchSample = vi.fn().mockResolvedValue({ ok: true, blob: async () => new Blob() });
		vi.stubGlobal('fetch', fetchSample);
		const view = await mountPage();
		const start = () => fireEvent.click(screen.getByRole('button', { name: 'Play Sol sample' }));
		await start();
		await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
		expect(JSON.parse(fetchSample.mock.calls[0][1].body)).toEqual({ model: CODEX_12, voice: 'sol', provider_id: 'chatgpt-2' });
		await fireEvent.click(screen.getByRole('button', { name: 'Stop Sol sample' }));
		expect(pause).toHaveBeenCalledOnce();
		await start();
		expect(fetchSample).toHaveBeenCalledOnce();
		const login = screen.getByRole('combobox', { name: 'Calls run on' });
		await fireEvent.change(login, { target: { value: 'chatgpt-login' } });
		await waitFor(() => expect(pause).toHaveBeenCalledTimes(2));
		await start();
		await waitFor(() => expect(play).toHaveBeenCalledTimes(3));
		expect(JSON.parse(fetchSample.mock.calls[1][1].body).provider_id).toBe('chatgpt-login');
		await selectEngine(CODEX);
		await waitFor(() => expect(engine().textContent?.trim()).toBe(LABEL));
		await start();
		await waitFor(() => expect(play).toHaveBeenCalledTimes(4));
		expect(JSON.parse(fetchSample.mock.calls[2][1].body)).toEqual({ model: CODEX, voice: 'sol', provider_id: 'chatgpt-login' });
		view.unmount();
		expect(revoke).toHaveBeenCalledTimes(3);
	});

	it('never samples the old voice while a voice change is saving, and restores it when the save fails', async () => {
		serve({ voice_model: CODEX_12, voice_voice: 'cove' });
		const play = vi.fn().mockResolvedValue(undefined);
		const pause = vi.fn();
		vi.stubGlobal('Audio', class { play = play; pause = pause; });
		vi.stubGlobal('URL', class extends URL {
			static createObjectURL = vi.fn(() => 'blob:sample');
			static revokeObjectURL = vi.fn();
		});
		const fetchSample = vi.fn().mockResolvedValue({ ok: true, blob: async () => new Blob() });
		vi.stubGlobal('fetch', fetchSample);
		await mountPage();
		const picker = () => screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement;
		const sample = () => screen.getByRole('button', { name: /sample$/ }) as HTMLButtonElement;
		let release!: () => void;
		const holdSave = () =>
			transport.put.mockImplementationOnce(
				(_path: string, patch: Record<string, unknown>) =>
					new Promise((resolve) => (release = () => resolve(serve(patch))))
			);

		// Cove is downloaded and playing when the voice changes.
		await fireEvent.click(sample());
		await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
		holdSave();
		await fireEvent.change(picker(), { target: { value: 'juniper' } });
		expect(pause).toHaveBeenCalledTimes(1);
		expect(sample().disabled).toBe(true);
		await fireEvent.click(sample());
		expect(play).toHaveBeenCalledTimes(1);
		expect(fetchSample).toHaveBeenCalledTimes(1);
		release();
		await waitFor(() => expect(sample().disabled).toBe(false));
		expect(sample().getAttribute('aria-label')).toBe('Play Juniper sample');
		await fireEvent.click(sample());
		await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
		expect(JSON.parse(fetchSample.mock.calls[1][1].body).voice).toBe('juniper');

		// A failed change puts the picker back, so Play and the picker agree again.
		transport.put.mockRejectedValueOnce(new Error('offline'));
		await fireEvent.change(picker(), { target: { value: 'maple' } });
		await waitFor(() => expect(picker().value).toBe('juniper'));
		await waitFor(() => expect(sample().disabled).toBe(false));
		expect(sample().getAttribute('aria-label')).toBe('Play Juniper sample');
		expect(fetchSample).toHaveBeenCalledTimes(2);

		// A save that leaves the voice, engine and login alone does not hold Play.
		holdSave();
		await fireEvent.click(screen.getByRole('switch', { name: 'Voice calls' }));
		expect(sample().disabled).toBe(false);
		release();
		await waitFor(() => expect(server.voice_mode_enabled).toBe(false));
	});

	it('holds Play while an engine change is saving', async () => {
		serve({ voice_model: CODEX_12, voice_voice: 'cove' });
		const fetchSample = vi.fn();
		vi.stubGlobal('fetch', fetchSample);
		await mountPage();
		const sample = () => screen.getByRole('button', { name: /sample$/ }) as HTMLButtonElement;
		let release!: () => void;
		transport.put.mockImplementationOnce(
			(_path: string, patch: Record<string, unknown>) =>
				new Promise((resolve) => (release = () => resolve(serve(patch))))
		);
		await selectEngine(CODEX);
		expect(sample().disabled).toBe(true);
		await fireEvent.click(sample());
		expect(fetchSample).not.toHaveBeenCalled();
		release();
		await waitFor(() => expect(engine().textContent?.trim()).toBe(LABEL));
		expect(sample().disabled).toBe(false);
	});

	it('is offered in the picker but never the default', async () => {
		await mountPage();
		expect(engine().textContent?.trim()).toBe('GPT Live 1');
		await fireEvent.click(engine());
		expect(engineOptions().map((o) => [o.dataset.value, o.getAttribute('aria-label')])).toEqual([
			['gpt-live-1', 'GPT Live 1'],
			['grok-voice-latest', 'Grok Voice'],
			['grok-voice-supergrok', 'Grok voice (SuperGrok subscription)'],
			[CODEX, LABEL]
		]);
		expect(transport.put).not.toHaveBeenCalled();
	});

	it('selecting it is the opt-in: saves the engine with the old API pin cleared and uses its own voices', async () => {
		server.voice_provider_id = 'openai-key';
		await mountPage();
		await selectEngine(CODEX);
		await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: CODEX, voice_provider_id: null }));
		await waitFor(() => expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe('cove'));
		expect(screen.getByRole('option', { name: 'Cove' })).toBeTruthy();
		expect(screen.queryByRole('option', { name: 'marin' })).toBeNull();
		expect(screen.getByText('ChatGPT subscription login · server VAD')).toBeTruthy();
		expect(screen.getByText("Doesn't fall back to an API key")).toBeTruthy();
		// Connected and ready: no note under the engine, and nothing styled as a warning.
		expect(document.querySelector('.chatgpt-help')).toBeNull();
		expect(document.querySelector('.st-banner')).toBeNull();
		expect(document.body.textContent).not.toMatch(SCARY);
	});

	it('lets the user pick between several ChatGPT logins and lists only those', async () => {
		providers.push({ id: 'chatgpt-2', name: 'ChatGPT Pro', provider_type: 'chatgpt' });
		serve({ voice_model: CODEX });
		await mountPage();
		const select = screen.getByRole('combobox', { name: 'Calls run on' }) as HTMLSelectElement;
		expect(Array.from(select.options).map((o) => o.textContent)).toEqual(['ChatGPT Plus', 'ChatGPT Pro']);
		await fireEvent.change(select, { target: { value: 'chatgpt-2' } });
		await waitFor(() => expect(transport.put).toHaveBeenLastCalledWith('/settings/voice', { voice_provider_id: 'chatgpt-2' }));
	});

	it('says a ChatGPT login is needed when none is connected, even with API keys present', async () => {
		providers = providers.filter((p) => p.provider_type !== 'chatgpt');
		serve({ voice_model: CODEX });
		await mountPage();
		const connect = await screen.findAllByRole('button', { name: /Connect ChatGPT/ });
		expect(rowOf(engine()).textContent).toContain('Needs a ChatGPT login');
		expect(screen.getByText(/Connect your ChatGPT login in Settings → Providers to use this\./)).toBeTruthy();
		expect(document.querySelector('.st-banner')).toBeNull();
		expect(document.body.textContent).not.toMatch(SCARY);
		await fireEvent.click(connect[0]);
		expect(settingsNav.category).toBe('providers');
		expect(screen.queryByText('OpenAI API key')).toBeNull();
	});

	it('shows the sanitized unavailable reason and a saved selection, not a traceback', async () => {
		runtimeAvailable = false;
		serve({ voice_model: CODEX });
		await mountPage();
		expect(engine().textContent?.trim()).toBe(LABEL);
		const note = screen.getAllByRole('status').find((el) => el.textContent?.includes(UNAVAILABLE));
		expect(note).toBeTruthy();
		expect(note?.closest('.chatgpt-help')).toBeTruthy();
		expect(document.querySelector('.st-banner')).toBeNull();
		expect(rowOf(engine()).textContent).toContain('Not ready yet');
		expect((screen.getByRole('button', { name: 'Play Cove sample' }) as HTMLButtonElement).disabled).toBe(true);
		expect(document.body.textContent).not.toMatch(/on this system|glibc|Traceback|Error:|ImportError|OSError/);
		expect(document.body.textContent).not.toMatch(SCARY);
	});

	it('offers exactly the engines the server lists, including GPT-Live-1.1 when available', async () => {
		server.voice_engines = [
			{ id: 'gpt-live-1', label: 'GPT Live 1', funding: 'openai' },
			{ id: 'gpt-live-1.1', label: 'GPT-Live-1.1', funding: 'openai' },
			{ id: 'grok-voice-latest', label: 'Grok Voice', funding: 'xai' },
			{ id: CODEX, label: LABEL, funding: 'chatgpt' }
		];
		await mountPage();
		await fireEvent.click(engine());
		expect(engineOptions().map((o) => o.dataset.value)).toEqual(['gpt-live-1', 'gpt-live-1.1', 'grok-voice-latest', CODEX]);
		await selectEngine('gpt-live-1.1');
		// Same funding family: the provider is left out so the server keeps a fitting pin.
		await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: 'gpt-live-1.1' }));
		await waitFor(() => expect(engine().textContent?.trim()).toBe('GPT-Live-1.1'));
		expect(screen.getByRole('button', { name: /Calls run on OpenAI API key/ })).toBeTruthy();
		expect((screen.getByRole('button', { name: 'Play marin sample' }) as HTMLButtonElement).disabled).toBe(false);
	});
});

describe('GPT-Live-1.2 on the API and on the ChatGPT subscription', () => {
	const NEW_VOICES = ['tanyang', 'bailin', 'senda', 'lino', 'yaz', 'orkun', 'sandeul', 'aabha', 'yomna', 'nader'];
	beforeEach(() => {
		server.voice_engines = [
			{ id: 'gpt-live-1', label: 'GPT Live 1', funding: 'openai' },
			{ id: 'gpt-live-1.2', label: 'GPT-Live-1.2', funding: 'openai' },
			{ id: 'grok-voice-latest', label: 'Grok Voice', funding: 'xai' },
			{ id: CODEX, label: LABEL, funding: 'chatgpt' },
			{ id: CODEX_12, label: LABEL_12, funding: 'chatgpt' }
		];
	});

	it('lists each 1.2 engine under its own funding', async () => {
		await mountPage();
		await fireEvent.click(engine());
		const listbox = screen.getByRole('listbox', { name: 'Voice engine' });
		const group = (name: string) =>
			within(within(listbox).getByRole('group', { name })).getAllByRole('option').map((o) => o.dataset.value);
		expect(group('OpenAI API key')).toEqual(['gpt-live-1', 'gpt-live-1.2']);
		expect(group('ChatGPT subscription')).toEqual([CODEX, CODEX_12]);
		expect(transport.put).not.toHaveBeenCalled();
	});

	it('the subscription 1.2 engine is a login engine with its own name and no API-key fallback', async () => {
		server.voice_provider_id = 'openai-key';
		await mountPage();
		await selectEngine(CODEX_12);
		await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: CODEX_12, voice_provider_id: null }));
		await waitFor(() => expect(engine().textContent?.trim()).toBe(LABEL_12));
		expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe('cove');
		expect(screen.getByText('ChatGPT subscription login · server VAD')).toBeTruthy();
		expect(screen.getByText("Doesn't fall back to an API key")).toBeTruthy();
		expect((screen.getByRole('button', { name: 'Play Cove sample' }) as HTMLButtonElement).disabled).toBe(false);
		// The only ChatGPT login funds it; the pinned OpenAI key never does.
		expect(screen.getByRole('button', { name: /Calls run on ChatGPT Plus/ })).toBeTruthy();
		expect(screen.queryByRole('button', { name: /Calls run on OpenAI API key/ })).toBeNull();
		for (const voice of NEW_VOICES) expect(screen.queryByRole('option', { name: cap(voice) })).toBeNull();
	});

	it('the API 1.2 engine runs on the OpenAI key with the voices the server lists', async () => {
		const voices = ['marin', ...NEW_VOICES].map((id) => ({ id, label: cap(id) }));
		transport.put.mockImplementation(async (_path: string, patch: Record<string, unknown>) =>
			serve({ ...patch, ...(patch.voice_model === 'gpt-live-1.2' ? { model_details: { ...server.model_details, voices } } : {}) })
		);
		await mountPage();
		await selectEngine('gpt-live-1.2');
		await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: 'gpt-live-1.2' }));
		await waitFor(() => expect(engine().textContent?.trim()).toBe('GPT-Live-1.2'));
		expect(screen.getByRole('button', { name: /Calls run on OpenAI API key/ })).toBeTruthy();
		for (const voice of NEW_VOICES) expect(screen.getByRole('option', { name: cap(voice) })).toBeTruthy();
		await fireEvent.change(screen.getByRole('combobox', { name: 'Voice' }), { target: { value: 'tanyang' } });
		await waitFor(() => expect(transport.put).toHaveBeenLastCalledWith('/settings/voice', { voice_voice: 'tanyang' }));
		expect((screen.getByRole('button', { name: 'Play Tanyang sample' }) as HTMLButtonElement).disabled).toBe(false);
	});

	describe('a version change keeps the pinned account', () => {
		const callsRunOn = () => screen.getByRole('combobox', { name: 'Calls run on' }) as HTMLSelectElement;
		/** Server rule: no pin means the first eligible row by name; `only` alone can fund `model`. */
		function serveWithAccess(model: string, only: string, firstByName: string) {
			transport.put.mockImplementation(async (_path: string, patch: Record<string, unknown>) => {
				const pin = 'voice_provider_id' in patch ? (patch.voice_provider_id as string | null) : (server.voice_provider_id as string | null);
				if (patch.voice_model === model && (pin ?? firstByName) !== only) throw new Error('400: not available for this key');
				return serve(patch);
			});
		}

		it('API key: 1.2 on a pinned key that does not sort first', async () => {
			providers = [
				{ id: 'key-a', name: 'A key', provider_type: 'openai' },
				{ id: 'key-b', name: 'B key', provider_type: 'openai' },
				{ id: 'chatgpt-login', name: 'ChatGPT Plus', provider_type: 'chatgpt' }
			];
			server.voice_provider_id = 'key-b';
			serveWithAccess('gpt-live-1.2', 'key-b', 'key-a');
			await mountPage();
			expect(callsRunOn().value).toBe('key-b');
			await selectEngine('gpt-live-1.2');
			await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: 'gpt-live-1.2' }));
			await waitFor(() => expect(engine().textContent?.trim()).toBe('GPT-Live-1.2'));
			expect(server.voice_provider_id).toBe('key-b');
			expect(callsRunOn().value).toBe('key-b');
			// Back to GPT Live 1: still the same family, still key B.
			await selectEngine('gpt-live-1');
			await waitFor(() => expect(transport.put).toHaveBeenLastCalledWith('/settings/voice', { voice_model: 'gpt-live-1' }));
			await waitFor(() => expect(engine().textContent?.trim()).toBe('GPT Live 1'));
			expect(callsRunOn().value).toBe('key-b');
		});

		it('ChatGPT subscription: 1.1 to 1.2 on the second login', async () => {
			providers.push({ id: 'chatgpt-2', name: 'ChatGPT Pro', provider_type: 'chatgpt' });
			serve({ voice_model: CODEX, voice_voice: 'sol', voice_provider_id: 'chatgpt-2' });
			serveWithAccess(CODEX_12, 'chatgpt-2', 'chatgpt-login');
			await mountPage();
			expect(callsRunOn().value).toBe('chatgpt-2');
			await selectEngine(CODEX_12);
			await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: CODEX_12 }));
			await waitFor(() => expect(engine().textContent?.trim()).toBe(LABEL_12));
			expect(callsRunOn().value).toBe('chatgpt-2');
			expect((screen.getByRole('combobox', { name: 'Voice' }) as HTMLSelectElement).value).toBe('sol');
		});

		it('a different funding family still clears the pin', async () => {
			providers.push({ id: 'chatgpt-2', name: 'ChatGPT Pro', provider_type: 'chatgpt' });
			serve({ voice_model: CODEX_12, voice_provider_id: 'chatgpt-2' });
			await mountPage();
			await selectEngine('gpt-live-1');
			await waitFor(() => expect(transport.put).toHaveBeenCalledExactlyOnceWith('/settings/voice', { voice_model: 'gpt-live-1', voice_provider_id: null }));
		});
	});
});
