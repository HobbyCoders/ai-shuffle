/**
 * GitProgressPopover is where a Git panel action reports back. A stopped pull
 * must name its conflicting files, keep its follow-up buttons usable (or say
 * why not), and stay until Dismiss. A pinned success needs Dismiss too.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { gitOperations } from '$lib/stores/gitOperations.svelte';
import GitProgressPopover from './GitProgressPopover.svelte';

beforeEach(() => { gitOperations.clear(); });
afterEach(() => { cleanup(); gitOperations.clear(); vi.useRealTimers(); });

describe('GitProgressPopover outcomes', () => {
	it('shows a stopped pull with its conflicting files and a working "Resolve with agent"', async () => {
		const resolve = vi.fn();
		render(GitProgressPopover);
		gitOperations.begin('Pull', [{ id: 'pull', label: 'Pull from upstream' }]);
		gitOperations.setStep('pull', 'running');
		gitOperations.fail('Pull from origin/main was stopped due to conflicts in README.md, app/x.cs. Nothing was changed.', {
			stepId: 'pull',
			files: { label: 'Conflicting files', paths: ['README.md', 'app/x.cs'] },
			actions: [{ id: 'resolve-agent', label: 'Resolve with agent', primary: true, onClick: resolve }]
		});

		const status = await screen.findByRole('status');
		expect(status.textContent).toContain('Nothing was changed.');
		const list = screen.getByRole('list', { name: 'Conflicting files' });
		expect(list.textContent).toContain('README.md');
		expect(list.textContent).toContain('app/x.cs');
		const button = screen.getByRole('button', { name: 'Resolve with agent' });
		expect((button as HTMLButtonElement).disabled).toBe(false);
		await fireEvent.click(button);
		expect(resolve).toHaveBeenCalledTimes(1);
		// The outcome stays until the user dismisses it.
		expect(screen.getByRole('button', { name: 'Dismiss' })).toBeTruthy();
	});

	it('lets a refusal take the "Sending…" line rather than adding one (#1465)', async () => {
		render(GitProgressPopover);
		gitOperations.report('Pull', 'Pull stopped on conflicts.', {
			actions: [{ id: 'resolve-agent', label: 'Resolve with agent', onClick: vi.fn(), disabledReason: 'Sending…' }]
		});
		const button = await screen.findByRole('button', { name: 'Resolve with agent' });
		const drawnLines = () => [...document.querySelectorAll('.gp-note, .gp-why')].filter((line) => !line.classList.contains('gp-covered'));
		expect(drawnLines().map((line) => line.textContent)).toEqual(['Resolve with agent: Sending…']);

		gitOperations.setAction('resolve-agent', { disabledReason: 'Available when the current reply finishes.', note: "The message wasn't sent. Try again." });
		await vi.waitFor(() => expect(drawnLines().map((line) => line.textContent)).toEqual(["Resolve with agent: The message wasn't sent. Try again."]));
		// The reason is still what the disabled button is described by.
		expect((button as HTMLButtonElement).disabled).toBe(true);
		expect(document.getElementById(button.getAttribute('aria-describedby')!)?.textContent).toContain('Available when the current reply finishes.');
	});
});
