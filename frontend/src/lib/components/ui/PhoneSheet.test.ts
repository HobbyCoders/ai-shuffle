import { fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { createRawSnippet } from 'svelte';
import { describe, expect, it, vi } from 'vitest';
import PhoneSheet from './PhoneSheet.svelte';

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

	it('closes on a long pull down and springs back from a short one', () => {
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
});
