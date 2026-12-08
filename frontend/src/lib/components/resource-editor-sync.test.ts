import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import McpServerForm from './mcp/McpServerForm.svelte';
import type { McpServerInfo } from '$lib/api/mcp';

afterEach(cleanup);
const server = { name: 'docs', type: 'stdio', command: 'docs-server', scope: 'local', enabled: true } as McpServerInfo;

describe('mounted resource editor guards', () => {
	it('guards MCP form prop refreshes and retains text when the remote server disappears', async () => {
		const { component, rerender } = render(McpServerForm, { show: true, server, scope: 'local', onSave: vi.fn(), onClose: vi.fn() });
		expect(component.canRefreshRemote()).toBe(true);
		await rerender({ server: { ...server, name: 'renamed' } });
		const input = screen.getByDisplayValue('renamed') as HTMLInputElement;
		await fireEvent.input(input, { target: { value: 'Local server name' } });
		expect(component.canRefreshRemote(true)).toBe(false);
		await tick();
		expect(input.value).toBe('Local server name');
		expect(screen.getByRole('status').textContent).toContain('deleted elsewhere');
	});
});
