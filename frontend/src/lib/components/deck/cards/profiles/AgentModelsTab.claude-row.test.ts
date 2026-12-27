/** The Claude caller row offers every provider's models, like the other rows: a Claude caller may pin an agent onto GPT. */
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get } }));
vi.mock('$lib/stores/providers.svelte', () => ({
	providers: { current: { claude: null, usage: null }, loadClaude: vi.fn() }
}));

import { encodeProviderModel, hydrateModelRegistry } from '$lib/constants/models';
import AgentModelsTab from './AgentModelsTab.svelte';

beforeAll(async () => {
	mocks.get.mockResolvedValueOnce({
		models: [{ value: 'opus', label: 'Opus', family: 'opus', supports_1m: true }],
		default: 'opus',
		legacy_map: {},
		claude: { auth_kind: 'subscription', plan_type: null },
		providers: [
			{
				id: 'chatgpt-row',
				name: 'ChatGPT',
				provider_type: 'openai',
				models: [{ id: 'gpt-6.1-sol', label: 'GPT 6.1 Sol' }],
				default_model: 'gpt-6.1-sol'
			}
		]
	});
	await hydrateModelRegistry();
});

afterEach(() => {
	cleanup();
	localStorage.clear();
});

describe('the Claude caller row', () => {
	it('pins a Claude caller onto another provider’s model', async () => {
		const onModelsChange = vi.fn();
		render(AgentModelsTab, {
			providerModels: { __native__: 'opus' },
			subagentDefault: { model: 'opus' },
			onModelsChange,
			onDefaultModel: vi.fn()
		});

		await fireEvent.click(screen.getByRole('button', { name: 'Claude', description: /Opus/ }));
		const tab = screen.queryByRole('tab', { name: /OpenAI|ChatGPT/ });
		if (tab) await fireEvent.click(tab);
		const list = within(screen.getByRole('listbox', { name: 'Claude' }));
		await fireEvent.click(list.getByRole('option', { name: /GPT 6\.1 Sol/ }));

		expect(onModelsChange).toHaveBeenCalledWith({
			__native__: encodeProviderModel('chatgpt-row', 'gpt-6.1-sol')
		});
	});

	it('shows a saved cross-provider pin when the agent is reopened', () => {
		render(AgentModelsTab, {
			providerModels: { __native__: encodeProviderModel('chatgpt-row', 'gpt-6.1-sol') },
			subagentDefault: { model: 'opus' },
			onModelsChange: vi.fn(),
			onDefaultModel: vi.fn()
		});
		expect(screen.getByRole('button', { name: 'Claude', description: /GPT 6\.1 Sol/ })).toBeTruthy();
	});
});

/** The tab with its saved models kept by the page, as ProfileCard does. */
function live(initial: Record<string, string>) {
	const saves: Record<string, string>[] = [];
	const onModelsChange = (next: Record<string, string>) => {
		saves.push(next);
		void view.rerender({ providerModels: next });
	};
	const view = render(AgentModelsTab, {
		providerModels: initial,
		subagentDefault: { model: 'opus' },
		onModelsChange,
		onDefaultModel: vi.fn()
	});
	return { saves, view };
}

const choice = (name: RegExp) => screen.getByRole('radio', { name });

async function pick(picker: string, option: RegExp) {
	await fireEvent.click(screen.getByRole('button', { name: picker }));
	const tab = screen.queryByRole('tab', { name: /OpenAI|ChatGPT/ });
	if (tab && String(option).includes('GPT')) await fireEvent.click(tab);
	const list = within(screen.getByRole('listbox', { name: picker }));
	await fireEvent.click(list.getByRole('option', { name: option }));
}

describe('the voice calls row', () => {
	const row = (value: RegExp) => screen.getByRole('button', { name: 'Voice calls', description: value });

	it('names the model this agent runs on, and follows a change above at once', async () => {
		const { saves } = live({});
		expect(row(/Same as this agent \(Opus\)/)).toBeTruthy();
		await fireEvent.click(choice(/Use one model/));
		await pick('Model', /GPT 6\.1 Sol/);
		expect(row(/Same as this agent \(GPT 6\.1 Sol\)/)).toBeTruthy();
		expect(saves.at(-1)).not.toHaveProperty('__voice__');
	});

	it('keeps the agent out of calls, and goes back to its own model', async () => {
		const { saves } = live({ __native__: 'opus' });
		await pick('Voice calls', /Not in voice calls/);
		expect(saves.at(-1)).toEqual({ __native__: 'opus', __voice__: 'prov:off' });
		expect(row(/Not in voice calls/)).toBeTruthy();
		await fireEvent.click(within(screen.getByRole('listbox', { name: 'Voice calls' })).getByRole('option', { name: /Same as this agent/ }));
		// The editor drops blank entries when it saves.
		expect(saves.at(-1)).toEqual({ __native__: 'opus', __voice__: '' });
	});

	it('shows a saved voice model as it is', () => {
		live({ __native__: 'opus', __voice__: encodeProviderModel('chatgpt-row', 'gpt-6.1-sol') });
		expect(row(/^GPT 6\.1 Sol/)).toBeTruthy();
	});
});

