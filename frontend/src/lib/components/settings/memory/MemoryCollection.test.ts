/**
 * Settings > Memory against a mocked memories API: filtering and search, the
 * explicit Save payload, a stale save keeping the draft, confirmed delete, a
 * failed load never reading as "no memories", and memory text staying out of
 * the Settings search index.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';

const http = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('$lib/api/client', async (importOriginal) => ({
	...(await importOriginal<typeof import('$lib/api/client')>()),
	api: http
}));

import { settingsNav } from '$lib/settings/navigation.svelte';
import { MODULES } from '$lib/settings/registry';
import MemoryCollection from './MemoryCollection.svelte';
import {
	MemoryModel,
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
	http.get.mockResolvedValue({ items: rows, limits });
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
		http.get.mockResolvedValue({ items: [rule, ...rows], limits: { ...limits, summary_chars: 140 } });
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
		http.get.mockResolvedValue({ items: [memory({ revision: 4, text: 'The newer text' })], limits });
		await fireEvent.click(screen.getByRole('button', { name: 'Load latest' }));
		await waitFor(() => expect(textBox().value).toBe('The newer text'));
	});

	it('follows a past version to the memory it is saved as, listing each once', async () => {
		const past = memory({ id: 'm1.abcdef0123', text: 'Alex likes long updates', status: 'archived' });
		http.get.mockResolvedValue({ items: [memory(), past], limits });
		await show(past.id);
		await screen.findByRole('textbox', { name: 'What to remember' });
		await fireEvent.input(textBox(), { target: { value: 'Alex likes detailed updates' } });
		const now = memory({ text: 'Alex likes detailed updates', revision: 4 });
		const replaced = memory({ id: 'm1.0123abcdef', status: 'archived' });
		http.put.mockResolvedValue(now);
		http.get.mockResolvedValue({ items: [now, past, replaced], limits });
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

	it('keeps memory text out of the Settings search index', () => {
		const entry = MODULES.memory;
		// Only the fixed rows: the page and its health check, never a memory.
		expect(entry.entries.map((e) => e.id)).toEqual(['memory.list', 'memory.health']);
		expect('searchSource' in entry).toBe(false);
	});
});
