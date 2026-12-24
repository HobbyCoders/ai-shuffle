/**
 * Settings pages opened a second time in the same tab: the last answer shows at
 * once, what may not be shown stale waits, and a late answer never replaces an
 * edit that is under way.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const http = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', async (original) => ({
	...(await original<typeof import('$lib/api/client')>()),
	api: http
}));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));
const users = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('$lib/api/auth', async (original) => ({
	...(await original<typeof import('$lib/api/auth')>()),
	getApiUsers: users.get
}));
const session = vi.hoisted(() => ({ status: { authenticated: true, preference_identity: 'owner', is_admin: true, preview_access: false } }));
vi.mock('$lib/stores/auth.svelte', async () => {
	const { writable } = await import('svelte/store');
	return { isAdmin: writable(true), auth: { current: session, subscribe: () => () => {} } };
});

import { settingsNav } from '$lib/settings/navigation.svelte';
import type { CategoryId } from '$lib/settings/types';
import AgentsPage from '$lib/components/settings/pages/AgentsPage.svelte';
import IntegrationsCollection from '$lib/components/settings/integrations/IntegrationsCollection.svelte';
import LearningCollection from '$lib/components/settings/learning/LearningCollection.svelte';
import { VaultModel } from '$lib/components/settings/vault/vault-model.svelte';
import VaultCollection from '$lib/components/settings/vault/VaultCollection.svelte';

type Answer = (value: unknown) => void;
/** Answers by path; a path set to 'wait' stays open until `answer[path]` is called. */
let answers: Record<string, unknown>;
let answer: Record<string, Answer>;

beforeEach(() => {
	vi.clearAllMocks();
	Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
	answers = {};
	answer = {};
	const get = (path: string) =>
		answers[path] === 'wait' ? new Promise((resolve) => (answer[path] = resolve)) : Promise.resolve(answers[path] ?? []);
	http.get.mockImplementation(get);
	users.get.mockImplementation(() => get('/api-users'));
});

function open(page: CategoryId, item?: string) {
	settingsNav.reset();
	settingsNav.selectCategory(page);
	if (item) settingsNav.go({ category: page, item });
}

describe('Vault', () => {
	const PATH = '/vault/entries';
	const entry = { id: 'a'.repeat(32), kind: 'machine', label: 'Workshop', target: 'root@192.0.2.20:22', fingerprint: 'SHA256:abc', host: '192.0.2.20', port: 22, username: 'root', uses_key: false };

	it('opens with names only, and nothing can be opened or changed until the worker answers', async () => {
		answers[PATH] = { entries: [entry], vault_available: true };
		open('vault');
		const first = render(VaultCollection);
		await screen.findByText('root@192.0.2.20:22');
		first.unmount();

		answers[PATH] = 'wait';
		open('vault', entry.id);
		const { container } = render(VaultCollection);
		await screen.findByText('Workshop');
		expect(container.innerHTML).not.toContain('192.0.2.20');
		expect(container.innerHTML).not.toContain('SHA256');
		expect(screen.queryByRole('textbox')).toBeNull();
		expect((screen.getByRole('button', { name: 'Add sign-in' }) as HTMLButtonElement).disabled).toBe(true);
		answer[PATH]({ entries: [entry], vault_available: true });
		await waitFor(() => expect(container.innerHTML).toContain('root@192.0.2.20:22'));
	});

	it('shows no names to a preview sign-in or on a plain connection', async () => {
		answers[PATH] = { entries: [entry], vault_available: true };
		await new VaultModel().load();
		Object.defineProperty(window, 'isSecureContext', { configurable: true, value: false });
		const model = new VaultModel();
		await model.load();
		expect(model.names).toEqual([]);
		expect(model.blocked).not.toBe('');
	});
});

describe('Learned behaviour', () => {
	const rule = (over = {}) => ({ id: 'r1', text: 'Be brief.', applies_to: 'all', applies_label: 'All models', kept: true, new: false, revision: 1, metadata_version: 'v1', updated_at: 1, expires_at: null, ...over });
	const overview = (r = rule()) => ({
		setup: { enabled: true, calls_today: 0, daily_cap: 10, cap_source: 'setting', reflection: null },
		rules: [r], activity: [], guidance: [], applies_to: [{ value: 'all', label: 'All models' }], limits: { rule_chars: 300, learned_rules: 50 }
	});

	async function reopen() {
		answers['/learner'] = overview();
		open('learning', 'r1');
		const first = render(LearningCollection);
		await screen.findByRole('textbox', { name: /rule/i });
		first.unmount();
		answers['/learner'] = 'wait';
		render(LearningCollection);
		return screen.findByRole('textbox', { name: /rule/i }) as Promise<HTMLTextAreaElement>;
	}

	it('an untouched rule follows the fresh answer', async () => {
		const box = await reopen();
		expect(box.value).toBe('Be brief.');
		answer['/learner'](overview(rule({ text: 'Be very brief.', revision: 2, metadata_version: 'v2' })));
		await waitFor(() => expect(box.value).toBe('Be very brief.'));
	});

	it('an edited rule keeps its text and is saved against the version it was started from', async () => {
		const box = await reopen();
		await fireEvent.input(box, { target: { value: 'Be kind.' } });
		answer['/learner'](overview(rule({ text: 'Be very brief.', revision: 2, metadata_version: 'v2' })));
		await waitFor(() => expect(screen.getAllByText('Be very brief.').length).toBeGreaterThan(0));
		expect(box.value).toBe('Be kind.');
		http.put.mockResolvedValue(rule({ text: 'Be kind.', revision: 3 }));
		await fireEvent.click(screen.getByRole('button', { name: /^(Save|Keep)/ }));
		await waitFor(() => expect(http.put).toHaveBeenCalled());
		expect(http.put.mock.calls[0][1]).toMatchObject({ text: 'Be kind.', expected_revision: 1 });
	});
});

describe('Agent instructions', () => {
	const PATH = '/settings/security-instructions';

	it('keeps text typed before the fresh answer, and reports the newer version', async () => {
		answers[PATH] = { current: 'Old text', default: 'Default', is_customized: true };
		open('agents');
		const first = render(AgentsPage);
		await screen.findByText('Customized');
		first.unmount();
		answers[PATH] = 'wait';
		render(AgentsPage);
		await fireEvent.click(screen.getByText('Customized'));
		const box = (await screen.findByRole('textbox')) as HTMLTextAreaElement;
		expect(box.value).toBe('Old text');
		await fireEvent.input(box, { target: { value: 'My edit' } });
		answer[PATH]({ current: 'Changed elsewhere', default: 'Default', is_customized: true });
		await screen.findByRole('button', { name: 'Load latest' });
		expect(box.value).toBe('My edit');
	});
});

describe('Integrations', () => {
	it('names API users at once, but what each may do waits for the worker', async () => {
		const user = { id: 'u1', name: 'Build bot', is_active: true, model: null, effort: null, profile_ids: [], project_id: null };
		answers['/api-users'] = [user];
		open('integrations');
		const first = render(IntegrationsCollection);
		await screen.findByText(/all agents/);
		first.unmount();
		cleanup();
		answers['/api-users'] = 'wait';
		open('integrations', 'u1');
		render(IntegrationsCollection);
		await screen.findByText('Build bot');
		expect(screen.queryByText(/all agents/)).toBeNull();
		expect(screen.getByText('Loading API users…')).toBeTruthy();
		answer['/api-users']([{ ...user, is_active: false }]);
		await waitFor(() => expect(screen.getAllByText('Disabled').length).toBeGreaterThan(0));
	});
});
