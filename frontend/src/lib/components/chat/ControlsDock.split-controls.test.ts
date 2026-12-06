import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import { get } from 'svelte/store';
import { activeSession } from '$lib/stores/active-session';
import { appMode, type SessionMode } from '$lib/stores/sessionMode.svelte';
import ControlsDock from './ControlsDock.svelte';
import { type VoiceSessionConfig } from '$lib/api/voice';
import { resourceSync } from '$lib/services/resource-sync';
import '../../test-stubs/composer-dom';
import { api, getUsageLimits } from '$lib/api/client';
import { getModels, hydrateModelRegistry } from '$lib/constants/models';

vi.hoisted(() => {
	// Every API read 404s; the event feed of the session a test opens stays
	// pending instead, because a 404 there means the session does not exist and
	// the store leaves it (#1908).
	vi.stubGlobal('fetch', vi.fn((url: unknown) => String(url).includes('/events?')
		? new Promise(() => {})
		: Promise.resolve({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) })));
});

vi.mock('$lib/api/client', async (importOriginal) => {
	const actual = await importOriginal<Record<string, unknown>>();
	return {
		...actual,
		getUsageLimits: vi.fn().mockResolvedValue({
			available: false,
			buckets: {},
			provider_buckets: {}
		})
	};
});

// The dock reads its lane off `$activeSession.mode`. A new session opens on
// the owner's last project choice: clearing the project makes it one without
// ('chat') and picking one makes it a project session ('code') — so that is
// how a test puts the dock in either. Every test starts (and leaves) with a
// project picked.
function setLane(mode: Exclude<SessionMode, 'voice'>) {
	appMode.set(mode);
	if (mode === 'chat') activeSession.clearProject({ user: true });
	activeSession.newChat();
	if (mode === 'code') activeSession.setProject('proj-dock', null);
	expect(get(activeSession).mode).toBe(mode);
}

beforeEach(async () => {
 setLane('code');
 const registryGet = vi.spyOn(api, 'get').mockResolvedValue({ models: getModels(), providers: [], claude: { auth_kind: 'subscription', plan_type: null } });
 await hydrateModelRegistry();
 registryGet.mockRestore();
});
afterEach(() => {
	cleanup();
	setLane('code');
});
afterAll(() => vi.unstubAllGlobals());

function renderDock(props: Record<string, unknown> = {}) {
	return render(ControlsDock, {
		props: {
			...props
		}
	});
}

