import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import AgentRow from './AgentRow.svelte';
import { agentRowState } from './agent-row';

afterEach(cleanup);

describe('AgentRow on the phone', () => {
	it.each([
		['waiting', { status: 'idle', waiting_count: 2 }, null, '2 waiting for you'],
		['offline with something waiting', { status: 'idle', waiting_count: 2 }, 'offline', 'Offline, 2 waiting for you'],
		['idle', { status: 'idle', waiting_count: 0 }, null, 'Idle']
	] as const)('says what is up when %s', (_name, agent, conversation, line) => {
		render(AgentRow, { props: { name: 'Agent', state: agentRowState(agent, conversation), phone: true, onOpen: vi.fn() } });
		expect(screen.getByText(line)).toBeTruthy();
	});
});
