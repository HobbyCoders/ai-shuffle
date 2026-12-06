import { afterEach, expect, it, vi } from 'vitest';

import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import FileAutocomplete from './FileAutocomplete.svelte';

const { getNotesAutocomplete, getSubagentsForAutocomplete } = vi.hoisted(() => ({ getNotesAutocomplete: vi.fn(), getSubagentsForAutocomplete: vi.fn() }));
vi.mock('$lib/api/client', () => ({ getNotesAutocomplete, getSubagentsForAutocomplete }));
vi.mock('$lib/api/git', () => ({ getWorktreeFiles: vi.fn().mockResolvedValue({ files: [] }) }));

afterEach(() => { cleanup(); vi.resetAllMocks(); vi.unstubAllGlobals(); });
const note = (title: string) => ({ id: 'note-test', title, preview: 'truncated preview', tags: [], file_path: 'notes/test.md' });
const props = { visible: true, projectId: 'project', onSelect: vi.fn(), onClose: vi.fn() };

function deferredNotes() {
    let resolve!: (notes: ReturnType<typeof note>[]) => void;
    const promise = new Promise<ReturnType<typeof note>[]>(done => { resolve = done; });
    return { promise, resolve };
}

it.each(['Enter', 'Tab'])('consumes %s while the next note query is pending, then selects only its result', async (key) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ files: [] }) }));
    const pending = deferredNotes();
    getNotesAutocomplete.mockResolvedValueOnce([note('Result A')]).mockReturnValueOnce(pending.promise);
    const { component, rerender } = render(FileAutocomplete, { ...props, inputValue: '@Notes/alpha' });
    await screen.findByText('Result A');
    await rerender({ inputValue: '@Notes/beta' });
    await waitFor(() => expect(getNotesAutocomplete).toHaveBeenLastCalledWith('beta', 30));
    const event = new KeyboardEvent('keydown', { key, cancelable: true });
    expect(component.handleKeyDown(event)).toBe(true);
    expect(event.defaultPrevented).toBe(true);
    expect(props.onSelect).not.toHaveBeenCalled();
    pending.resolve([note('Result B')]);
    await screen.findByText('Result B');
    expect(component.handleKeyDown(new KeyboardEvent('keydown', { key, cancelable: true }))).toBe(true);
    expect(props.onSelect).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ name: 'Result B' }));
});

it.each(['', '@'])('invalidates an in-flight note response when the query is cleared to %j', async (inputValue) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ files: [] }) }));
    const pending = deferredNotes();
    getNotesAutocomplete.mockReturnValue(pending.promise);
    const { component, rerender } = render(FileAutocomplete, { ...props, inputValue: '@Notes/alpha' });
    await waitFor(() => expect(getNotesAutocomplete).toHaveBeenCalled());
    await rerender({ inputValue, visible: false });
    pending.resolve([note('Stale note')]);
    await Promise.resolve(); await Promise.resolve();
    await rerender({ visible: true, inputValue: '@' });
    await screen.findByRole('option', { name: /Notes/ });
    expect(screen.queryByText('Stale note')).toBeNull();
    component.handleKeyDown(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true }));
    expect(props.onSelect).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'note' }));
});

it('keeps Escape, parent backspace and arrows available while notes are loading', async () => {
    getNotesAutocomplete.mockReturnValue(deferredNotes().promise);
    const { component } = render(FileAutocomplete, { ...props, inputValue: '@Notes/' });
    await waitFor(() => expect(getNotesAutocomplete).toHaveBeenCalled());
    for (const key of ['ArrowUp', 'ArrowDown', 'Escape', 'Backspace']) {
        const event = new KeyboardEvent('keydown', { key, cancelable: true });
        expect(component.handleKeyDown(event)).toBe(true);
        expect(event.defaultPrevented).toBe(true);
    }
    expect(props.onClose).toHaveBeenCalledOnce();
    expect(props.onSelect).toHaveBeenCalledExactlyOnceWith({ name: '', type: 'directory', path: '' });
});

it('clears notes when the next request loses authorization', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ files: [] }) }));
    getNotesAutocomplete.mockResolvedValueOnce([note('Allowed note')]).mockRejectedValueOnce(new Error('Not authenticated'));
    const { rerender } = render(FileAutocomplete, { ...props, inputValue: '@Notes/allowed' });
    await waitFor(() => expect(screen.getByText((_, element) => element?.classList.contains('autocomplete-item-name') === true && element.textContent === 'Allowed note')).toBeTruthy());
    await rerender({ inputValue: '@Notes/forbidden' });
    await waitFor(() => expect(getNotesAutocomplete).toHaveBeenCalledWith('forbidden', 30));
    await waitFor(() => expect(screen.getByText("Couldn't load this list.")).toBeTruthy());
    await waitFor(() => expect(screen.queryByText((_, element) => element?.classList.contains('autocomplete-item-name') === true && element.textContent === 'Allowed note')).toBeNull());
});

