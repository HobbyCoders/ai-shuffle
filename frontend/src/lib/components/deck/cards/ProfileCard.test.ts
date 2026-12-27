/**
 * The Agents page (#1825) end to end against faked API replies: the list and
 * its filters, the detail tabs, autosave, create, duplicate and delete, and
 * the Models tab with and without the subagent default.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({
	get: vi.fn(),
	put: vi.fn(),
	post: vi.fn(),
	del: vi.fn(),
	clearFeatureItemId: vi.fn(),
	openFeaturePage: vi.fn()
}));
vi.mock('$lib/api/client', async (original) => ({
	...(await original<typeof import('$lib/api/client')>()),
	api: { get: mocks.get, put: mocks.put, post: mocks.post, delete: mocks.del }
}));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: () => {} }));
vi.mock('$lib/stores/auth.svelte', async (original) => ({
	...(await original<typeof import('$lib/stores/auth.svelte')>()),
	isAdmin: (await import('svelte/store')).writable(true)
}));
vi.mock('$lib/stores/layout.svelte', async (original) => ({
	...(await original<typeof import('$lib/stores/layout.svelte')>()),
	layout: { clearFeatureItemId: mocks.clearFeatureItemId, openFeaturePage: mocks.openFeaturePage }
}));
vi.mock('$lib/api/toolSurface', async (original) => ({
	...(await original<typeof import('$lib/api/toolSurface')>()),
	fetchToolSurface: async () => ({ groups: [], errors: [], discovered_at: '' })
}));

import ProfileCard from './ProfileCard.svelte';
import { appData } from '$lib/stores/app-data.svelte';
import type { Profile } from '$lib/api/client';

let agents: Profile[];
/** What GET /settings/subagent-default answers; null = 404. */
let subagentDefault: unknown;

const researcher = (): Profile => ({
	id: 'agent',
	name: 'Researcher',
	description: 'Original description',
	is_builtin: false,
	is_modified: false,
	session_count: 7,
	created_at: '',
	updated_at: '',
	config: {
		system_prompt: { type: 'custom', content: 'Keep my original prompt' },
		model: 'original-model',
		permission_mode: 'default',
		custom_future_key: { keep: true },
		tool_selection_mode: 'all'
	} as never
});
const designer = (): Profile => ({
	id: 'frontend-designer',
	name: 'Frontend Designer',
	description: 'Read-only design',
	is_builtin: true,
	is_modified: true,
	created_at: '',
	updated_at: '',
	config: { system_prompt: { type: 'custom', content: 'Design only.' }, tool_selection_mode: 'allow', allowed_tools: ['Read'] }
});

beforeEach(async () => {
	vi.clearAllMocks();
	try {
		sessionStorage.clear();
	} catch {
		/* no storage */
	}
	subagentDefault = null;
	agents = [researcher(), designer()];
	mocks.get.mockImplementation(async (path: string) => {
		if (path === '/agents') return agents;
		if (path === '/settings/subagent-default') {
			if (subagentDefault === null) throw { status: 404, detail: 'Not Found' };
			return subagentDefault;
		}
		return [];
	});
	mocks.put.mockImplementation(async (path: string, payload: any) => {
		if (path === '/settings/subagent-default') return payload;
		const id = path.split('/').pop();
		agents = agents.map((a) => (a.id === id ? { ...a, ...payload } : a));
		return payload;
	});
	mocks.post.mockImplementation(async (path: string, payload: any) => {
		if (path === '/agents') {
			agents = [...agents, { is_builtin: false, is_modified: false, created_at: '', updated_at: '', ...payload }];
		}
		return payload;
	});
	mocks.del.mockImplementation(async (path: string) => {
		agents = agents.filter((a) => `/agents/${a.id}` !== path);
		return {};
	});
	await appData.loadProfiles();
});
afterEach(() => {
	cleanup();
	vi.useRealTimers();
});

