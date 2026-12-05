import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import EmptyListHarness from '../../layout/view/test-fixtures/EmptyListHarness.svelte';

beforeEach(() => {
	vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
	vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('shared list and detail empty states', () => {
	it('retains the separate Clear search recovery path', async () => {
		render(EmptyListHarness, { filtered: true });
		expect(screen.getByText('No matching items')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Clear search' }));
		expect(screen.getByText('No items yet')).toBeTruthy();
	});
});
