/**
 * A picker given its own catalog (Settings → Models → Dictation lists voice
 * models) does not depend on the chat model registry: while `/models` is still
 * out or failed, a search with no matches says "No models found", not
 * "Loading models…". Its own file: the registry starts unhydrated here, and
 * hydration state is module-level.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, expect, it, vi } from 'vitest';
import ModelPicker from './ModelPicker.svelte';
import { registryLoadState } from '$lib/constants/models';
import type { PickerCatalog } from '$lib/constants/model-picker';

vi.mock('$lib/api/client', () => ({ api: { get: vi.fn(() => new Promise(() => {})), patch: vi.fn(), post: vi.fn() } }));

const voiceCatalog: PickerCatalog = {
	groups: [{ key: 'voice', name: 'Voice', subtext: null, glyph: 'openai', isApi: false }],
	options: [{ value: 'whisper-1', label: 'Whisper', description: 'whisper-1', groupKey: 'voice', group: 'Voice', groupSubtext: null }]
} as PickerCatalog;

afterEach(() => { cleanup(); document.body.innerHTML = ''; });

it('an independent catalog ignores the chat registry load state', async () => {
	expect(registryLoadState()).toBe('loading');
	render(ModelPicker, { props: { value: 'whisper-1', catalogOverride: voiceCatalog, formSelect: true, allowCustom: false, onSelect: vi.fn() } });
	await fireEvent.click(screen.getByRole('button', { name: /Whisper/ }));
	expect(screen.getByRole('option', { name: /Whisper/ })).toBeTruthy();
	await fireEvent.input(screen.getByLabelText('Search models'), { target: { value: 'no-such-model' } });
	expect(screen.getByText('No models found')).toBeTruthy();
	expect(screen.queryByText('Loading models…')).toBeNull();
});