const heading = (name: string) => screen.findByRole('heading', { level: 2, name });
/** Open an agent from the list; the page opens none by itself. */
const open = async (name: string) => {
	await fireEvent.click(await list().findByRole('button', { name: new RegExp(`^${name}`) }));
	return heading(name);
};
const list = () => within(screen.getByRole('region', { name: 'Agent list' }));
const tab = (name: string) => screen.getByRole('tab', { name: new RegExp(`^${name}`) });

describe('detail', () => {
	it('lists the agent\'s saved approvals on the Approvals tab', async () => {
		const get = mocks.get.getMockImplementation()!;
		mocks.get.mockImplementation(async (path: string) =>
			path === '/agents/agent/permission-rules'
				? [{ id: 'rule-1', profile_id: 'agent', tool_name: 'Bash', tool_pattern: null, decision: 'deny', created_at: '2026-10-20T10:00:00Z' }]
				: get(path)
		);
		render(ProfileCard);
		await open('Researcher');
		await fireEvent.click(tab('Approvals'));
		const saved = await screen.findByRole('list', { name: 'Saved approvals' });
		expect(within(saved).getByText('Bash')).toBeTruthy();
		expect(within(saved).getByText('Every call')).toBeTruthy();
		expect(within(saved).getByText('Deny')).toBeTruthy();
	});

	it('hides the Approvals tab from anyone but the owner', async () => {
		const { isAdmin } = await import('$lib/stores/auth.svelte');
		(isAdmin as unknown as { set: (v: boolean) => void }).set(false);
		try {
			render(ProfileCard);
			await open('Researcher');
			expect(screen.queryByRole('tab', { name: /^Approvals/ })).toBeNull();
		} finally {
			(isAdmin as unknown as { set: (v: boolean) => void }).set(true);
		}
	});
});

describe('subagents roster', () => {
	const subagentCount = () => tab('Subagents').querySelector('.n')?.textContent;

	it('saves None with an empty selection and counts 0 on the tab', async () => {
		agents = agents.map((a) =>
			a.id === 'agent' ? { ...a, config: { ...a.config, agent_invoke_mode: 'custom', enabled_agents: ['frontend-designer'] } as never } : a
		);
		await appData.loadProfiles();
		render(ProfileCard, { initialSelectedId: 'agent' });
		await heading('Researcher');
		expect(subagentCount()).toBe('1');
		await fireEvent.click(tab('Subagents'));
		await fireEvent.click(screen.getByRole('button', { name: 'None' }));
		expect(subagentCount()).toBe('0');
		await waitFor(() => expect(mocks.put).toHaveBeenCalled(), { timeout: 2000 });
		const [path, payload] = mocks.put.mock.calls.at(-1)!;
		expect(path).toBe('/agents/agent');
		expect(payload.config.agent_invoke_mode).toBe('none');
		expect(payload.config.enabled_agents).toEqual([]);
		// Back to Selected only: the old pick is gone, nothing is selected.
		await fireEvent.click(screen.getByRole('button', { name: 'Selected only' }));
		expect(subagentCount()).toBe('0');
		expect(screen.getByRole('switch', { name: 'Allow Frontend Designer' }).getAttribute('aria-checked')).toBe('false');
		await waitFor(() => expect(mocks.put.mock.calls.at(-1)![1].config.agent_invoke_mode).toBe('custom'), { timeout: 2000 });
		expect(mocks.put.mock.calls.at(-1)![1].config.enabled_agents).toEqual([]);
	});
});

