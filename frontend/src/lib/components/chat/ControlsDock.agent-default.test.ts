/**
 * A chat with no saved access mode runs in its agent's own, so that is the mode
 * the composer shows. It stays unsaved: a send says nothing about access, and
 * the chat keeps following its agent.
 *
 * Drives the real activeSession store: opening the chat, its `/live` answer and
 * the desktop and phone composers that read it.
 */
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { get } from 'svelte/store';
import { activeSession, handleGlobalUserEvent } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { appMode } from '$lib/stores/sessionMode.svelte';
import { sendableComposerBinding } from '$lib/stores/session/composer-binding';
import { sessionEphemeralCache } from '$lib/stores/session-cache';
import { subagentChats } from '$lib/stores/subagent-chats';
import type { ComposerSetupState } from './composer-shell';
import ComposerControls from '../../test-stubs/ComposerControls.svelte';
import '../../test-stubs/composer-dom';
import { api } from '$lib/api/client';

vi.hoisted(() => {
	vi.stubGlobal('fetch', vi.fn((url: unknown) => String(url).includes('/events?')
		? new Promise(() => {})
		: Promise.resolve({ ok: false, status: 404, json: vi.fn().mockResolvedValue({}) })));
});
vi.mock('$lib/api/client', async (importOriginal) => ({
	...await importOriginal<Record<string, unknown>>(),
	getUsageLimits: vi.fn().mockResolvedValue({ available: false, buckets: {}, provider_buckets: {} })
}));

let meta: Record<string, unknown>;
beforeEach(async () => {
	meta = { mode: 'code', project_id: 'proj-1', model: 'gpt-6.1-sol', provider_id: 'codex', is_worker: false, permission_mode: null, fast: false };
	vi.spyOn(api, 'get').mockImplementation(((path: string) => {
		if (path === '/agents') return Promise.resolve([
			{ id: 'bypass', name: 'Builder', config: { permission_mode: 'bypassPermissions' } },
			{ id: 'edits', name: 'Editor', config: { permission_mode: 'acceptEdits' } },
			{ id: 'ask', name: 'Asker', config: { permission_mode: 'default' } },
			{ id: 'unset', name: 'Plain', config: {} },
		]);
		if (path.startsWith('/sessions/opened/live')) return Promise.resolve({ session_meta: meta, messages: [] });
		return Promise.reject(new Error('not found'));
	}) as typeof api.get);
	await appData.loadProfiles();
	appMode.set('code');
	activeSession.newChat();
	await activeSession.setPermissionModeOverride('default');
});
afterEach(() => {
	cleanup();
	sessionEphemeralCache.remove('opened');
	subagentChats.mark('opened', false);
	vi.restoreAllMocks();
	activeSession.current.sessionId = null;
	activeSession.newChat();
});
afterAll(() => vi.unstubAllGlobals());

let setup: ComposerSetupState | null = null;
/** Open the chat as a reload does: nothing cached, the server's row decides. */
async function open(over: Record<string, unknown>) {
	Object.assign(meta, over);
	render(ComposerControls, { props: { onSetupChange: (state: ComposerSetupState) => { setup = state; } } });
	void activeSession.switchSession('opened');
	await waitFor(() => {
		expect(get(activeSession).sessionId).toBe('opened');
		expect(get(activeSession).profile).toBe(meta.profile_id);
		expect(get(activeSession).bindingUnhydrated?.permission).toBeFalsy();
	});
	await waitFor(() => expect(setup?.accessMode).toBeTruthy());
}

describe('the access mode shown for a chat that saved none', () => {
	it.each([
		['bypass', 'bypassPermissions', /^Permission mode: Bypass/],
		['edits', 'acceptEdits', /^Permission mode: Accept Edits/i],
		['ask', 'default', /^Permission mode: Ask/],
		['unset', 'default', /^Permission mode: Ask/],
	] as const)('is its agent\'s own (%s)', async (profile_id, mode, name) => {
		await open({ profile_id });
		// What the phone's line and tools are handed, and what the desktop button says.
		await waitFor(() => expect(setup?.accessMode).toBe(mode));
		expect(screen.getByRole('button', { name })).toBeTruthy();
		// Shown, not picked.
		expect(get(activeSession).permissionModeOverride).toBeNull();
		expect(sendableComposerBinding(get(activeSession)).permissionMode).toBeUndefined();
	});

	it('gives way to a saved mode', async () => {
		await open({ profile_id: 'bypass', permission_mode: 'default' });
		await waitFor(() => expect(setup?.accessMode).toBe('default'));
	});

	it('is Ask in a subagent\'s chat, which never runs above what it was given', async () => {
		await open({ profile_id: 'bypass', is_worker: true });
		await waitFor(() => expect(setup?.accessMode).toBe('default'));
	});
});