describe('one model for this agent', () => {
	const pins = { __native__: 'opus', __voice__: 'sonnet' };
	const single = { __any__: encodeProviderModel('chatgpt-row', 'gpt-6.1-sol'), __voice__: 'sonnet' };

	it('replaces the pins with the picked model, keeps voice, and changing back restores them', async () => {
		const { saves } = live(pins);
		await fireEvent.click(choice(/Use one model/));
		await pick('Model', /GPT 6\.1 Sol/);
		expect(saves.at(-1)).toEqual(single);
		await fireEvent.click(choice(/per provider/));
		expect(saves.at(-1)).toEqual(pins);
	});

	it('survives an empty pick in another choice', async () => {
		const { saves } = live(single);
		await fireEvent.click(choice(/per provider/));
		expect(screen.getByText(/GPT 6\.1 Sol stays until then/)).toBeTruthy();
		await pick('Claude', /Not offered/);
		expect(saves).toEqual([]);
	});

	it('does not bring back a pin that was restored and then cleared', async () => {
		const { saves } = live(pins);
		await fireEvent.click(choice(/Use one model/));
		await pick('Model', /GPT 6\.1 Sol/);
		await fireEvent.click(choice(/per provider/));
		await pick('Claude', /Not offered/);
		const count = saves.length;
		await fireEvent.click(choice(/per provider/));
		expect(saves.length).toBe(count);
	});

	it('does not bring back old pins after newer ones came from elsewhere', async () => {
		const { saves, view } = live(pins);
		await fireEvent.click(choice(/Use one model/));
		await pick('Model', /GPT 6\.1 Sol/);
		await view.rerender({ providerModels: { __native__: 'haiku' } });
		await pick('Claude', /Not offered/);
		const count = saves.length;
		await fireEvent.click(choice(/per provider/));
		expect(saves.length).toBe(count);
	});

	it('follows a change saved elsewhere after a pick here', async () => {
		const { view } = live({});
		await fireEvent.click(choice(/Use one model/));
		await pick('Model', /GPT 6\.1 Sol/);
		await view.rerender({ providerModels: pins });
		expect(choice(/per provider/).getAttribute('aria-checked')).toBe('true');
	});

	it('names each picker, so equal models stay apart for a screen reader', () => {
		live({ __native__: 'opus', __any__: 'opus' });
		expect(screen.getByRole('button', { name: 'Claude', description: /Opus/ })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Any other provider', description: /Opus/ })).toBeTruthy();
	});
});

// Last: these replace the registry the tests above share.
describe('the voice calls row when an account cannot run', () => {
	const row = (value: RegExp) => screen.getByRole('button', { name: 'Voice calls', description: value });
	const provider = (id: string, model: string, extra: object = {}) => ({
		id, name: id, provider_type: 'openrouter', models: [{ id: model, label: `Label ${model}` }], default_model: model, ...extra
	});
	const hydrate = async (claude: object, providers: object[], extra: object = {}) => {
		mocks.get.mockResolvedValueOnce({
			models: [{ value: 'opus', label: 'Opus', family: 'opus' }], default: 'opus', legacy_map: {}, claude, providers, ...extra
		});
		await hydrateModelRegistry();
	};
	const on = { auth_kind: 'subscription', plan_type: null };

	it('names the model the switched-to account runs, as the server does', async () => {
		await hydrate(on, [provider('gateway', 'b'), provider('new', 'a', { account_ids: ['old'] })]);
		live({ __native__: encodeProviderModel('old', 'a'), gateway: 'b' });
		expect(row(/Same as this agent \(Label a\)/)).toBeTruthy();
		expect(screen.getByText('When a call hands it work.')).toBeTruthy();
	});

	// The server reads these as Claude whether or not the picker lists them (decode_subagent_binding).
	it.each([
		['sonnet', /\(Sonnet/],
		['claude-sonnet-4-5-20250929', /\((Claude )?Sonnet|\(claude-sonnet/i],
		['claude-later-9', /\(claude-later-9\)/]
	])('reads %s under a provider as Claude while the picker hides it', async (pin, label) => {
		await hydrate(on, [provider('gateway', 'b'), provider('other', 'c')], {
			hidden_models: [{ value: 'sonnet', label: 'Sonnet', family: 'sonnet' }]
		});
		live({ gateway: pin, other: 'c' });
		expect(row(label)).toBeTruthy();
		expect(screen.getByText('When a call hands it work.')).toBeTruthy();
	});

	it('moves on from Claude while it is off, and says when nothing is left', async () => {
		await hydrate({ auth_kind: null, plan_type: null, task_ready: false }, [provider('gateway', 'b')]);
		const { view } = live({ __native__: 'opus', gateway: 'b' });
		expect(row(/Same as this agent \(Label b\)/)).toBeTruthy();
		await view.rerender({ providerModels: { __native__: 'opus' } });
		expect(row(/Same as this agent \(Opus\)/)).toBeTruthy();
		expect(screen.getByText("Not offered: this model can't run here now.")).toBeTruthy();
	});
});