it.each([false, true])('treats Shift+Enter as a new line, never a selection (pending query: %s) (#1194)', async (pendingQuery) => {
    getNotesAutocomplete.mockResolvedValue([note('Result A')]);
    const onSelect = vi.fn(), onClose = vi.fn();
    const { component } = render(FileAutocomplete, { ...props, onSelect, onClose, inputValue: '@Notes/alpha' });
    await screen.findByText('Result A');
    const event = new KeyboardEvent('keydown', { key: 'Enter', shiftKey: true, cancelable: true });
    expect(component.handleKeyDown(event, pendingQuery ? '@Notes/beta' : '@Notes/alpha')).toBe(false);
    expect(event.defaultPrevented).toBe(false);
    expect(onSelect).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
    const enter = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true });
    expect(component.handleKeyDown(enter, '@Notes/alpha')).toBe(true);
    expect(onSelect).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ name: 'Result A' }));
});

const failure = (status: number, detail?: string) => ({ ok: false, status, json: async () => (detail ? { detail } : {}) });
const OFFLINE = 'The worker running this chat is offline or unreachable.';

it('says why the file list failed and keeps the folders that do not depend on it', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(failure(503, OFFLINE)));
    render(FileAutocomplete, { ...props, sessionId: 'session', inputValue: '@' });
    await screen.findByText(OFFLINE);
    expect(screen.getAllByText('Notes', { exact: false }).length).toBeGreaterThan(0);
    expect(screen.queryByText('No matching items')).toBeNull();
});

it('stops the spinner when the request times out', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new DOMException('timed out', 'TimeoutError')));
    render(FileAutocomplete, { ...props, sessionId: 'session', inputValue: '@src/' });
    await screen.findByText('This list is taking too long to load.');
    expect(document.querySelector('.autocomplete-loading')).toBeNull();
});

it('tries again and clears the notice once the list loads', async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(failure(503, OFFLINE)).mockResolvedValue({
        ok: true, json: async () => ({ files: [{ name: 'back.md', type: 'file', path: 'back.md', size: 1 }] })
    });
    vi.stubGlobal('fetch', fetchMock);
    render(FileAutocomplete, { ...props, sessionId: 'session', inputValue: '@' });
    (await screen.findByRole('button', { name: 'Try again' })).click();
    await screen.findByText('back.md');
    expect(screen.queryByText(OFFLINE)).toBeNull();
});

it('asks for files by the id it was given and selects the relative path', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
        ok: true, json: async () => ({ files: [{ name: 'a.md', type: 'file', path: 'src/a.md', size: 1 }] })
    });
    vi.stubGlobal('fetch', fetchMock);
    const onSelect = vi.fn();
    render(FileAutocomplete, { ...props, onSelect, projectId: 'pv2-shared', sessionId: 'session', inputValue: '@src/' });
    (await screen.findByText('a.md')).click();
    expect(String(fetchMock.mock.calls[0][0])).toContain('/projects/pv2-shared/files?path=src&session_id=session');
    expect(onSelect).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ path: 'src/a.md' }));
});

it('offers project agents only from the local project it is told about', async () => {
    getSubagentsForAutocomplete.mockResolvedValue([]);
    render(FileAutocomplete, { ...props, projectId: 'pv2-shared', profileId: 'agent', inputValue: '@Subagents/' });
    await waitFor(() => expect(getSubagentsForAutocomplete).toHaveBeenCalled());
    expect(getSubagentsForAutocomplete.mock.calls[0][1]).toBeUndefined();
});

const pickNote = async (extra: Record<string, unknown>) => {
    getNotesAutocomplete.mockResolvedValue([
        { ...note('Pelican note'), id: 'note-0123456789ab', absolute_path: '/viewer/data/notes/test.md' },
    ]);
    const { component } = render(FileAutocomplete, { ...props, inputValue: '@Notes/remote', ...extra });
    await screen.findByText('Pelican note');
    expect(component.handleKeyDown(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true }))).toBe(true);
};

it('hands over a picked note with its id as well as this worker\'s file path (#1364)', async () => {
    // `absolute_path` is where the file sits on the worker you view from. The
    // composer keeps both and sends `@Notes/<id>` to a chat on another worker.
    await pickNote({});
    expect(props.onSelect).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
        type: 'note', path: '/viewer/data/notes/test.md', note_id: 'note-0123456789ab',
    }));
});
