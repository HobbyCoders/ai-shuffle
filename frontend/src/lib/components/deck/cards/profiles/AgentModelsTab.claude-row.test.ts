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