describe('autosave and identity', () => {
	it('saves an edit undone while its save was still running', async () => {
		render(ProfileCard, { initialSelectedId: 'agent' });
		await heading('Researcher');
		const put = mocks.put.getMockImplementation()!;
		let finish = () => {};
		mocks.put.mockImplementationOnce(async (path: string, payload: any) => {
			await new Promise<void>((resolve) => (finish = resolve));
			return put(path, payload);
		});
		const field = screen.getByLabelText('Description') as HTMLTextAreaElement;
		const before = field.value;
		await fireEvent.input(field, { target: { value: 'Second thoughts' } });
		await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(1), { timeout: 2000 });
		await fireEvent.input(field, { target: { value: before } });
		finish();
		await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(2), { timeout: 2000 });
		expect(mocks.put.mock.calls[0][1].description).toBe('Second thoughts');
		expect(mocks.put.mock.calls[1][1].description || '').toBe(before);
	});

	it('saves an edit undone while switching away to the agent it was made on', async () => {
		render(ProfileCard, { initialSelectedId: 'agent' });
		await heading('Researcher');
		const put = mocks.put.getMockImplementation()!;
		let finish = () => {};
		mocks.put.mockImplementationOnce(async (path: string, payload: any) => {
			await new Promise<void>((resolve) => (finish = resolve));
			return put(path, payload);
		});
		const field = screen.getByLabelText('Description') as HTMLTextAreaElement;
		const before = field.value;
		await fireEvent.input(field, { target: { value: 'Second thoughts' } });
		await fireEvent.click(list().getByRole('button', { name: /Frontend Designer/ }));
		await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(1));
		await fireEvent.input(field, { target: { value: before } });
		finish();
		await heading('Frontend Designer');
		await new Promise((resolve) => setTimeout(resolve, 700));
		expect(new Set(mocks.put.mock.calls.map(([path]) => path))).toEqual(new Set(['/agents/agent']));
		expect(mocks.put.mock.calls.at(-1)![1].description || '').toBe(before);
	});

	// The server compares this with what is stored: tests/api/test_agents_api.py
	// test_a_rename_keeps_an_odd_voice_value_saved_with_spaces sends the same body.
	it('trims an old voice value when only the name changes', async () => {
		agents = agents.map((a) => (a.id === 'agent' ? { ...a, config: { provider_models: { __voice__: ' gpt-old ' } } } : a));
		await appData.loadProfiles();
		render(ProfileCard, { initialSelectedId: 'agent' });
		await heading('Researcher');
		await fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'Renamed' } });
		await waitFor(() => expect(mocks.put).toHaveBeenCalledTimes(1), { timeout: 2000 });
		expect(mocks.put.mock.calls[0][1]).toMatchObject({
			name: 'Renamed',
			config: { provider_models: { __voice__: 'gpt-old' } }
		});
	});

	it('keeps settings the page does not edit when another field is saved (#1546)', async () => {
		agents = agents.map((a) =>
			a.id === 'agent'
				? ({
						...a,
						config: {
							...a.config,
							enabled_plugins: ['plugins/reviewer'],
							app_config_tools: true,
							thinking_mode: 'adaptive',
							tools_preset: 'claude_code',
							cwd: '/old/dir'
						}
					} as Profile)
				: a
		);
		await appData.loadProfiles();
		render(ProfileCard, { initialSelectedId: 'agent' });
		await heading('Researcher');
		await fireEvent.input(screen.getByLabelText('Description'), { target: { value: 'Edited description' } });
		await waitFor(() => expect(mocks.put).toHaveBeenCalled(), { timeout: 2000 });
		const [path, payload] = mocks.put.mock.calls.at(-1)!;
		expect(path).toBe('/agents/agent');
		expect(payload.config).toMatchObject({
			enabled_plugins: ['plugins/reviewer'],
			app_config_tools: true,
			thinking_mode: 'adaptive',
			tools_preset: 'claude_code',
			cwd: '/old/dir'
		});
		// What the page owns still comes from the form, and retired keys stay out.
		expect(payload.config.system_prompt.content).toBe('Keep my original prompt');
		expect(payload.config).not.toHaveProperty('model');
	});
});

describe('a name over the 100 limit (code points, as the server counts)', () => {
	const settle = () => new Promise((r) => setTimeout(r, 900));
	const nameField = () => screen.getByLabelText('Name') as HTMLInputElement;
	const tooLong = () => screen.queryByText(/^Too long: \d+ of 100 characters\. Shorten it to save\.$/);
	const savedNames = () => mocks.put.mock.calls.map(([, payload]) => payload.name as string);

	async function open() {
		render(ProfileCard, { initialSelectedId: 'agent' });
		await heading('Researcher');
	}

	it('counts an emoji as one: 99 letters and an emoji save, one more is refused', async () => {
		await open();
		const atLimit = 'a'.repeat(99) + '😀';
		await fireEvent.input(nameField(), { target: { value: atLimit } });
		await waitFor(() => expect(savedNames()).toContain(atLimit), { timeout: 2000 });
		expect(tooLong()).toBeNull();
		const over = 'a'.repeat(100) + '😀';
		await fireEvent.input(nameField(), { target: { value: over } });
		await settle();
		expect(nameField().value).toBe(over);
		expect(tooLong()?.textContent).toContain('101 of 100');
		expect(savedNames()).not.toContain(over);
	});
});

