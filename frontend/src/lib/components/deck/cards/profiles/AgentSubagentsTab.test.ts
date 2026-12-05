/** The Subagents tab's roster control: All agents | Selected only | None, and the mode helpers behind it. */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import AgentSubagentsTab from './AgentSubagentsTab.svelte';
import { invokeModeOf, invokeModePatch, type AgentInvokeMode, type RosterAgent } from './agentForm';

afterEach(cleanup);

const AGENTS: RosterAgent[] = [
	{ id: 'Explore', name: 'Explore', description: 'Read-only search', is_builtin: true },
	{ id: 'coder', name: 'Coder', description: 'Writes code', is_builtin: false }
];

function setup(mode: AgentInvokeMode, enabled: string[] = [], agents = AGENTS) {
	const onMode = vi.fn();
	const onToggle = vi.fn();
	const onSetEnabled = vi.fn();
	render(AgentSubagentsTab, {
		agents,
		mode,
		enabled,
		hasDefault: true,
		onMode,
		onToggle,
		onSetEnabled
	});
	return { onMode, onToggle, onSetEnabled };
}

describe('the agents list', () => {
	it('Selected only: switches follow the selection and Select all / Clear show', async () => {
		const { onToggle, onSetEnabled } = setup('custom', ['coder']);
		expect(screen.getByText('1 of 2')).toBeTruthy();
		await fireEvent.click(screen.getByRole('switch', { name: 'Allow Explore' }));
		expect(onToggle).toHaveBeenCalledWith('Explore');
		await fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
		expect(onSetEnabled).toHaveBeenCalledWith([]);
		expect(screen.queryByText(/Nothing selected/)).toBeNull();
	});
});

describe('mode helpers', () => {
	it('reads stored modes and infers legacy ones', () => {
		expect(invokeModeOf('none', [])).toBe('none');
		expect(invokeModeOf('custom', [])).toBe('custom');
		expect(invokeModeOf('all', ['coder'])).toBe('all');
		// Legacy rows: no mode, a non-empty list meant "these", empty meant "all".
		expect(invokeModeOf(undefined, ['coder'])).toBe('custom');
		expect(invokeModeOf(null, [])).toBe('all');
		expect(invokeModeOf('bogus', undefined)).toBe('all');
	});

	it('None clears the selection; the other picks leave it alone', () => {
		expect(invokeModePatch('none')).toEqual({ agent_invoke_mode: 'none', enabled_agents: [] });
		expect(invokeModePatch('custom')).toEqual({ agent_invoke_mode: 'custom' });
		expect(invokeModePatch('all')).toEqual({ agent_invoke_mode: 'all' });
	});
});
