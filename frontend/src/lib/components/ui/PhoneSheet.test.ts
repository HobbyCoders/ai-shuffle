import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { createRawSnippet, tick } from 'svelte';
import { describe, expect, it, vi } from 'vitest';
import PhoneSheet from './PhoneSheet.svelte';
import MoreSheet from './test-fixtures/MoreSheet.svelte';

const children = createRawSnippet(() => ({ render: () => '<button type="button">First row</button>' }));

function sheet(props: Record<string, unknown> = {}) {
	const onClose = vi.fn();
	const view = render(PhoneSheet, { open: true, title: 'Chat actions', marker: 'testSheet', onClose, children, ...props });
	return { onClose, ...view };
}

/** A finger at `y`, `at` milliseconds into the pull. */
const touch = (type: string, y: number, at: number, target: Element) => {
	const point = { identifier: 1, clientX: 100, clientY: y, target };
	const event = new Event(type, { bubbles: true, cancelable: true });
	Object.defineProperty(event, 'timeStamp', { value: at });
	Object.assign(event, { touches: type === 'touchend' ? [] : [point], changedTouches: [point] });
	target.dispatchEvent(event);
};

describe('PhoneSheet', () => {
	it('is a named dialog on <body> with a Close button, and leaves the page when closed', async () => {
		const { onClose, rerender } = sheet({ subtitle: 'Dev sandbox' });
		const dialog = screen.getByRole('dialog', { name: 'Chat actions' });
		expect(dialog.closest('.phone-sheet-layer')?.parentElement).toBe(document.body);
		expect(screen.getByText('Dev sandbox')).toBeTruthy();
		await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
		expect(onClose).toHaveBeenCalledTimes(1);
		await rerender({ open: false });
		await waitFor(() => expect(document.querySelector('.phone-sheet')).toBeNull());
	});

	it('closes on Escape once, and goes back a page first when it is on one', async () => {
		const onBack = vi.fn();
		const { onClose, rerender } = sheet({ onBack });
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(onBack).toHaveBeenCalledTimes(1);
		expect(onClose).not.toHaveBeenCalled();
		await rerender({ onBack: undefined });
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(onClose).toHaveBeenCalledTimes(1);
	});

	it('leaves Escape to a dialog opened over it', async () => {
		const { onClose } = sheet();
		const over = document.createElement('div');
		over.setAttribute('aria-modal', 'true');
		over.innerHTML = '<button type="button">Confirm</button>';
		document.body.append(over);
		over.querySelector('button')!.focus();
		await fireEvent.keyDown(window, { key: 'Escape' });
		expect(onClose).not.toHaveBeenCalled();
		over.remove();
	});

	it('closes on a long pull of its handle and springs back from a short one', () => {
		const { onClose } = sheet();
		const head = document.querySelector('.phone-sheet-head')!;
		touch('touchstart', 100, 1000, head);
		touch('touchmove', 130, 1300, head);
		touch('touchend', 130, 1310, head);
		expect(onClose).not.toHaveBeenCalled();
		touch('touchstart', 100, 2000, head);
		touch('touchmove', 150, 2300, head);
		touch('touchmove', 260, 2900, head);
		touch('touchend', 260, 2910, head);
		expect(onClose).toHaveBeenCalledTimes(1);
	});

	it('swipes up to More and down to Less, and only the handle closes it', async () => {
		const onClose = vi.fn();
		render(MoreSheet, { onClose });
		const pull = (target: Element, dy: number, at: number) => {
			touch('touchstart', 400, at, target);
			for (const step of [0.2, 0.6, 1]) touch('touchmove', 400 + dy * step, at + 200 * step, target);
			touch('touchend', 400 + dy, at + 210, target);
			return tick();
		};
		const row = () => screen.getByRole('button', { name: 'First' });
		const head = document.querySelector('.phone-sheet-head')!;

		await pull(row(), 200, 1000);
		expect(onClose).not.toHaveBeenCalled();
		await pull(row(), -80, 2000);
		expect(screen.getByRole('button', { name: 'Less' })).toBeTruthy();
		expect(screen.getByRole('button', { name: 'Hidden' })).toBeTruthy();
		await pull(row(), 200, 3000);
		expect(screen.queryByRole('button', { name: 'Hidden' })).toBeNull();
		expect(onClose).not.toHaveBeenCalled();
		// The handle opens More too, and closes the sheet from either state.
		await pull(head, -80, 4000);
		expect(screen.getByRole('button', { name: 'Hidden' })).toBeTruthy();
		await pull(head, 200, 5000);
		expect(onClose).toHaveBeenCalledTimes(1);
	});
});
