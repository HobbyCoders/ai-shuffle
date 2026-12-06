import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import DirectoryBrowser from './DirectoryBrowser.svelte';

const entry = (name: string, path: string, has_children = false) => ({
	name, path, has_children, is_dir: true
});
const response = (path: string, entries: ReturnType<typeof entry>[]) => ({
	path, parent: null, entries, is_local_mode: false
});

afterEach(cleanup); // 501 jsdom rows and three page clicks: 3-4 s locally, past vitest's 5 s default on CI runners (#1868).

it('shows a failed folder load with a retry instead of an empty folder', async () => {
	let fail = true;
	const browse = vi.fn(async (path = '') => {
		if (!path) return response('', [entry('root', '/root', true)]);
		if (fail) throw Object.assign(Error('boom'), { detail: 'Permission denied' });
		return response(path, [entry('child', '/root/child')]);
	});
	render(DirectoryBrowser, { browse, onSelect: vi.fn() });
	const expander = await screen.findByRole('button', { name: 'Show folders in root' });
	await fireEvent.click(expander);
	const alert = await screen.findByRole('alert');
	expect(alert.textContent).toContain("Couldn't open root: Permission denied");
	expect(expander.getAttribute('aria-expanded')).toBe('false');

	fail = false;
	const retry = screen.getByRole('button', { name: 'Retry opening root' });
	retry.focus();
	await fireEvent.click(retry);
	await screen.findByText('child');
	expect(screen.queryByRole('alert')).toBeNull();
	expect(expander.getAttribute('aria-expanded')).toBe('true');
	// Retry leaves with the error; keyboard focus lands on the folder's expander.
	expect(document.activeElement).toBe(expander);
});
