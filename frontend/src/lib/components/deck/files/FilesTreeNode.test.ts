/**
 * Behavior tests for FilesTreeNode — the recursive folder tree used by the
 * Files page sidebar.
 *
 * What matters here is the refresh contract:
 *  - a node lazily fetches its child directories once and caches them
 *  - bumping the `treeVersion` prop drops the cache and refetches, so expanded
 *    nodes never keep showing folders that were renamed or deleted elsewhere
 *  - a collapsed node with cached children refetches on next expand
 *
 * fetch is mocked at the global level; the component calls
 * `/api/v1/workspace/files?path=...` directly.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/svelte';
import FilesTreeNode from './FilesTreeNode.svelte';

const fetchMock = vi.fn();

function jsonResponse(files: Array<{ name: string; type: string; path: string }>) {
	return {
		ok: true,
		json: async () => ({ files })
	};
}

beforeEach(() => {
	vi.stubGlobal('fetch', fetchMock);
	fetchMock.mockReset();
});

afterEach(() => {
	cleanup();
	vi.unstubAllGlobals();
});

function dirs(paths: string[]) {
	return jsonResponse(
		paths.map((p) => ({
			name: p.split('/').pop() ?? p,
			type: 'directory',
			path: p
		}))
	);
}

describe('FilesTreeNode', () => {
	it('fetches child directories when expanded', async () => {
		fetchMock.mockResolvedValue(dirs(['alpha/one', 'alpha/two']));
		render(FilesTreeNode, {
			props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate: vi.fn() }
		});
		await fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
		await waitFor(() => expect(screen.getByText('one')).toBeTruthy());
		expect(screen.getByText('two')).toBeTruthy();
		expect(fetchMock).toHaveBeenCalledTimes(1);
	});

	it('caches children: collapsing and re-expanding does not refetch', async () => {
		fetchMock.mockResolvedValue(dirs(['alpha/one']));
		render(FilesTreeNode, {
			props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate: vi.fn() }
		});
		await fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
		await waitFor(() => expect(screen.getByText('one')).toBeTruthy());
		await fireEvent.click(screen.getByRole('button', { name: 'Collapse' }));
		await fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
		await waitFor(() => expect(screen.getByText('one')).toBeTruthy());
		expect(fetchMock).toHaveBeenCalledTimes(1);
	});

	it('refetches when treeVersion bumps, dropping stale children', async () => {
		fetchMock.mockResolvedValueOnce(dirs(['alpha/one', 'alpha/old']));
		const { rerender } = render(FilesTreeNode, {
			props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate: vi.fn(), treeVersion: 0 }
		});
		await fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
		await waitFor(() => expect(screen.getByText('old')).toBeTruthy());

		// Simulate a rename/delete elsewhere: the parent bumps treeVersion and
		// the API now reports a different set of child directories.
		fetchMock.mockResolvedValueOnce(dirs(['alpha/one', 'alpha/new']));
		await rerender({
			name: 'alpha',
			path: 'alpha',
			depth: 0,
			currentPath: '',
			showHidden: false,
			onNavigate: vi.fn(),
			treeVersion: 1
		});
		await waitFor(() => expect(screen.getByText('new')).toBeTruthy());
		expect(screen.queryByText('old')).toBeNull();
		expect(fetchMock).toHaveBeenCalledTimes(2);
	});

	it('passes treeVersion down to child nodes so they refresh too', async () => {
		fetchMock.mockImplementation(async (url: string) => {
			// URLSearchParams encodes '/' as %2F — parse, don't substring-match.
			const p = new URL(url, 'http://localhost').searchParams.get('path');
			if (p === 'alpha') return dirs(['alpha/beta']);
			return dirs(['alpha/beta/gamma']);
		});
		const { rerender } = render(FilesTreeNode, {
			props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate: vi.fn(), treeVersion: 0 }
		});
		// Expand alpha, then expand beta (its caret is the second one rendered).
		await fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
		await waitFor(() => expect(screen.getByText('beta')).toBeTruthy());
		const carets = document.querySelectorAll('.ftn-caret');
		await fireEvent.click(carets[1]);
		await waitFor(() => expect(screen.getByText('gamma')).toBeTruthy());

		// Bump the version: alpha refetches, and beta — which receives the same
		// version prop — refetches too. Neither node may keep a stale subtree.
		await rerender({
			name: 'alpha',
			path: 'alpha',
			depth: 0,
			currentPath: '',
			showHidden: false,
			onNavigate: vi.fn(),
			treeVersion: 1
		});
		await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(4));
		expect(screen.getByText('gamma')).toBeTruthy();
	});

	it('closes a folder the page is in, and stays closed until the page moves', async () => {
		fetchMock.mockResolvedValue(dirs(['alpha/one', 'alpha/two']));
		const props = { name: 'alpha', path: 'alpha', depth: 0, currentPath: 'alpha', showHidden: false, onNavigate: vi.fn() };
		const { rerender } = render(FilesTreeNode, { props });
		await waitFor(() => expect(screen.getByText('one')).toBeTruthy());

		await fireEvent.click(screen.getByRole('button', { name: 'Collapse' }));
		expect(screen.queryByText('one')).toBeNull();
		expect(screen.getByRole('button', { name: 'Expand' })).toBeTruthy();

		await rerender({ ...props, currentPath: 'alpha/one' });
		await waitFor(() => expect(screen.getByText('one')).toBeTruthy());
	});

	it('picks with the box, Ctrl and Shift, and opens on a plain click', async () => {
		const onNavigate = vi.fn();
		const onPick = vi.fn();
		fetchMock.mockResolvedValue(dirs([]));
		render(FilesTreeNode, { props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate, onPick } });
		await fireEvent.click(screen.getByRole('checkbox', { name: 'Select folder alpha' }));
		await fireEvent.click(screen.getByText('alpha'), { ctrlKey: true });
		await fireEvent.click(screen.getByText('alpha'), { shiftKey: true });
		expect(onPick.mock.calls).toEqual([['alpha', false], ['alpha', false], ['alpha', true]]);
		expect(onNavigate).not.toHaveBeenCalled();
		await fireEvent.click(screen.getByText('alpha'));
		expect(onNavigate).toHaveBeenCalledWith('alpha');
	});

	it('picks from the keyboard with Ctrl or Shift and Space', async () => {
		const onNavigate = vi.fn();
		const onPick = vi.fn();
		render(FilesTreeNode, { props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate, onPick } });
		const row = screen.getByTitle('alpha');
		await fireEvent.keyDown(row, { key: ' ', ctrlKey: true });
		await fireEvent.keyDown(row, { key: ' ', shiftKey: true });
		expect(onPick.mock.calls).toEqual([['alpha', false], ['alpha', true]]);
		expect(onNavigate).not.toHaveBeenCalled();
	});

	it('on a phone a short tap, on the caret or the row, picks nothing later', async () => {
		vi.useFakeTimers();
		try {
			fetchMock.mockResolvedValue(dirs([]));
			const onPick = vi.fn();
			render(FilesTreeNode, { props: { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate: vi.fn(), onPick, touch: true } });
			for (const target of [screen.getByRole('button', { name: 'Expand' }), screen.getByTitle('alpha')]) {
				await fireEvent.pointerDown(target, { pointerType: 'touch' });
				await fireEvent.pointerUp(target, { pointerType: 'touch' });
				await fireEvent.click(target);
				vi.advanceTimersByTime(1000);
			}
			expect(onPick).not.toHaveBeenCalled();
		} finally {
			vi.useRealTimers();
		}
	});

	it('on a phone a hold picks without opening, and a tap picks while selecting', async () => {
		vi.useFakeTimers();
		try {
			const onNavigate = vi.fn();
			const onPick = vi.fn();
			const props = { name: 'alpha', path: 'alpha', depth: 0, currentPath: '', showHidden: false, onNavigate, onPick, touch: true, selecting: false };
			const { rerender } = render(FilesTreeNode, { props });
			const row = screen.getByTitle('alpha');
			await fireEvent.pointerDown(row, { pointerType: 'touch' });
			vi.advanceTimersByTime(500);
			await fireEvent.click(row);
			expect(onPick).toHaveBeenCalledTimes(1);
			await rerender({ ...props, selecting: true });
			await fireEvent.click(row);
			expect(onPick).toHaveBeenCalledTimes(2);
			expect(onNavigate).not.toHaveBeenCalled();
		} finally {
			vi.useRealTimers();
		}
	});
});
