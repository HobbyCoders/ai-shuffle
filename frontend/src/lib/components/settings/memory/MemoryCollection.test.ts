/**
 * Settings > Memory against a mocked memories API: filtering and search, the
 * explicit Save payload, a stale save keeping the draft, confirmed delete, a
 * failed load never reading as "no memories", memory text staying out of the
 * Settings search index, and what was learned: New and Undo, adding one every
 * chat is told, the learning switch, and the old page's links.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const http = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/client')>()),
	api: http
}));

import { settingsNav } from '$lib/settings/navigation.svelte';
import { MODULES } from '$lib/settings/registry';
import { assertCategoryCoverage } from '$lib/settings/testing/coverage';
import MemoryCollection from './MemoryCollection.svelte';
import type { LearnerOverview } from './learner-model.svelte';
import {
	MemoryModel,
	NEW_MEMORY,
	acquireMemoryModel,
	filterMemories,
	releaseMemoryModel,
	type MemoryItem
} from './memory-model.svelte';

const memory = (over: Partial<MemoryItem> = {}): MemoryItem => ({
	id: 'm1',
	revision: 3,
	metadata_version: 'meta+1',
	text: 'Alex prefers short status updates',
	when: 'when reporting progress',
	status: 'active',
	tier: 'user',
	source: 'user',
	scope: 'global',
	scope_label: 'All projects',
	always: false,
	this_worker_only: false,
	created_at: 1_700_000_000,
	updated_at: 1_700_000_000,
	last_recalled_at: null,
	expires_at: null,
	uses: 0,
	...over
});

const rows = [
	memory(),
	memory({ id: 'm2', text: 'Old deploy notes', when: null, status: 'archived', tier: 'agent', scope_label: 'Website' }),
	memory({ id: 'm3', text: 'Two answers disagree here', when: 'when two facts clash', tier: 'learned' })
];
const limits = { text_chars: 2000, when_chars: 140 };
const learner: LearnerOverview = {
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
	activity: [
		{
			at: 1_700_000_000,
			kind: 'reflection',
			ran: true,
			read: 12,
			rules: [
				{ id: 'm1', text: 'Alex prefers short status updates' },
				{ id: 'gone', text: 'Something deleted since' }
			],
			memories: 1,
			input_tokens: 4_200,
			output_tokens: 180,
			outcome: 'ok',
			error_kind: null
		}
	],
	guidance: [{ title: 'Act, don’t narrate', text: 'Do the work.', families: ['gpt', 'other models'] }]
};
const learnedRule = (over: Partial<MemoryItem> = {}) =>
	memory({
		id: 'r1',
		revision: 2,
		text: 'When a test fails: read the whole log.',
		when: null,
		tier: 'learned',
		rule: { applies_to: 'all', applies_label: 'All models' },
		new: true,
		previous_text: null,
		...over
	});
function serve(items: MemoryItem[], overview: LearnerOverview = learner) {
	const models = [
		{ value: 'all', label: 'All models' },
		{ value: 'gpt', label: 'GPT / Codex' }
	];
	http.get.mockImplementation(async (url: string) =>
		url === '/learner' ? structuredClone(overview) : { items, limits: { ...limits, rule_chars: 300 }, applies_to: models }
	);
}

async function show(item?: string) {
	settingsNav.reset();
	settingsNav.selectCategory('memory');
	if (item) settingsNav.go({ category: 'memory', item });
	const page = render(MemoryCollection);
	await waitFor(() => expect(http.get).toHaveBeenCalled());
	return page;
}

const textBox = () => screen.getByRole('textbox', { name: 'What to remember' }) as HTMLTextAreaElement;
const saveButton = () => screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;

beforeEach(() => {
	vi.clearAllMocks();
	releaseMemoryModel(new MemoryModel());
	http.get.mockImplementation(async (url: string) => (url === '/learner' ? structuredClone(learner) : { items: rows, limits }));
	http.put.mockImplementation(async (_path: string, body: { text: string; when: string | null }) =>
		memory({ text: body.text, when: body.when, revision: 3 })
	);
	http.delete.mockResolvedValue(undefined);
});
afterEach(() => cleanup());

describe('memory rules', () => {
	const view = { filter: 'active', scope: '', query: '' } as const;

	it('filters by status, place and text', () => {
		expect(filterMemories(rows, view).map((m) => m.id)).toEqual(['m1', 'm3']);
		expect(filterMemories(rows, { ...view, filter: 'archived' }).map((m) => m.id)).toEqual(['m2']);
		expect(filterMemories(rows, { ...view, filter: 'all', scope: 'Website' }).map((m) => m.id)).toEqual(['m2']);
		expect(filterMemories(rows, { ...view, query: 'PROGRESS' }).map((m) => m.id)).toEqual(['m1']);
	});

	it('keeps a draft across pages and drops a clean model', async () => {
		const model = acquireMemoryModel();
		await model.load();
		model.ensure('m1');
		model.forms.m1.text = 'A draft';
		releaseMemoryModel(model);
		const closing = new Event('beforeunload', { cancelable: true });
		window.dispatchEvent(closing);
		expect(closing.defaultPrevented).toBe(true);
		const back = acquireMemoryModel();
		expect(back.forms.m1.text).toBe('A draft');
		back.discard('m1');
		releaseMemoryModel(back);
		expect(acquireMemoryModel()).not.toBe(back);
		const clean = new Event('beforeunload', { cancelable: true });
		window.dispatchEvent(clean);
		expect(clean.defaultPrevented).toBe(false);
	});

	it('flags a newer saved version without touching the draft', async () => {
		const model = new MemoryModel();
		await model.load();
		model.ensure('m1');
		model.forms.m1.text = 'My draft';
		http.get.mockResolvedValue({ items: [memory({ revision: 4, text: 'Newer' })], limits });
		await model.load();
		expect(model.remote.m1).toBe('changed');
		expect(model.forms.m1.text).toBe('My draft');
		expect(model.forms.m1.base.revision).toBe(3);
	});
});

describe('Settings > Memory page', () => {
	it('saves only when changed, sending the version it was opened from', async () => {
		await show('m1');
		await screen.findByRole('textbox', { name: 'What to remember' });
		expect(saveButton().disabled).toBe(true);
		await fireEvent.input(textBox(), { target: { value: 'Keep updates very short' } });
		expect(saveButton().disabled).toBe(false);
		await fireEvent.click(saveButton());
		await waitFor(() => expect(http.put).toHaveBeenCalledTimes(1));
		expect(http.put).toHaveBeenCalledWith('/memories/m1', {
			text: 'Keep updates very short',
			when: 'when reporting progress',
			expected_revision: 3,
			expected_metadata_version: 'meta+1'
		});
		await waitFor(() => expect(saveButton().disabled).toBe(true));
	});

	it('shows an act-time rule summary under the when-line and saves an edit to it', async () => {
		const rule = memory({
			id: 'm4',
			text: 'Never deploy while CI is running. Check the run list first.',
			when: 'When deploying the site',
			act_time: true,
			summary: null,
			derived_summary: 'Never deploy while CI is running.'
		});
		serve([rule, ...rows]);
		http.put.mockImplementation(async (_path: string, body: { summary?: string }) => ({
			...rule,
			summary: body.summary ?? null,
			derived_summary: null
		}));
		await show('m4');
		const box = (await screen.findByRole('textbox', { name: 'Rule before acting' })) as HTMLInputElement;
		expect(box.value).toBe('');
		expect(box.placeholder).toBe('Never deploy while CI is running.');
		const derivedNote = screen.getByText('Taken from the first sentence until you write one.');
		// No empty problem span beside the note while nothing is wrong.
		expect(derivedNote.parentElement?.querySelector('.mem-problem')).toBeNull();
		await fireEvent.input(box, { target: { value: 'Not while CI is still running; wait for green first.' } });
		await fireEvent.click(saveButton());
		await waitFor(() => expect(http.put).toHaveBeenCalledTimes(1));
		expect(http.put).toHaveBeenCalledWith('/memories/m4', {
			text: rule.text,
			when: 'When deploying the site',
			summary: 'Not while CI is still running; wait for green first.',
			expected_revision: 3,
			expected_metadata_version: 'meta+1'
		});
	});

	it('keeps the draft on a stale save and offers the latest version', async () => {
		http.put.mockRejectedValue({ status: 409, detail: 'This memory changed since you opened it.' });
		await show('m1');
		await screen.findByRole('textbox', { name: 'What to remember' });
		await fireEvent.input(textBox(), { target: { value: 'My careful draft' } });
		await fireEvent.click(saveButton());
		await screen.findByText(/changed since you opened it/);
		expect(textBox().value).toBe('My careful draft');
		serve([memory({ revision: 4, text: 'The newer text' })]);
		await fireEvent.click(screen.getByRole('button', { name: 'Load latest' }));
		await waitFor(() => expect(textBox().value).toBe('The newer text'));
	});

	it('follows a past version to the memory it is saved as, listing each once', async () => {
		const past = memory({ id: 'm1.abcdef0123', text: 'Alex likes long updates', status: 'archived' });
		serve([memory(), past]);
		await show(past.id);
		await screen.findByRole('textbox', { name: 'What to remember' });
		await fireEvent.input(textBox(), { target: { value: 'Alex likes detailed updates' } });
		const now = memory({ text: 'Alex likes detailed updates', revision: 4 });
		const replaced = memory({ id: 'm1.0123abcdef', status: 'archived' });
		http.put.mockResolvedValue(now);
		serve([now, past, replaced]);
		await fireEvent.click(saveButton());
		await waitFor(() => expect(settingsNav.selectedItem('memory')).toBe('m1'));
		await waitFor(() => expect(textBox().value).toBe('Alex likes detailed updates'));
		expect(saveButton().disabled).toBe(true);
		expect(http.get.mock.calls.filter(([url]) => url === '/memories')).toHaveLength(2);

		const model = new MemoryModel();
		model.items = [memory(), past];
		model.ensure(past.id)!.text = 'Alex likes detailed updates';
		http.get.mockRejectedValue(new Error('offline'));
		expect(await model.save(past.id)).toBe('m1');
		expect(model.items.map((m) => m.id)).toEqual(['m1']);
	});

	it('keeps what was typed while a past version was being saved', async () => {
		const past = memory({ id: 'm1.abcdef0123', text: 'Long updates', status: 'archived' });
		const model = new MemoryModel();
		model.items = [memory(), past];
		const now = memory({ text: 'Detailed updates', revision: 4 });
		const typeDuringSave = () =>
			http.put.mockImplementation(async () => {
				model.forms[past.id].text = 'Detailed updates, with links';
				return now;
			});
		http.get.mockResolvedValue({ items: [now], limits });

		model.ensure(past.id)!.text = 'Detailed updates';
		typeDuringSave();
		expect(await model.save(past.id)).toBe('m1');
		expect(model.forms.m1.text).toBe('Detailed updates, with links');
		expect(model.dirty('m1')).toBe(true);
		expect(model.forms[past.id]).toBeUndefined();

		// The memory already has a draft of its own: neither replaces the other.
		model.items = [now, past];
		model.forms.m1.text = 'Another draft';
		model.ensure(past.id)!.text = 'Detailed updates';
		expect(await model.save(past.id)).toBe(past.id);
		expect(model.forms.m1.text).toBe('Another draft');
		expect(model.forms[past.id].text).toBe('Detailed updates, with links');
		expect(model.remote[past.id]).toBe('deleted');
	});

	it('deletes only after confirming, with the version it was opened from', async () => {
		http.delete.mockImplementationOnce(async () => serve(rows.slice(1)));
		await show('m1');
		await screen.findByRole('textbox', { name: 'What to remember' });
		await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
		expect(http.delete).not.toHaveBeenCalled();
		await screen.findByText(/permanently on all your workers/);
		// The trigger has swapped for the confirm, which keeps the same word.
		await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(http.delete).toHaveBeenCalledWith('/memories/m1?expected_revision=3&expected_metadata_version=meta%2B1'));
		await waitFor(() => expect(settingsNav.selectedItem('memory')).toBeFalsy());
		await waitFor(() => expect(screen.queryByText(rows[0].text)).toBeNull());
	});

	it('renders every setting the registry lists, where search opens it', async () => {
		await assertCategoryCoverage('memory', async ({ item }) => {
			const page = await show(item);
			if (item === 'learning') await screen.findByRole('switch');
			return page;
		});
	});

	it('keeps memory text out of the Settings search index', () => {
		const entry = MODULES.memory;
		// Only the fixed rows: the page, learning and the health check, never a memory.
		expect(entry.entries.map((e) => e.id)).toEqual(['memory.list', 'memory.learning', 'memory.learningCalls', 'memory.health']);
		expect('searchSource' in entry).toBe(false);
	});
});

describe('what agents learned, on the same page', () => {
	it('lists it with everything else, marked New, and filters to it', async () => {
		serve([learnedRule({ scope: 'project:p1', scope_label: 'Website', rule: { applies_to: 'gpt', applies_label: 'GPT / Codex' } }), ...rows]);
		await show();
		expect(await screen.findByText(/^Learned · Website · GPT \/ Codex/)).toBeTruthy();
		expect(screen.getAllByText('New', { selector: '.mem-new' })).toHaveLength(1);
		expect(screen.getByText('Every chat in this project is told this.')).toBeTruthy();
		expect(filterMemories([learnedRule(), ...rows], { filter: 'new', scope: '', query: '' }).map((m) => m.id)).toEqual(['r1']);
	});

	it('asks for nothing: no Keep, only Undo, which deletes what was just added', async () => {
		serve([learnedRule(), ...rows]);
		http.post.mockImplementationOnce(async () => {
			serve(rows);
			return { deleted: 'r1' };
		});
		await show('r1');
		const undo = await screen.findByRole('button', { name: 'Undo' });
		expect(screen.queryByRole('button', { name: /keep/i })).toBeNull();
		expect(saveButton().disabled).toBe(true);
		await fireEvent.click(undo);
		await waitFor(() =>
			expect(http.post).toHaveBeenCalledWith('/memories/r1/undo', { expected_revision: 2, expected_metadata_version: 'meta+1' })
		);
		await waitFor(() => expect(settingsNav.selectedItem('memory')).toBeFalsy());
		await waitFor(() => expect(screen.queryByText(learnedRule().text)).toBeNull());
	});

	it('says where a memory that only moved came from', async () => {
		serve([memory({ id: 'm1', new: true, scope: 'project:site', scope_label: 'Website', moved_from: 'All projects' })]);
		await show('m1');
		expect(await screen.findByText(/Moved from All projects to Website/)).toBeTruthy();
		expect(screen.queryByText('Before this update')).toBeNull();
		expect(screen.getByRole('button', { name: 'Undo' })).toBeTruthy();
	});

	it('brings back the earlier words, and never undoes over a draft', async () => {
		serve([learnedRule({ previous_text: 'When a test fails: retry.' })]);
		const model = new MemoryModel();
		await model.load();
		model.ensure('r1')!.text = 'My draft';
		expect(await model.undo('r1')).toBeNull();
		expect(http.post).not.toHaveBeenCalled();
		model.discard('r1');
		const restored = learnedRule({ revision: 3, text: 'When a test fails: retry.', new: false });
		const archived = memory({ id: 'm9', text: 'Made room for it', status: 'archived' });
		model.items = [...model.items, { ...archived, status: 'active' }];
		http.post.mockImplementationOnce(async () => {
			serve([restored, archived]);
			expect(model.locked).toBe('r1');
			return { restored };
		});
		expect(await model.undo('r1')).toBe('restored');
		// The one it pushed out reads as archived without opening the page again.
		await waitFor(() => expect(model.item('m9')?.status).toBe('archived'));
		expect(model.forms.r1.text).toBe('When a test fails: retry.');
		expect(model.forms.r1.base.revision).toBe(3);
	});

	it('adds one every chat is told, with the models picked, in the draft’s place', async () => {
		serve(rows);
		let answer = (_: MemoryItem) => {};
		http.post.mockReturnValueOnce(new Promise<MemoryItem>((resolve) => (answer = resolve)));
		await show(NEW_MEMORY);
		const replace = vi.spyOn(settingsNav, 'replaceItem');
		await fireEvent.input(await screen.findByRole('textbox', { name: 'What to remember' }), { target: { value: '  List   steps.  ' } });
		await waitFor(() => expect(screen.getByRole('option', { name: 'GPT / Codex' })).toBeTruthy());
		await fireEvent.change(screen.getByRole('combobox', { name: 'Models' }), { target: { value: 'gpt' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Add' }));
		await waitFor(() => expect(http.post).toHaveBeenCalledWith('/memories', { text: 'List steps.', when: null, applies_to: 'gpt' }));
		// Nothing can be typed that the answer would drop.
		expect((screen.getByRole('textbox', { name: 'When this applies' }) as HTMLInputElement).disabled).toBe(true);
		expect(textBox().readOnly).toBe(true);
		answer(learnedRule({ id: 'r9', tier: 'user', new: false }));
		// The saved memory takes the draft's place: no extra Back step to an empty form.
		await waitFor(() => expect(replace).toHaveBeenCalledWith('r9', 'memory'));
		replace.mockRestore();
	});

	it('holds a memory to the short limit only while every chat is told it', async () => {
		serve(rows);
		const model = new MemoryModel();
		await model.load();
		const form = model.ensure(NEW_MEMORY)!;
		model.forms[NEW_MEMORY].text = 'x'.repeat(301);
		expect(form).toBeTruthy();
		expect(model.canSave(NEW_MEMORY)).toBe(false);
		model.forms[NEW_MEMORY].when = 'when releasing';
		expect(model.canSave(NEW_MEMORY)).toBe(true);
		// A refresh of the list never touches the draft.
		await model.load();
		expect(model.remote[NEW_MEMORY]).toBeUndefined();
		expect(model.forms[NEW_MEMORY].when).toBe('when releasing');
	});

	it('keeps the form after Discard, and offers no latest version of what was never added', async () => {
		serve(rows);
		http.post.mockRejectedValueOnce({ status: 409, detail: 'Another memory already says this. Edit that one instead.' });
		await show(NEW_MEMORY);
		await fireEvent.input(await screen.findByRole('textbox', { name: 'What to remember' }), { target: { value: 'Same as another' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Add' }));
		expect(await screen.findByText(/already says this/)).toBeTruthy();
		expect(screen.queryByRole('button', { name: 'Load latest' })).toBeNull();
		expect(textBox().value).toBe('Same as another');
		await fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
		await waitFor(() => expect(textBox().value).toBe(''));
	});

	it('leaves the draft of a memory that adding the same one resolves to', async () => {
		serve(rows);
		const model = new MemoryModel();
		await model.load();
		model.ensure('m1')!.text = 'A careful draft';
		model.forms.m1.text = 'A careful draft';
		model.ensure(NEW_MEMORY);
		model.forms[NEW_MEMORY].text = rows[0].text;
		http.post.mockResolvedValueOnce(memory());
		expect(await model.save(NEW_MEMORY)).toBe('m1');
		expect(model.forms.m1.text).toBe('A careful draft');
		expect(model.items.filter((m) => m.id === 'm1')).toHaveLength(1);
	});

	it('shows at once what an added or saved memory pushed into the archive', async () => {
		const other = memory({ id: 'm9', text: 'Use yarn for installs' });
		serve([memory(), other]);
		const model = new MemoryModel();
		await model.load();
		model.ensure(NEW_MEMORY);
		model.forms[NEW_MEMORY].text = 'Use pnpm; it replaces yarn';
		const added = memory({ id: 'm10', text: 'Use pnpm; it replaces yarn' });
		http.post.mockImplementationOnce(async () => {
			serve([added, memory(), { ...other, status: 'archived' }]);
			return added;
		});
		expect(await model.save(NEW_MEMORY)).toBe('m10');
		await waitFor(() => expect(model.item('m9')?.status).toBe('archived'));

		model.ensure('m1');
		model.forms.m1.text = 'Alex prefers long updates';
		const saved = memory({ text: 'Alex prefers long updates', revision: 4 });
		http.put.mockImplementationOnce(async () => {
			serve([saved, { ...added, status: 'archived' }]);
			return saved;
		});
		expect(await model.save('m1')).toBe('m1');
		await waitFor(() => expect(model.item('m10')?.status).toBe('archived'));
	});

	it('restores an archived memory without an edit', async () => {
		serve([learnedRule({ status: 'archived', new: false })]);
		http.put.mockResolvedValueOnce(learnedRule({ tier: 'user', new: false }));
		await show('r1');
		await fireEvent.click(await screen.findByRole('button', { name: 'Restore' }));
		await waitFor(() =>
			expect(http.put).toHaveBeenCalledWith('/memories/r1', {
				text: learnedRule().text,
				when: null,
				applies_to: 'all',
				expected_revision: 2,
				expected_metadata_version: 'meta+1'
			})
		);
	});

	it('shows a permission in the owner’s words, to delete but not to edit', async () => {
		serve([memory({ id: 'p1', text: 'Merge PRs once CI is green.', permission: true })]);
		await show('p1');
		expect((await screen.findByRole('textbox', { name: 'What to remember' })).hasAttribute('readonly')).toBe(true);
		expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
		expect(screen.getByRole('button', { name: 'Delete' })).toBeTruthy();
	});
});

describe('Learning', () => {
	it('switches learning off through the owner policy', async () => {
		const off = structuredClone(learner);
		await show('learning');
		const toggle = await screen.findByRole('switch', { name: 'Learn from chats' });
		off.setup.enabled = false;
		serve(rows, off);
		await fireEvent.click(toggle);
		await waitFor(() => expect(http.put).toHaveBeenCalledWith('/settings/owner-policy', { learner_enabled: false }));
		expect(await screen.findAllByText(/no learning calls/)).not.toHaveLength(0);
	});

	it('links a recent pass to what it taught while that is still listed', async () => {
		await show('learning');
		expect(await screen.findByText('Something deleted since', { selector: '.lb-gone' })).toBeTruthy();
		await fireEvent.click(await screen.findByText('Alex prefers short status updates', { selector: '.lb-link' }));
		expect(settingsNav.selectedItem('memory')).toBe('m1');
	});

	it('says so when it cannot load, and never looks switched off', async () => {
		http.get.mockImplementation(async (url: string) => {
			if (url === '/learner') throw new Error('offline');
			return { items: rows, limits };
		});
		await show('learning');
		expect(await screen.findByText('Unavailable')).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
		expect(screen.queryByRole('switch')).toBeNull();
	});
});
