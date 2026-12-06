import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ListDivider from './ListDivider.svelte';
import {
	readListWidth,
	LIST_WIDTH_DEFAULT,
	LIST_WIDTH_STORAGE_KEY
} from '$lib/settings/list-width';

beforeEach(() => localStorage.clear());
afterEach(() => {
	cleanup();
	vi.restoreAllMocks();
});

function setup(width = 384, containerWidth = 1200) {
	const onchange = vi.fn();
	render(ListDivider, { width, containerWidth, onchange });
	const sep = screen.getByRole('separator', { name: 'Resize list' });
	const now = () => Number(sep.getAttribute('aria-valuenow'));
	return { sep, now, onchange };
}

describe('list width helpers', () => {
	it('survives blocked storage', () => {
		vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
			throw new Error('blocked');
		});
		expect(readListWidth()).toBe(LIST_WIDTH_DEFAULT);
	});
});

describe('ListDivider', () => {
	it('moves 16px per arrow, 64px with Shift, and jumps with Home and End', async () => {
		const { sep, now, onchange } = setup();
		await fireEvent.keyDown(sep, { key: 'ArrowRight' });
		expect(now()).toBe(400);
		await fireEvent.keyDown(sep, { key: 'ArrowLeft', shiftKey: true });
		expect(now()).toBe(336);
		await fireEvent.keyDown(sep, { key: 'Home' });
		expect(now()).toBe(300);
		await fireEvent.keyDown(sep, { key: 'End' });
		expect(now()).toBe(760);
		expect(onchange).toHaveBeenLastCalledWith(760);
		expect(localStorage.getItem(LIST_WIDTH_STORAGE_KEY)).toBe('760');
	});

	it('follows a pointer drag, clamped, and saves when it ends', async () => {
		const { sep, now } = setup();
		await fireEvent.pointerDown(sep, { button: 0, pointerId: 1, clientX: 384 });
		await fireEvent.pointerMove(sep, { pointerId: 1, clientX: 520 });
		expect(now()).toBe(520);
		expect(localStorage.getItem(LIST_WIDTH_STORAGE_KEY)).toBeNull();
		await fireEvent.pointerMove(sep, { pointerId: 1, clientX: 5000 });
		expect(now()).toBe(760);
		await fireEvent.pointerUp(sep, { pointerId: 1, clientX: 5000 });
		expect(localStorage.getItem(LIST_WIDTH_STORAGE_KEY)).toBe('760');
		await fireEvent.pointerMove(sep, { pointerId: 1, clientX: 400 });
		expect(now()).toBe(760);
	});
});
