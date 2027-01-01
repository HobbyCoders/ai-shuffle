/**
 * Settings > Learned behaviour against a mocked learner API: rules list with
 * the New badge, undo, adding a rule, the on/off switch writing the owner
 * policy, pass summaries in plain words, and registry coverage with data.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const http = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/client')>()),
	api: http
}));

import { settingsNav } from '$lib/settings/navigation.svelte';
import LearningCollection from './LearningCollection.svelte';
import { type LearnedRule, type LearnerOverview, type LearnerPass } from './learning-model.svelte';

const now = Math.floor(Date.now() / 1000);
const rule = (over: Partial<LearnedRule> = {}): LearnedRule => ({
	id: 'r1',
	revision: 2,
	metadata_version: 'meta+1',
	text: 'When a test fails: read the whole log before retrying.',
	applies_to: 'all',
	applies_label: 'All models',
	kept: false,
	new: true,
	previous_text: null,
	scope_label: 'All projects',
	created_at: now - 60,
	updated_at: now - 60,
	expires_at: now + 86_400 * 30,
	...over
});
const pass = (over: Partial<LearnerPass> = {}): LearnerPass => ({
	at: now - 120,
	kind: 'pass',
	ran: true,
	read: 12,
	rules: [{ id: 'r1', text: rule().text }],
	memories: 1,
	input_tokens: 4_200,
	output_tokens: 180,
	outcome: 'ok',
	error_kind: null,
	...over
});

let overview: LearnerOverview;
function fresh(): LearnerOverview {
	return {
		setup: {
			enabled: true,
			daily_calls_setting: 0,
			daily_cap: 48,
			cap_source: 'metered_default',
			calls_today: 3,
			model: 'claude-opus-4-8',
			billing: 'metered',
			pass_chars: 32_000
		},
		rules: [rule(), rule({ id: 'r2', text: 'When replying: keep it short.', kept: true, new: false, applies_to: 'claude', applies_label: 'Claude', expires_at: null })],
		activity: [pass()],
		guidance: [{ title: 'Act, don’t narrate', text: 'Do the work.', families: ['gpt', 'other models'] }],
		applies_to: [
			{ value: 'all', label: 'All models' },
			{ value: 'claude', label: 'Claude' },
			{ value: 'gpt', label: 'GPT / Codex' }
		],
		limits: { rule_chars: 300, learned_rules: 24 }
	};
}

async function show(item?: string) {
	settingsNav.reset();
	settingsNav.selectCategory('learning');
	if (item) settingsNav.go({ category: 'learning', item });
	const page = render(LearningCollection);
	await waitFor(() => expect(http.get).toHaveBeenCalledWith('/learner'));
	return page;
}

beforeEach(() => {
	vi.clearAllMocks();
	overview = fresh();
	http.get.mockImplementation(async () => structuredClone(overview));
	http.put.mockResolvedValue({});
	http.post.mockResolvedValue({});
	http.delete.mockResolvedValue(undefined);
});

describe('rules', () => {
	it('names the project of a rule that counts in one only', async () => {
		overview.rules = [rule({ text: 'Everywhere rule.' }), rule({ id: 'r2', text: 'Website rule.', scope_label: 'Website' })];
		await show();
		expect(await screen.findByText(/^Website · All models · Learned/)).toBeTruthy();
		expect(screen.getAllByText(/^All models · Learned/)).toHaveLength(1);
	});

	it('undoes a rule the learner just added', async () => {
		http.post.mockResolvedValueOnce({ deleted: 'r1' });
		await show('r1');
		await fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
		await waitFor(() =>
			expect(http.post).toHaveBeenCalledWith('/learner/rules/r1/undo', { expected_revision: 2, expected_metadata_version: 'meta+1' })
		);
	});

	it('adds a rule as the owner’s own, with the family picked', async () => {
		http.post.mockResolvedValueOnce(rule({ id: 'r9', kept: true, new: false }));
		await show('new-rule');
		// The saved rule takes the draft's place: no extra Back step to an empty form.
		const replace = vi.spyOn(settingsNav, 'replaceItem');
		const box = (await screen.findByRole('textbox', { name: 'Rule text' })) as HTMLTextAreaElement;
		await fireEvent.input(box, { target: { value: '  When   asked for a plan: list   steps.  ' } });
		await fireEvent.change(screen.getByRole('combobox', { name: 'Applies to' }), { target: { value: 'gpt' } });
		await fireEvent.click(screen.getAllByRole('button', { name: 'Add rule' }).at(-1)!);
		await waitFor(() =>
			expect(http.post).toHaveBeenCalledWith('/learner/rules', { text: 'When asked for a plan: list steps.', applies_to: 'gpt' })
		);
		await waitFor(() => expect(replace).toHaveBeenCalledWith('r9', 'learning'));
		replace.mockRestore();
	});
});

describe('setup', () => {
	it('switches the learner off through the owner policy', async () => {
		await show('setup');
		const toggle = await screen.findByRole('switch', { name: 'Learn from chats' });
		overview.setup.enabled = false;
		await fireEvent.click(toggle);
		await waitFor(() => expect(http.put).toHaveBeenCalledWith('/settings/owner-policy', { learner_enabled: false }));
		expect(await screen.findAllByText(/no learning calls/)).not.toHaveLength(0);
	});
});
