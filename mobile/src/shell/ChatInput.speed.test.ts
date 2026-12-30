/**
 * Fast costs more, so the phone never sends it unseen: whatever a send would
 * carry, the composer's line says it, and its bolt turns it off. Through the
 * rendered buttons, which the dock's own functions say nothing about.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import ChatInput from '$lib/components/chat/ChatInput.svelte';
import { api } from '$lib/api/client';
import { getClaudeAuth, hydrateModelRegistry } from '$lib/constants/models';
import { activeSession } from '$lib/stores/active-session';
import { composerPreferences } from '$lib/stores/composer-preferences';
import { sendableComposerBinding } from '$lib/stores/session/composer-binding';
import { platform } from '$lib/stores/platform.svelte';
import '$lib/test-stubs/composer-dom';
import '$lib/test-stubs/composer-range';
import { effortRegistryFixture } from '$lib/test-stubs/effort-registry';
import { installMobileShell } from './register';

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn(async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } })));
});

const FAST_ONLY = 'prov:codex:gpt-6.1-sol';

beforeEach(async () => {
	installMobileShell();
	platform.set('mobile');
	localStorage.clear();
	composerPreferences.set('modelEfforts', {});
	const [codex, ...others] = effortRegistryFixture.providers;
	const registry = vi.spyOn(api, 'get').mockResolvedValue({
		...effortRegistryFixture, claude: { auth_kind: null, plan_type: null },
		providers: [{ ...codex, models: [...codex.models, { id: 'gpt-6.1-sol', label: 'GPT-6.1 Sol', effort_levels: [], default_effort: null, effort_metadata_version: 1 }] }, ...others]
	});
	await hydrateModelRegistry();
	registry.mockRestore();
	activeSession.newChat();
	Object.assign(activeSession.current, { mode: 'chat', bindingUnhydrated: undefined });
});
afterEach(cleanup);

const word = () => document.querySelector<HTMLButtonElement>('[data-line="effort"]');
const said = () => word()?.getAttribute('aria-label') ?? null;
const bolt = () => screen.queryByRole('button', { name: 'Fast mode' });
const sends = () => sendableComposerBinding(activeSession.current).speed;

async function compose(model: string, newSession = false) {
	activeSession.setModelOverride(model);
	await activeSession.setFastMode(true);
	render(ChatInput, { props: { newSession } });
	for (let i = 0; i < 4; i++) await tick();
}

it.each([
	['a model only another worker is signed in for', 'opus', 'Speed: Fast'],
	['a model with Fast and no effort levels', FAST_ONLY, 'Speed: Fast'],
	['a model with both', 'prov:codex:gpt-6-astra', 'Effort: Medium, Fast']
])('shows the Fast an unsent chat sends, and turns it off, on %s', async (_what, model, label) => {
	expect(getClaudeAuth().auth_kind).toBeNull();
	await compose(model);
	expect(sends()).toBe('fast');
	expect(said()).toBe(label);
	// Another worker to run it changes neither what is sent nor what is shown.
	activeSession.setDeviceIntent({ id: 'dev-b', name: 'Worker B' });
	await tick();
	expect([sends(), said()]).toEqual(['fast', label]);

	await fireEvent.click(word()!);
	expect(bolt()!.getAttribute('aria-pressed')).toBe('true');
	await fireEvent.click(bolt()!);
	await tick();
	expect(sends()).toBe('standard');
	expect(bolt()!.getAttribute('aria-pressed')).toBe('false');
});

// The New chat page has no status line: its panel says it.
it('shows the Fast a new session sends in the panel, and turns it off, without a local sign-in', async () => {
	expect(getClaudeAuth().auth_kind).toBeNull();
	await compose('opus', true);
	expect(sends()).toBe('fast');
	expect(word()).toBeNull();
	await fireEvent.click(screen.getByRole('button', { name: 'Tools' }));
	await tick();
	expect(document.querySelector('.composer-panel')!.contains(bolt())).toBe(true);
	expect(bolt()!.getAttribute('aria-pressed')).toBe('true');
	await fireEvent.click(bolt()!);
	await tick();
	expect(sends()).toBe('standard');
	expect(bolt()!.getAttribute('aria-pressed')).toBe('false');
});

it('sends no Fast once the chat moves to a model without it, and draws no bolt', async () => {
	await compose('opus');
	activeSession.setModelOverride('prov:or:z-ai/glm-5.3-flash');
	for (let i = 0; i < 3; i++) await tick();
	expect(sends()).toBe('standard');
	await fireEvent.click(word()!);
	expect(document.querySelector('.composer-line .effort')).not.toBeNull();
	expect(bolt()).toBeNull();
});

it('a locked model still says the speed it sends', async () => {
	Object.assign(activeSession.current, { mode: 'voice' });
	await compose('opus');
	expect(sends()).toBe('fast');
	expect(said()).toBe('Speed: Fast');
	expect(word()!.disabled).toBe(true);
});
