import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import NotesCard from './NotesCard.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import {
	createNote, deleteNote, getNote, getNoteAttachments, getNoteTags, getNotes, noteAttachmentDownloadUrl, updateNote
} from '$lib/api/client';

vi.mock('$lib/api/client', () => ({
	getNotes: vi.fn(), getNote: vi.fn(), createNote: vi.fn(), updateNote: vi.fn(),
	deleteNote: vi.fn(), getNoteTags: vi.fn(), getNoteAttachments: vi.fn(), uploadNoteAttachment: vi.fn(),
	deleteNoteAttachment: vi.fn(), noteAttachmentDownloadUrl: vi.fn()
}));

// No router: an open note gets no history step, and Back closes it in the page.
vi.mock('$app/navigation', () => ({ pushState: () => { throw new Error('no router'); }, replaceState: () => {}, goto: vi.fn() }));

const note = (id: string, over: Record<string, unknown> = {}) => ({
	id, title: `Note ${id}`, content: `content ${id}`, tags: [] as string[], is_pinned: false, file_path: null,
	created_at: '2026-09-01', updated_at: '2026-09-01', ...over
});
const body = () => screen.getByPlaceholderText(/Write your note/) as HTMLTextAreaElement;
const title = () => screen.getByRole('textbox', { name: 'Note title' }) as HTMLInputElement;
const newNote = () => screen.getAllByRole('button', { name: 'New note' })[0];
const dialog = () => screen.queryByRole('dialog');
const confirmIn = (label: string) => within(dialog()!).getAllByRole('button', { name: label }).at(-1)!;

beforeEach(() => {
	vi.clearAllMocks();
	sessionStorage.clear();
	vi.mocked(getNotes).mockResolvedValue([note('A', { is_pinned: true, tags: ['ideas'] }), note('B')]);
	vi.mocked(getNoteTags).mockResolvedValue([{ name: 'ideas', count: 1, color: null }]);
	vi.mocked(getNoteAttachments).mockResolvedValue([]);
	vi.mocked(getNote).mockImplementation(async id => (id === 'A' ? note('A', { is_pinned: true, tags: ['ideas'] }) : note(id)));
	vi.mocked(updateNote).mockImplementation(async (id, data) => ({ ...note(id), ...data }));
	vi.mocked(createNote).mockImplementation(async data => ({ ...note('new'), ...data }));
	vi.mocked(deleteNote).mockResolvedValue(undefined as never);
	vi.mocked(noteAttachmentDownloadUrl).mockImplementation((n, a) => `/dl/${n}/${a}`);
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
});
afterEach(() => { cleanup(); resourceSync.clear(); vi.useRealTimers(); sessionStorage.clear(); vi.unstubAllGlobals(); });

describe('Notes create, rename and delete', () => {
	it('deletes the open note only after confirmation and returns to the empty editor', async () => {
		render(NotesCard);
		await fireEvent.click(await screen.findByRole('button', { name: /Note B content B/ }));
		await waitFor(() => expect(title().value).toBe('Note B'));
		await fireEvent.click(screen.getByRole('button', { name: 'More note actions' }));
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Delete note' }));
		expect(dialog()!.textContent).toContain('Delete this note? This cannot be undone.');
		await fireEvent.click(confirmIn('Cancel'));
		expect(deleteNote).not.toHaveBeenCalled();
		expect(title().value).toBe('Note B');

		vi.mocked(getNotes).mockResolvedValue([note('A', { is_pinned: true })]);
		await fireEvent.click(screen.getByRole('button', { name: 'More note actions' }));
		await fireEvent.click(screen.getByRole('menuitem', { name: 'Delete note' }));
		await fireEvent.click(confirmIn('Delete'));
		await waitFor(() => expect(screen.getByText('Select a note')).toBeTruthy());
		expect(deleteNote).toHaveBeenCalledExactlyOnceWith('B');
		await waitFor(() => expect(screen.queryByRole('button', { name: /Note B content B/ })).toBeNull());
		expect(updateNote).not.toHaveBeenCalled();
	});

	it('going back keeps the rows on screen while the list is read again', async () => {
		render(NotesCard);
		await fireEvent.click(await screen.findByRole('button', { name: /Note B/ }));
		await waitFor(() => expect(title().value).toBe('Note B'));
		vi.mocked(getNotes).mockReturnValue(new Promise(() => {}));
		await new Promise((done) => setTimeout(done));
		await fireEvent.click(screen.getByRole('button', { name: 'Back to Notes' }));
		await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Note title' })).toBeNull());
		expect(screen.getByRole('button', { name: /Note B/ })).toBeTruthy();
	});

	it('closing an untitled draft asks first, and discarding it closes the editor without saving', async () => {
		render(NotesCard);
		await fireEvent.click(newNote());
		await fireEvent.input(body(), { target: { value: 'scratch thought' } });
		await new Promise((done) => setTimeout(done));
		await fireEvent.click(screen.getByRole('button', { name: 'Back to Notes' }));
		expect(dialog()!.textContent).toContain('You have unsaved changes. Discard them?');
		await fireEvent.click(confirmIn('Discard'));
		await waitFor(() => expect(screen.getByText('Select a note')).toBeTruthy());
		expect(createNote).not.toHaveBeenCalled();
		expect(sessionStorage.getItem('ai-shuffle-note-draft')).toBeNull();
	});
});

describe('Notes preview and filtering', () => {
	it('renders a sanitised markdown preview with attachment references, and toggles back to the editor', async () => {
		vi.mocked(getNoteAttachments).mockResolvedValue([{ id: 'att1', filename: 'spec.pdf' }] as never);
		vi.mocked(getNote).mockResolvedValue(note('B', {
			content: '# Heading\n\n**bold** <img src=x onerror="alert(1)"> @[spec.pdf](attachment://att1) @[gone.png](attachment://att9)'
		}));
		render(NotesCard);
		await fireEvent.click(await screen.findByRole('button', { name: /Note B content B/ }));
		await fireEvent.click(screen.getByRole('tab', { name: 'Edit' }));
		await waitFor(() => expect(body().value).toContain('# Heading'));
		await screen.findByTitle('Download spec.pdf');
		await fireEvent.click(screen.getByRole('tab', { name: 'Preview' }));
		const region = screen.getByRole('region', { name: 'Note content' });
		expect(region.querySelector('h1')?.textContent).toBe('Heading');
		expect(region.querySelector('strong')?.textContent).toBe('bold');
		expect(region.querySelector('[onerror]')).toBeNull();
		const ref = within(region).getByRole('link', { name: '@spec.pdf' });
		expect(ref.getAttribute('href')).toBe('/dl/B/att1');
		expect(region.querySelector('.note-ref--missing')?.textContent).toBe('@gone.png');
		expect(screen.queryByPlaceholderText(/Write your note/)).toBeNull();
		await fireEvent.click(screen.getByRole('tab', { name: 'Edit' }));
		expect(body().value).toContain('**bold**');
	});
});