describe('create, duplicate, delete', () => {
	it('creates a blank agent once it has a name', async () => {
		render(ProfileCard);
		await open('Researcher');
		await fireEvent.click(screen.getByRole('button', { name: 'New agent' }));
		const dialog = screen.getByRole('dialog', { name: 'New agent' });
		expect(within(dialog).getByRole('radio', { name: /Blank/ }).getAttribute('aria-checked')).toBe('true');
		await fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));
		expect(screen.queryByRole('dialog')).toBeNull();
		await heading('New agent');
		expect(screen.getAllByRole('status').some((s) => s.textContent?.includes('Name it to save'))).toBe(true);
		expect(list().getByText('Draft')).toBeTruthy();
		expect(mocks.post).not.toHaveBeenCalled();
		await fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'Release Notes' } });
		await waitFor(() => expect(mocks.post).toHaveBeenCalled(), { timeout: 2000 });
		const [path, payload] = mocks.post.mock.calls.at(-1)!;
		expect(path).toBe('/agents');
		expect(payload.id).toBe('release-notes');
		expect(payload.name).toBe('Release Notes');
		await heading('Release Notes');
	});

	it('duplicates the open agent under a new name and opens the copy', async () => {
		render(ProfileCard);
		await open('Researcher');
		await fireEvent.click(screen.getByRole('button', { name: 'Duplicate' }));
		await waitFor(() => expect(mocks.post).toHaveBeenCalled());
		const [path, payload] = mocks.post.mock.calls[0];
		expect(path).toBe('/agents');
		expect(payload).toMatchObject({ id: 'researcher-copy', name: 'Researcher copy', description: 'Original description' });
		expect(payload).not.toHaveProperty('avatar_color');
		expect(payload.config.system_prompt.content).toBe('Keep my original prompt');
		await heading('Researcher copy');
	});

	it('deletes only after the inline confirm in the danger zone', async () => {
		render(ProfileCard);
		await open('Researcher');
		const zone = screen.getByRole('heading', { name: 'Danger zone' }).closest('section') as HTMLElement;
		await fireEvent.click(within(zone).getByRole('button', { name: 'Delete' }));
		expect(within(zone).getByText('Delete Researcher?')).toBeTruthy();
		await fireEvent.click(within(zone).getByRole('button', { name: 'Cancel' }));
		expect(within(zone).queryByText('Delete Researcher?')).toBeNull();
		expect(mocks.del).not.toHaveBeenCalled();

		await fireEvent.click(within(zone).getByRole('button', { name: 'Delete' }));
		await fireEvent.click(within(zone).getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(mocks.del).toHaveBeenCalledWith('/agents/agent'));
		// Back on the list, with nothing open.
		await waitFor(() => expect(screen.queryByRole('heading', { level: 2, name: 'Researcher' })).toBeNull());
		expect(list().getByRole('button', { name: /^Frontend Designer/ })).toBeTruthy();
	});

	it('restores a modified built-in after the confirm', async () => {
		render(ProfileCard, { initialSelectedId: 'frontend-designer' });
		await heading('Frontend Designer');
		await fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }));
		const zone = screen.getByRole('heading', { name: 'Danger zone' }).closest('section') as HTMLElement;
		expect(within(zone).getByText('Drop your edits?')).toBeTruthy();
		await fireEvent.click(within(zone).getByRole('button', { name: 'Restore' }));
		await waitFor(() => expect(mocks.post).toHaveBeenCalledWith('/agents/frontend-designer/restore'));
	});
});
