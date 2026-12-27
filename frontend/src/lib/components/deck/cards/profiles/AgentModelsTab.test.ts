/** The Models tab against faked subagent-default replies: default, pinned, no default yet, and a worker without the endpoint (404 → null). */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
const store = vi.hoisted(() => ({
	current: { claude: null as unknown, usage: null as unknown },
	loadClaude: vi.fn()
}));
vi.mock('$lib/stores/providers.svelte', () => ({
	providers: { get current() { return store.current; }, loadClaude: store.loadClaude }
}));
import AgentModelsTab from './AgentModelsTab.svelte';
import type { SubagentDefault } from '$lib/api/subagentDefault';

afterEach(() => {
	cleanup();
	store.current = { claude: null, usage: null };
});

const DEFAULT: SubagentDefault = { model: 'sonnet' };

function setup(providerModels: Record<string, string>, ...rest: [SubagentDefault | null | undefined] | []) {
	const subagentDefault = rest.length ? rest[0] : DEFAULT;
	const onModelsChange = vi.fn();
	const onDefaultModel = vi.fn();
	render(AgentModelsTab, { providerModels, subagentDefault, onModelsChange, onDefaultModel });
	return { onModelsChange, onDefaultModel };
}

const choice = (name: RegExp) => screen.getByRole('radio', { name });

describe('with the subagent default', () => {
	it('selects "Pin per provider" and shows the per-provider pickers for a pinned agent', () => {
		setup({ __native__: 'opus' });
		expect(choice(/Pin a model per provider/).getAttribute('aria-checked')).toBe('true');
		expect(screen.getByText('Callers on native Claude.')).toBeTruthy();
	});

	it('switching to the default clears the pins but keeps the voice leg', async () => {
		const { onModelsChange } = setup({ __native__: 'opus', __voice__: 'sonnet' });
		await fireEvent.click(choice(/Use the subagent default/));
		expect(onModelsChange).toHaveBeenCalledWith({ __voice__: 'sonnet' });
	});

	it('shows one picker for an agent with one model of its own', () => {
		setup({ __any__: 'opus' });
		expect(choice(/Use one model/).getAttribute('aria-checked')).toBe('true');
		expect(screen.getByText('For work other agents hand to this one.')).toBeTruthy();
		expect(screen.queryByText('Callers on native Claude.')).toBeNull();
	});

	it('keeps the saved pins until one model is chosen for the agent', async () => {
		const { onModelsChange } = setup({ __native__: 'opus' });
		await fireEvent.click(choice(/Use one model/));
		expect(choice(/Use one model/).getAttribute('aria-checked')).toBe('true');
		expect(onModelsChange).not.toHaveBeenCalled();
	});

	it('shows both kinds when an agent has a provider pin and a model for the rest', () => {
		setup({ __native__: 'opus', __any__: 'sonnet' });
		expect(choice(/per provider/).getAttribute('aria-checked')).toBe('true');
		expect(screen.getByText('Any other provider')).toBeTruthy();
	});

	it('arrow keys step through the three choices', async () => {
		setup({});
		await fireEvent.keyDown(choice(/Use the subagent default/), { key: 'ArrowDown' });
		expect(choice(/Use one model/).getAttribute('aria-checked')).toBe('true');
		await fireEvent.keyDown(choice(/Use one model/), { key: 'ArrowDown' });
		expect(choice(/per provider/).getAttribute('aria-checked')).toBe('true');
		await fireEvent.keyDown(choice(/per provider/), { key: 'ArrowDown' });
		expect(choice(/Use the subagent default/).getAttribute('aria-checked')).toBe('true');
	});

	it('says a call cannot use an agent that has no model at all', () => {
		setup({}, { model: null });
		expect(screen.getByText('Not offered until this agent has a model.')).toBeTruthy();
	});

	it('has no list of models agents may choose from (#1830)', () => {
		setup({});
		expect(screen.queryByText(/Models agents may choose from/)).toBeNull();
	});
});

describe('without the endpoint (404)', () => {
	it('hides the default card and the choice, and keeps the per-provider pickers', () => {
		setup({ __native__: 'opus' }, null);
		expect(screen.queryByText('Subagent default')).toBeNull();
		expect(screen.queryByRole('radiogroup', { name: 'Model for this agent' })).toBeNull();
		expect(screen.queryByText(/Models agents may choose from/)).toBeNull();
		expect(screen.getByText('Callers on native Claude.')).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Voice calls', description: /Same as this agent/ })).toBeTruthy();
	});
});

describe('the Claude row when its sign-in has lapsed', () => {
	const lapsed = {
		mode: 'subscription',
		cli: { installed: true, signed_in: false, email: null, org_name: null, plan: null, auth_method_label: null, error: null },
		api_key: { set: false, last4: null }
	};

	it('still offers a Claude pin to an owner who uses Claude', async () => {
		// The CLI probe says signed out, but Claude plan usage was recorded here last week.
		const lastWeek = Date.now() - 7 * 24 * 60 * 60 * 1000;
		store.current = { claude: lapsed, usage: { windows: [{ type: 'five_hour', observed_at: lastWeek }] } };
		setup({});
		await fireEvent.click(choice(/Pin a model per provider/));
		expect(screen.getByText('Callers on native Claude.')).toBeTruthy();
	});

	it('has no Claude row for an owner whose Claude usage is months old', async () => {
		const longAgo = Date.now() - 90 * 24 * 60 * 60 * 1000;
		store.current = { claude: lapsed, usage: { windows: [{ type: 'five_hour', observed_at: longAgo }] } };
		setup({});
		await fireEvent.click(choice(/Pin a model per provider/));
		expect(screen.queryByText('Callers on native Claude.')).toBeNull();
	});

	it('has no Claude row for an owner who never used Claude', async () => {
		store.current = { claude: lapsed, usage: { windows: [] } };
		setup({});
		await fireEvent.click(choice(/Pin a model per provider/));
		expect(screen.queryByText('Callers on native Claude.')).toBeNull();
	});
});