describe('ControlsDock split controls', () => {
 it('keeps a pinned voice session stable through updates and a settings refresh', async () => {
  let resolveConfig!: (config: VoiceSessionConfig) => void;
  const request = vi.spyOn(api, 'get').mockImplementation(path => path.endsWith('/config')
   ? new Promise(resolve => { resolveConfig = resolve; }) : Promise.resolve({}));
  activeSession.switchSession('voice-binding');
  await waitFor(() => expect(get(activeSession).sessionId).toBe('voice-binding'));
  activeSession.reconcileSessionMode([{ id: 'voice-binding', mode: 'voice' }]);
  activeSession.setModelOverride('sonnet');
  renderDock();
  await waitFor(() => expect(resolveConfig).toBeTypeOf('function'));
  resolveConfig({ model: 'gpt-live-1', voice: 'alloy', provider_id: 'voice-provider' });
  const button = await screen.findByRole('button', { name: 'Model: Sonnet' });
  const configCalls = () => request.mock.calls.filter(([path]) => path.endsWith('/config')).length;
  expect(configCalls()).toBe(1);
  await fireEvent.click(button);
  activeSession.addSystemMessage('Voice transcript updated');
  activeSession.setModelOverride('opus');
  await tick();
  expect(screen.getByRole('listbox', { name: 'Model' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Model: Opus' })).toBeTruthy();
  expect(configCalls()).toBe(1);
  resourceSync.invalidate(['settings']);
  await waitFor(() => expect(configCalls()).toBe(2));
  expect(screen.getByRole('button', { name: 'Model: Opus' })).toBeTruthy();
  expect(screen.getByRole('listbox', { name: 'Model' })).toBeTruthy();
  resolveConfig({ model: 'gpt-realtime-2.1', voice: 'alloy', provider_id: 'voice-provider' });
  await waitFor(() => expect((screen.getByRole('button', { name: 'Model: GPT Realtime 2.1' }) as HTMLButtonElement).disabled).toBe(true));
  expect(screen.queryByRole('listbox', { name: 'Model' })).toBeNull();
  expect(get(activeSession).modelOverride).toBe('opus');
  activeSession.reconcileSessionMode([{ id: 'voice-binding', mode: 'code' }]);
  await waitFor(() => expect((screen.getByRole('button', { name: 'Model: Opus' }) as HTMLButtonElement).disabled).toBe(false));
  request.mockRestore();
 });
 it('discards a pending voice config when switching sessions or leaving voice mode', async () => {
  const pending = new Map<string, (config: VoiceSessionConfig) => void>();
  const request = vi.spyOn(api, 'get').mockImplementation(path => path.endsWith('/config')
   ? new Promise(resolve => { pending.set(path, resolve); }) : Promise.resolve({}));
  activeSession.switchSession('voice-old');
  await waitFor(() => expect(get(activeSession).sessionId).toBe('voice-old'));
  activeSession.reconcileSessionMode([{ id: 'voice-old', mode: 'voice' }]);
  renderDock();
  await waitFor(() => expect(pending.has('/voice/sessions/voice-old/config')).toBe(true));
  activeSession.switchSession('voice-new');
  await waitFor(() => expect(get(activeSession).sessionId).toBe('voice-new'));
  activeSession.reconcileSessionMode([{ id: 'voice-new', mode: 'voice' }]);
  activeSession.setModelOverride('sonnet');
  await waitFor(() => expect(pending.has('/voice/sessions/voice-new/config')).toBe(true));
  pending.get('/voice/sessions/voice-new/config')!({ model: 'gpt-live-1', voice: 'alloy', provider_id: null });
  await screen.findByRole('button', { name: 'Model: Sonnet' });
  pending.get('/voice/sessions/voice-old/config')!({ model: 'gpt-live-1', voice: 'alloy', provider_id: null, options: { delegation_type: 'responses' } });
  await tick();
  expect((screen.getByRole('button', { name: 'Model: Sonnet' }) as HTMLButtonElement).disabled).toBe(false);
  resourceSync.invalidate(['settings']);
  await waitFor(() => expect(request.mock.calls.filter(([path]) => path.endsWith('/config')).length).toBe(3));
  activeSession.reconcileSessionMode([{ id: 'voice-new', mode: 'chat' }]);
  await tick();
  pending.get('/voice/sessions/voice-new/config')!({ model: 'gpt-realtime-2.1', voice: 'alloy', provider_id: null });
  await tick();
  expect((screen.getByRole('button', { name: 'Model: Sonnet' }) as HTMLButtonElement).disabled).toBe(false);
  expect(get(activeSession).modelOverride).toBe('sonnet');
  request.mockRestore();
 });

	// #1526: the phone sheet closes its picker on a choice; the desktop does the
	// same, and the context-window controls are in the panel when it reopens.
	it('closes the model picker after a model is chosen, as on the phone, with context on reopen', async () => {
		const registryGet = vi.spyOn(api, 'get').mockResolvedValue({ models: getModels(), providers: [], claude: { auth_kind: 'subscription', plan_type: null } });
		await hydrateModelRegistry();
		registryGet.mockRestore();
		renderDock();

		await fireEvent.click(screen.getByRole('button', { name: /^model:/i }));
		expect(screen.getByRole('dialog', { name: /choose model/i })).toBeTruthy();

		await fireEvent.click(screen.getByRole('option', { name: /opus/i }));
		expect(get(activeSession).modelOverride).toBe('opus');
		expect(screen.queryByRole('dialog', { name: /choose model/i })).toBeNull();
		expect(document.activeElement).toBe(screen.getByRole('button', { name: /^model:/i }));

		await fireEvent.click(screen.getByRole('button', { name: /^model:/i }));
		expect(screen.getByRole('radiogroup', { name: /context window/i })).toBeTruthy();
	});

	// #1526: with no level pinned the slider rests on the model's default, so the
	// chip and the card name that level instead of a bare "Auto".
	it('names the model-default effort level the slider marks while nothing is pinned', async () => {
		const registryGet = vi.spyOn(api, 'get').mockResolvedValue({ models: getModels(), providers: [], claude: { auth_kind: 'subscription', plan_type: null } });
		await hydrateModelRegistry();
		registryGet.mockRestore();
		activeSession.setModelOverride('claude-sonnet-5-5');
		activeSession.setEffortLevelOverride(null, false);
		renderDock();
		await tick();

		const chip = screen.getByRole('button', { name: /^effort:/i });
		expect(chip.textContent?.trim()).toBe('Auto (Medium)');
		await fireEvent.click(chip);
		expect(document.querySelector('[data-effort-value]')?.textContent).toBe('Auto (Medium)');
		expect(screen.getByRole('slider', { name: /reasoning effort/i }).getAttribute('aria-valuetext')).toBe('Auto (Medium)');

		// A pinned level reads as just that level.
		activeSession.setEffortLevelOverride('high', false);
		await tick();
		expect(chip.textContent?.trim()).toBe('High');
	});

	it('closes the model picker when Tab moves focus out of it, leaving focus there (#1407)', async () => {
		renderDock();
		const chip = screen.getByRole('button', { name: /^model:/i });
		await fireEvent.click(chip);
		const dialog = screen.getByRole('dialog', { name: /choose model/i });
		const search = screen.getByRole('textbox', { name: /search models/i });

		// Within the popover, or back to its own chip: still open.
		const star = dialog.querySelector<HTMLButtonElement>('.mpp-row button')!;
		await fireEvent.focusOut(search, { relatedTarget: star });
		await fireEvent.focusOut(search, { relatedTarget: chip });
		// Focus going nowhere (a press on plain panel text) is not leaving.
		await fireEvent.focusOut(search, { relatedTarget: null });
		expect(screen.getByRole('dialog', { name: /choose model/i })).toBeTruthy();

		// Shift+Tab past the chip to the next dock control: closed.
		const other = screen.getByRole('button', { name: /^effort:/i });
		other.focus();
		await fireEvent.focusOut(chip, { relatedTarget: other });
		expect(screen.queryByRole('dialog', { name: /choose model/i })).toBeNull();
		expect(chip.getAttribute('aria-expanded')).toBe('false');
		expect(document.activeElement).toBe(other);
	});

	it('returns focus to the Tool access chip after an option is picked (#1415)', async () => {
		renderDock();
		const chip = screen.getByRole('button', { name: /^permission mode:/i });
		chip.focus();
		await fireEvent.click(chip);
		const option = screen.getByRole('menuitemradio', { name: /bypass/i });
		option.focus();
		expect(document.activeElement).toBe(option);

		await fireEvent.click(option);

		await waitFor(() => expect(screen.queryByRole('menu', { name: /tool access/i })).toBeNull());
		expect(get(activeSession).permissionModeOverride).toBe('bypassPermissions');
		expect(document.activeElement).toBe(chip);
	});

	it('offers Ask, Accept Edits and Bypass without a project', async () => {
		setLane('chat');
		const { container } = renderDock();

		// #641: a session without a project is a normal session, so it offers
		// the same modes as a project session (Auto needs a model with it).
		await fireEvent.click(screen.getByRole('button', { name: /^permission mode:/i }));
		const menu = screen.getByRole('menu', { name: /tool access/i });
		const items = [...menu.querySelectorAll('[role="menuitemradio"]')].map((el) => el.textContent ?? '');
		expect(items).toHaveLength(3);
		expect(items.some((t) => /ask/i.test(t))).toBe(true);
		expect(items.some((t) => /bypass/i.test(t))).toBe(true);
		expect(items.some((t) => /accept/i.test(t))).toBe(true);
		await fireEvent.keyDown(window, { key: 'Escape' });
		// Everything else the chat composer keeps.
		expect(screen.getByRole('button', { name: /^model:/i })).toBeTruthy();
		expect(screen.getByRole('button', { name: /^effort:/i })).toBeTruthy();
		expect(container.querySelector('.usage-context-wrapper')).toBeTruthy();
		expect(container.querySelector('.mobile-settings-trigger')).toBeTruthy();
	});

	it('keeps an Accept Edits pick when the project is cleared (#641)', async () => {
		await activeSession.setPermissionModeOverride('acceptEdits');
		renderDock();
		activeSession.clearProject();
		await tick();
		expect(get(activeSession).permissionModeOverride).toBe('acceptEdits');
		const picker = screen.getByRole('button', { name: /^permission mode:/i });
		expect(picker.getAttribute('aria-label')).toMatch(/accept/i);
	});
});
