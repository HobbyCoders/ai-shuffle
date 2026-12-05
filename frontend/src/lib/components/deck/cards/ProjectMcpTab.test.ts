/**
 * Project → MCP tab: servers grouped by scope, per-project enable/disable,
 * confirm-before-remove, add/edit payloads through the server form, failures
 * shown in a banner, and per-project state reset when the project changes.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import type { McpServerInfo } from '$lib/api/mcp';

const api = vi.hoisted(() => ({
	getProjectMcpServers: vi.fn(), toggleProjectMcpServer: vi.fn(), addProjectMcpServer: vi.fn(),
	updateProjectMcpServer: vi.fn(), removeProjectMcpServer: vi.fn()
}));
vi.mock('$lib/api/mcp', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/mcp')>()),
	...api
}));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));

import { mcp } from '$lib/stores/mcp.svelte';
import ProjectMcpTab from './ProjectMcpTab.svelte';

const s = (name: string, scope: McpServerInfo['scope'], over: Partial<McpServerInfo> = {}): McpServerInfo => ({
	name, scope, type: 'stdio', command: 'npx', args: [name], enabled: true, ...over
});
const servers = () => ({
	user: [s('github', 'user'), s('sdk', 'user', { builtin: true, command: undefined, args: undefined })],
	installed: [s('sentry', 'installed', { enabled: false })],
	local: [s('scratch', 'local')],
	project: [s('db', 'project', { type: 'http', command: undefined, args: undefined, url: 'https://db.example.com/mcp' })],
	total_count: 5
});

beforeEach(() => {
	vi.clearAllMocks();
	mcp.reset();
	api.getProjectMcpServers.mockResolvedValue(servers());
	api.toggleProjectMcpServer.mockResolvedValue(undefined);
	api.removeProjectMcpServer.mockResolvedValue(undefined);
	api.addProjectMcpServer.mockImplementation(async (_p, req) => ({ ...req, enabled: true }));
	api.updateProjectMcpServer.mockImplementation(async (_p, name, req, scope) => ({ ...req, name, scope, enabled: true }));
});
afterEach(() => cleanup());

async function mount(projectId = 'p1') {
	const view = render(ProjectMcpTab, { props: { projectId } });
	await screen.findByText('Global MCP servers');
	return view;
}

describe('ProjectMcpTab', () => {
	it('toggles a server for this project and reloads', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('switch', { name: 'Enable sentry' }));
		await waitFor(() => expect(api.toggleProjectMcpServer).toHaveBeenCalledWith('p1', 'sentry', true));
		await waitFor(() => expect(api.getProjectMcpServers).toHaveBeenCalledTimes(2));
	});

	it('asks before removing, warning that a global server goes everywhere', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('button', { name: 'Remove github' }));
		const dialog = screen.getByRole('dialog');
		expect(within(dialog).getByText(/global server, so every project loses it/)).toBeTruthy();
		await fireEvent.click(within(dialog).getAllByRole('button', { name: 'Cancel' })[0]);
		expect(api.removeProjectMcpServer).not.toHaveBeenCalled();

		await fireEvent.click(screen.getByRole('button', { name: 'Remove sentry' }));
		expect(within(screen.getByRole('dialog')).getByText('Remove "sentry" from this project?')).toBeTruthy();
		await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }));
		await waitFor(() => expect(api.removeProjectMcpServer).toHaveBeenCalledWith('p1', 'sentry', 'installed'));
		await waitFor(() => expect(screen.queryByText('Installed MCP servers')).toBeNull());
	});

	it('adds a project-scoped server through the form', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
		const form = await screen.findByRole('dialog');
		await fireEvent.input(within(form).getByPlaceholderText('my-mcp-server'), { target: { value: 'notes' } });
		await fireEvent.input(within(form).getByPlaceholderText('node, python, npx, etc.'), { target: { value: 'node' } });
		await fireEvent.click(within(form).getByRole('button', { name: 'Project (committed)' }));
		await fireEvent.click(within(form).getByRole('button', { name: 'Add Server' }));
		await waitFor(() => expect(api.addProjectMcpServer).toHaveBeenCalledWith('p1', expect.objectContaining({ name: 'notes', command: 'node', scope: 'project' })));
		await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
	});

	it('closes an open editor and clears the search when the project changes', async () => {
		const view = await mount();
		await fireEvent.input(screen.getByPlaceholderText('Search MCP servers'), { target: { value: 'scr' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Edit scratch' }));
		expect(await screen.findByRole('dialog')).toBeTruthy();

		await view.rerender({ projectId: 'p2' });
		await waitFor(() => expect(api.getProjectMcpServers).toHaveBeenLastCalledWith('p2'));
		expect(screen.queryByRole('dialog')).toBeNull();
		expect((screen.getByPlaceholderText('Search MCP servers') as HTMLInputElement).value).toBe('');
		expect(api.updateProjectMcpServer).not.toHaveBeenCalled();
	});

	// R13-5: the list itself belongs to the project too.
	function deferred<T>() {
		let resolve!: (v: T) => void;
		let reject!: (e: unknown) => void;
		const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
		return { promise, resolve, reject };
	}
	const p2Servers = () => ({
		user: [s('github', 'user')], installed: [], local: [s('p2-only', 'local')], project: [], total_count: 2
	});

	it('hides the previous project\'s servers while the new project loads', async () => {
		const view = await mount();
		const p2 = deferred<ReturnType<typeof p2Servers>>();
		api.getProjectMcpServers.mockReturnValueOnce(p2.promise);
		await view.rerender({ projectId: 'p2' });
		await waitFor(() => expect(api.getProjectMcpServers).toHaveBeenLastCalledWith('p2'));
		// p1's rows are gone, so nothing can act on p2 with p1's names.
		expect(screen.queryByRole('switch', { name: 'Enable sentry' })).toBeNull();
		expect(screen.queryByRole('button', { name: 'Edit scratch' })).toBeNull();
		expect(screen.queryByText('No MCP servers available')).toBeNull();
		p2.resolve(p2Servers());
		expect(await screen.findByRole('button', { name: 'Edit p2-only' })).toBeTruthy();
		expect(screen.queryByText('Installed MCP servers')).toBeNull();
	});
});
