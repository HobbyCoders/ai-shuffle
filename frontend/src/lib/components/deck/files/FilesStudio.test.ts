/**
 * Files studio: listing states, folder navigation (click + keyboard), new
 * folder / rename / delete / bulk delete / upload requests, and keeping what the
 * user typed when the worker refuses.
 *
 * `fetch` is a small router over the /workspace endpoints, so the real `files`
 * store drives the component.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { files, type FileItem } from '$lib/stores/files.svelte';
import FilesStudio from './FilesStudio.svelte';
import { platform } from '$lib/stores/platform.svelte';

// No router: closing a file is the in-page step back.
vi.mock('$app/navigation', () => ({ pushState: () => { throw new Error('No router in this component test'); } }));

function item(name: string, type: 'file' | 'directory' = 'file', dir = ''): FileItem {
	return {
		name, type, size: 2048, sizeFormatted: '2 KB', path: dir ? `${dir}/${name}` : name,
		extension: type === 'file' ? name.split('.').pop() ?? '' : '',
		modifiedAt: new Date(Date.now() - 5 * 60_000).toISOString(), createdAt: '2026-01-01T00:00:00Z'
	} as FileItem;
}
const json = (body: unknown, status = 200) =>
	new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

type Call = { url: URL; method: string; body?: BodyInit | null };
let calls: Call[];
let listing: Record<string, FileItem[]>;
let fail: Partial<Record<string, string>>;

beforeEach(() => {
	// ViewPanel and the shared detail header observe responsive media and size.
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
	files.reset();
	calls = [];
	fail = {};
	listing = { '': [item('docs', 'directory'), item('notes.md')], docs: [item('guide.md', 'file', 'docs')] };
	vi.stubGlobal('fetch', vi.fn(async (input: string, init: RequestInit = {}) => {
		const url = new URL(input, 'http://localhost');
		const method = init.method ?? 'GET';
		calls.push({ url, method, body: init.body });
		const key = `${method} ${url.pathname.replace(/^.*\/workspace/, '')}`;
		if (fail[key]) return json({ detail: fail[key] }, 409);
		if (key === 'GET /files') return json({ files: listing[url.searchParams.get('path') ?? ''] ?? [] });
		return json({ ok: true });
	}));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const sent = (method: string, path: string) => calls.filter((c) => c.method === method && c.url.pathname.endsWith(path));
const list = () => screen.getByRole('region', { name: 'File list' });

describe('FilesStudio local terminal actions', () => {
	it.each([
		['Open terminal here', ''],
		['Open terminal in docs', 'docs'],
		['Open terminal in parent folder of notes.md', ''],
	])('sends the Files path from %s and displays a refusal without opening a shell', async (label, path) => {
		const original = globalThis.fetch;
		vi.stubGlobal('fetch', vi.fn(async (input: string, init: RequestInit = {}) => {
			if (String(input).endsWith('/terminals/from-files')) {
				calls.push({ url: new URL(input, 'http://localhost'), method: init.method ?? 'GET', body: init.body });
				return json({ detail: 'Only the owner can use terminals.' }, 403);
			}
			return original(input, init);
		}));
		await mount();
		await fireEvent.click(screen.getByRole('button', { name: label }));
		expect(await screen.findByRole('complementary', { name: 'Terminal on this worker' })).toBeTruthy();
		expect(await screen.findByText('Only the owner can use terminals.')).toBeTruthy();
		const posts = sent('POST', '/terminals/from-files');
		expect(posts).toHaveLength(1);
		expect(JSON.parse(String(posts[0].body))).toEqual({ path });
		await fireEvent.click(screen.getByRole('button', { name: 'Hide terminal panel' }));
		expect(screen.queryByRole('complementary', { name: 'Terminal on this worker' })).toBeNull();
	});

	it('uses the current folder for a nested file, rather than the filename', async () => {
		const original = globalThis.fetch;
		vi.stubGlobal('fetch', vi.fn(async (input: string, init: RequestInit = {}) => {
			if (String(input).endsWith('/terminals/from-files')) {
				calls.push({ url: new URL(input, 'http://localhost'), method: init.method ?? 'GET', body: init.body });
				return json({ detail: 'Folder is unavailable.' }, 400);
			}
			return original(input, init);
		}));
		await mount();
		await fireEvent.click(within(list()).getByText('docs'));
		await fireEvent.click(await screen.findByRole('button', { name: 'Open terminal in parent folder of guide.md' }));
		expect(await screen.findByText('Folder is unavailable.')).toBeTruthy();
		expect(JSON.parse(String(sent('POST', '/terminals/from-files')[0].body))).toEqual({ path: 'docs' });
	});
});

async function mount() {
	render(FilesStudio);
	await within(list()).findByText('notes.md');
}

describe('FilesStudio listing', () => {
	it('isolates selection clicks from folder navigation and shows the mixed state', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select docs' }));
		expect(screen.getByRole('checkbox', { name: 'Select all' }).getAttribute('aria-checked')).toBe('mixed');
		expect(within(list()).getByText('notes.md')).toBeTruthy();
		expect(screen.getByText('1 selected')).toBeTruthy();
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select all' }));
		expect(screen.getByText('2 selected')).toBeTruthy();
	});

	it('leaves a row being deleted out of Select all, and still counts the rest as all', async () => {
		await mount();
		const original = globalThis.fetch;
		vi.stubGlobal('fetch', vi.fn((input: string, init: RequestInit = {}) =>
			init.method === 'DELETE' ? new Promise(() => {}) : original(input, init)));
		const all = () => screen.getByRole('checkbox', { name: 'Select all' });
		void files.delete('docs');
		await fireEvent.click(all());
		expect([...files.current.selectedFiles]).toEqual(['notes.md']);
		expect(all().getAttribute('aria-checked')).toBe('true');
		await fireEvent.click(all());
		expect(files.current.selectedFiles.size).toBe(0);

		// Everything is going: there is nothing to pick, and nothing is "all picked".
		void files.delete('notes.md');
		await waitFor(() => expect(all().hasAttribute('disabled')).toBe(true));
		expect(all().getAttribute('aria-checked')).toBe('false');
	});

	it('opens a folder by click and by keyboard, and goes back via the breadcrumb', async () => {
		await mount();
		expect(within(list()).getByText('2 KB')).toBeTruthy();
		expect(within(list()).getAllByText('5m ago')).toHaveLength(2);
		const row = within(list()).getByText('docs').closest('[role="button"]') as HTMLElement;
		await fireEvent.keyDown(row, { key: 'Enter' });
		expect(await within(list()).findByText('guide.md')).toBeTruthy();
		expect(sent('GET', '/workspace/files').some((c) => c.url.searchParams.get('path') === 'docs')).toBe(true);

		const crumbs = screen.getByRole('navigation', { name: 'Breadcrumb' });
		await fireEvent.click(within(crumbs).getAllByRole('button')[0]);
		expect(await within(list()).findByText('notes.md')).toBeTruthy();

		// A file row opens a safe preview on Enter, without navigating away.
		const fileRow = within(list()).getByText('notes.md').closest('[role="button"]') as HTMLElement;
		const before = sent('GET', '/workspace/files').length;
		await fireEvent.keyDown(fileRow, { key: 'Enter' });
		expect(screen.getByRole('region', { name: 'Preview of notes.md' })).toBeTruthy();
		expect(sent('GET', '/workspace/files')).toHaveLength(before);

		// The file has the page; closing it brings back the folder, at its row.
		expect(screen.getByRole('heading', { level: 2, name: 'notes.md' })).toBeTruthy();
		expect(screen.queryByRole('region', { name: 'File list' })).toBeNull();
		await new Promise((done) => setTimeout(done));
		await fireEvent.click(screen.getByRole('button', { name: 'Close preview' }));
		await waitFor(() => expect(document.activeElement?.getAttribute('data-file')).toBe('notes.md'));
	});
});

describe('FilesStudio folder tree', () => {
	const tree = () => screen.getByRole('region', { name: /^Folders on/ });
	const node = (name: string) => within(tree()).findByText(name);
	const askedToDelete = () => sent('DELETE', '/workspace/files').map((c) => c.url.searchParams.get('path')).sort();

	beforeEach(() => {
		listing = {
			'': ['a', 'b', 'c', 'd'].map((name) => item(name, 'directory')),
			b: [item('inner', 'directory', 'b')]
		};
	});

	it('keeps opened folders open, without reloading the tree, when a folder is picked', async () => {
		render(FilesStudio);
		await node('b');
		await fireEvent.click(within(tree()).getAllByRole('button', { name: 'Expand' })[1]);
		await node('inner');
		const asked = sent('GET', '/workspace/files').length;
		await fireEvent.click(await node('a'), { ctrlKey: true });
		expect(within(tree()).getByText('inner')).toBeTruthy();
		expect(sent('GET', '/workspace/files')).toHaveLength(asked);
	});

	it('picks a range with Shift and deletes it after confirmation', async () => {
		render(FilesStudio);
		await fireEvent.click(await node('a'), { ctrlKey: true });
		await fireEvent.click(await node('c'), { shiftKey: true });
		expect(screen.getByText('3 selected')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Delete selected' }));
		await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(askedToDelete()).toEqual(['a', 'b', 'c']));
	});

	it('says what is being deleted until the list has been read again', async () => {
		const original = globalThis.fetch;
		const answers: (() => void)[] = [];
		vi.stubGlobal('fetch', vi.fn(async (input: string, init: RequestInit = {}) => {
			if (init.method === 'DELETE') await new Promise<void>((done) => answers.push(done));
			return original(input, init);
		}));
		render(FilesStudio);
		await fireEvent.click(await node('a'), { ctrlKey: true });
		await fireEvent.click(await node('b'), { shiftKey: true });
		await fireEvent.click(screen.getByRole('button', { name: 'Delete selected' }));
		await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
		expect(await screen.findByText('Deleting 1 of 2: a')).toBeTruthy();
		// Neither can be opened or picked again meanwhile, and the rest can.
		expect(screen.queryByText(/ selected$/)).toBeNull();
		const row = (name: string) => within(tree()).getByText(name).closest('.ftn-row')!;
		expect(['a', 'b', 'c'].map((name) => row(name).classList.contains('going'))).toEqual([true, true, false]);
		answers.shift()!();
		expect(await screen.findByText('Deleting 2 of 2: b')).toBeTruthy();
		answers.shift()!();
		await waitFor(() => expect(screen.queryByText(/^Deleting|^Finishing/)).toBeNull());
	});

	it('deletes a picked folder once with what is inside it, and leaves the deleted folder', async () => {
		render(FilesStudio);
		await fireEvent.click(await node('b'));
		await fireEvent.click(await node('inner'), { ctrlKey: true });
		await fireEvent.click(await node('b'), { ctrlKey: true });
		await fireEvent.click(screen.getByRole('button', { name: 'Delete selected' }));
		await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(within(tree()).getByRole('button', { name: 'Workspace' }).classList.contains('on')).toBe(true));
		expect(askedToDelete()).toEqual(['b']);
	});

	it('forgets the last pick when another folder opens or the selection is cleared', async () => {
		render(FilesStudio);
		await fireEvent.click(await node('a'), { ctrlKey: true });
		await fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
		await fireEvent.click(await node('c'), { shiftKey: true });
		expect(screen.getByText('1 selected')).toBeTruthy();
		await fireEvent.click(await node('d'));
		await fireEvent.click(await node('b'), { shiftKey: true });
		expect(screen.getByText('1 selected')).toBeTruthy();
	});

	it('forgets the last pick when the table\'s Select all clears the selection', async () => {
		render(FilesStudio);
		await fireEvent.click(await node('a'), { ctrlKey: true });
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select all' }));
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select all' }));
		expect(screen.queryByText(/ selected$/)).toBeNull();
		await fireEvent.click(await node('c'), { shiftKey: true });
		expect(screen.getByText('1 selected')).toBeTruthy();
		// Nor after the table picked something in between.
		await fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
		await fireEvent.click(await node('a'), { ctrlKey: true });
		await fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select d' }));
		await fireEvent.click(await node('c'), { shiftKey: true });
		expect(screen.getByText('2 selected')).toBeTruthy();
	});

	it('Try again brings the folders back as well as the list', async () => {
		fail['GET /files'] = 'offline';
		render(FilesStudio);
		const again = await screen.findByRole('button', { name: 'Try again' });
		fail = {};
		await fireEvent.click(again);
		expect(await node('a')).toBeTruthy();
	});

	it('on a phone says in the folder list which folder could not be deleted', async () => {
		platform.set('mobile');
		try {
			render(FilesStudio);
			await fireEvent.pointerDown(await node('a'), { pointerType: 'touch' });
			await screen.findByRole('region', { name: 'Selected folders' });
			fail['DELETE /files'] = 'folder is busy';
			await fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
			await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
			// Beside the scrolling list, so it shows wherever the list is scrolled to.
			const shown = await screen.findAllByText('Could not delete a: folder is busy');
			expect(shown.some((el) => el.closest('.panel-footer'))).toBe(true);
			expect(shown.some((el) => tree().contains(el))).toBe(false);
		} finally {
			platform.set('desktop');
		}
	});

	it('on a phone holding a folder turns taps into picks until it is cleared', async () => {
		platform.set('mobile');
		try {
			render(FilesStudio);
			// The shell's top bar draws the Select button; a hold starts it here.
			await fireEvent.pointerDown(await node('a'), { pointerType: 'touch' });
			await screen.findByRole('region', { name: 'Selected folders' });
			await fireEvent.click(await node('a'));
			await fireEvent.click(await node('b'));
			const picked = screen.getByRole('region', { name: 'Selected folders' });
			expect(within(picked).getByText('2 selected')).toBeTruthy();
			expect(sent('GET', '/workspace/files').some((c) => c.url.searchParams.get('path') === 'a')).toBe(false);
			await fireEvent.click(within(picked).getByRole('button', { name: 'Clear' }));
			expect(screen.queryByRole('region', { name: 'Selected folders' })).toBeNull();
		} finally {
			platform.set('desktop');
		}
	});
});

describe('FilesStudio operations', () => {
	it('creates a folder in the current path from Enter, once', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('button', { name: 'New folder' }));
		const input = screen.getByPlaceholderText('Folder name');
		expect((screen.getByRole('button', { name: 'Create' }) as HTMLButtonElement).disabled).toBe(true);
		await fireEvent.input(input, { target: { value: ' reports ' } });
		await fireEvent.submit(input.closest('form')!);
		await fireEvent.submit(input.closest('form')!);
		await waitFor(() => expect(screen.queryByPlaceholderText('Folder name')).toBeNull());
		const posts = sent('POST', '/workspace/files/folder');
		expect(posts).toHaveLength(1);
		expect(posts[0].url.searchParams.get('path')).toBe('');
		expect(JSON.parse(String(posts[0].body))).toEqual({ name: 'reports' });
	});

	it('renames with the new name and skips an unchanged name', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('button', { name: 'Rename notes.md' }));
		const input = screen.getByRole('textbox', { name: 'New name for notes.md' });
		await fireEvent.submit(input.closest('form')!);
		expect(sent('PUT', '/workspace/files/rename')).toHaveLength(0);

		await fireEvent.click(screen.getByRole('button', { name: 'Rename notes.md' }));
		await fireEvent.input(screen.getByRole('textbox', { name: 'New name for notes.md' }), { target: { value: 'todo.md' } });
		await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
		await waitFor(() => expect(sent('PUT', '/workspace/files/rename')).toHaveLength(1));
		const put = sent('PUT', '/workspace/files/rename')[0];
		expect(put.url.searchParams.get('path')).toBe('notes.md');
		expect(JSON.parse(String(put.body))).toEqual({ new_name: 'todo.md' });
	});

	it('asks before deleting and deletes only on confirm', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('button', { name: 'Delete docs' }));
		expect(screen.getByText('Delete "docs"? This cannot be undone.')).toBeTruthy();
		expect(screen.getByText('Delete folder')).toBeTruthy();
		await fireEvent.click(within(screen.getByRole('dialog')).getAllByRole('button', { name: 'Cancel' })[0]);
		expect(screen.queryByRole('dialog')).toBeNull();
		expect(sent('DELETE', '/workspace/files')).toHaveLength(0);

		await fireEvent.click(screen.getByRole('button', { name: 'Delete notes.md' }));
		await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(sent('DELETE', '/workspace/files')).toHaveLength(1));
		expect(sent('DELETE', '/workspace/files')[0].url.searchParams.get('path')).toBe('notes.md');
	});

	it('bulk-deletes the selected items after confirmation', async () => {
		await mount();
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select all' }));
		expect(screen.getByText('2 selected')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Delete selected' }));
		expect(screen.getByText('Delete 2 selected items? This cannot be undone.')).toBeTruthy();
		await fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete' }));
		await waitFor(() => expect(sent('DELETE', '/workspace/files')).toHaveLength(2));
		expect(sent('DELETE', '/workspace/files').map((c) => c.url.searchParams.get('path')).sort()).toEqual(['docs', 'notes.md']);
		await waitFor(() => expect(screen.queryByText(/selected$/)).toBeNull());
	});

	it('uploads dropped files into the current folder', async () => {
		await mount();
		const file = new File(['hi'], 'hello.txt', { type: 'text/plain' });
		await fireEvent.dragOver(list(), { dataTransfer: { files: [file] } });
		expect(screen.getByText('Drop files to upload')).toBeTruthy();
		await fireEvent.drop(list(), { dataTransfer: { files: [file] } });
		await waitFor(() => expect(sent('POST', '/workspace/upload')).toHaveLength(1));
		const body = sent('POST', '/workspace/upload')[0].body as FormData;
		expect((body.get('file') as File).name).toBe('hello.txt');
		expect(body.get('path')).toBe('');
		expect(screen.queryByText('Drop files to upload')).toBeNull();
	});
});

describe('FilesStudio native phone app', () => {
	afterEach(() => platform.set('desktop'));

	it('keeps Upload and New folder in landscape, where the phone header hides desktop actions', async () => {
		// matchMedia(max-width: 600px) stays false: a phone turned sideways.
		platform.set('mobile');
		render(FilesStudio);
		// The phone stacks the folder list first; open the workspace folder.
		await fireEvent.click(await screen.findByRole('button', { name: 'Workspace' }));
		expect((await screen.findAllByRole('button', { name: /New folder/ })).length).toBeGreaterThan(0);
		expect(screen.getAllByRole('button', { name: /Upload/ }).length).toBeGreaterThan(0);
	});
});