/** The chat's agent is changed by someone else's message while it is open here. */
const changes = {
	'by this worker\'s push': (profile_id: string) => handleGlobalUserEvent({
		event_type: 'session_updated', session_id: 'opened', data: { updates: { profile_id } } }),
	'by a refreshed row': (profile_id: string) => activeSession.adoptSavedAgent([{ id: 'opened', profile_id }]),
};

/** Open the chat, listed in the sidebar with the agent it has. */
async function opened(over: Record<string, unknown>) {
	await open(over);
	activeSession.adoptSavedAgent([{ id: 'opened', profile_id: meta.profile_id as string }]);
}

describe.each(Object.entries(changes))('an open chat whose agent changes, told %s', (_, change) => {
	it.each([
		['bypass', 'ask', 'bypassPermissions'],
		['ask', 'bypass', 'default'],
	] as const)('shows the mode the server kept for this viewer (%s to %s)', async (before, after, kept) => {
		await opened({ profile_id: before });
		await waitFor(() => expect(setup?.accessMode).toBe(kept));
		Object.assign(meta, { profile_id: after, permission_mode: kept });
		change(after);
		// Never the new agent's own mode on the way.
		await waitFor(() => {
			expect(setup?.accessMode).not.toBe(kept === 'default' ? 'bypassPermissions' : 'default');
			expect(get(activeSession).permissionModeOverride).toBe(kept);
		});
		expect(setup?.accessMode).toBe(kept);
		expect(get(activeSession).profile).toBe(after);
		expect(get(activeSession).bindingPicks?.permission).toBeFalsy();
	});

	it.each([['bypass', 'ask', 'default'], ['ask', 'bypass', 'bypassPermissions']] as const)(
		'follows the new agent where the server kept none (%s to %s)', async (before, after, mode) => {
			await opened({ profile_id: before });
			Object.assign(meta, { profile_id: after });
			change(after);
			await waitFor(() => expect(setup?.accessMode).toBe(mode));
			expect(get(activeSession).permissionModeOverride).toBeNull();
			expect(sendableComposerBinding(get(activeSession)).permissionMode).toBeUndefined();
		});

	it('shows the kept mode beside an agent picked here and not sent yet', async () => {
		await opened({ profile_id: 'ask' });
		activeSession.setProfile('bypass');
		Object.assign(meta, { profile_id: 'edits', permission_mode: 'default' });
		change('edits');
		await waitFor(() => expect(get(activeSession).permissionModeOverride).toBe('default'));
		expect(get(activeSession).profile).toBe('bypass');
		await waitFor(() => expect(setup?.accessMode).toBe('default'));
	});

	it('keeps a mode picked while the answer is on its way, and asks nothing where one is saved', async () => {
		await opened({ profile_id: 'ask' });
		vi.spyOn(api, 'put').mockResolvedValue({ permission_mode: 'acceptEdits' } as never);
		Object.assign(meta, { profile_id: 'bypass', permission_mode: 'default' });
		change('bypass');
		await activeSession.setPermissionModeOverride('acceptEdits');
		await waitFor(() => expect(get(activeSession).bindingUnhydrated?.permission).toBeFalsy());
		await new Promise((done) => setTimeout(done, 0));
		expect(get(activeSession).permissionModeOverride).toBe('acceptEdits');
		const reads = vi.mocked(api.get).mock.calls.length;
		change('edits');
		expect(vi.mocked(api.get).mock.calls.length).toBe(reads);
	});

	it('shows no mode while the server cannot say, and a send leaves it out', async () => {
		await opened({ profile_id: 'ask' });
		vi.mocked(api.get).mockRejectedValue(new Error('offline'));
		change('bypass');
		await waitFor(() => expect(setup?.accessMode).toBeNull());
		expect(sendableComposerBinding(get(activeSession)).permissionMode).toBeUndefined();
	});
});
