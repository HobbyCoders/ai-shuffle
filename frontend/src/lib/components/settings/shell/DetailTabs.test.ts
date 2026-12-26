/** The detail tab strip: keyboard selection, keeping the active tab in view, wheel and drag scrolling. */
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import DetailTabs, { tabsPastEnd } from './DetailTabs.svelte';

const TABS = ['Profile', 'Instructions', 'Tools', 'Subagents', 'Models', 'Advanced'].map((label) => ({
	id: label.toLowerCase(),
	label
}));

function setup(current = 'profile') {
	const onselect = vi.fn();
	const view = render(DetailTabs, { tabs: TABS, current, onselect, label: 'Agent sections', idPrefix: 't' });
	const strip = screen.getByRole('tablist', { name: 'Agent sections' }) as HTMLElement;
	return { ...view, onselect, strip };
}

/** jsdom has no layout: give the strip a scroll range. */
function overflow(strip: HTMLElement, scrollWidth = 600, clientWidth = 300) {
	Object.defineProperty(strip, 'scrollWidth', { configurable: true, value: scrollWidth });
	Object.defineProperty(strip, 'clientWidth', { configurable: true, value: clientWidth });
}

describe('keyboard', () => {
	it('moves and selects with the arrow keys, Home and End, wrapping at the ends', async () => {
		const { onselect } = setup('profile');
		const tab = (name: string) => screen.getByRole('tab', { name });
		await fireEvent.keyDown(tab('Profile'), { key: 'ArrowRight' });
		expect(onselect).toHaveBeenLastCalledWith('instructions');
		expect(document.activeElement).toBe(tab('Instructions'));
		await fireEvent.keyDown(tab('Profile'), { key: 'ArrowLeft' });
		expect(onselect).toHaveBeenLastCalledWith('advanced');
		await fireEvent.keyDown(tab('Profile'), { key: 'End' });
		expect(onselect).toHaveBeenLastCalledWith('advanced');
		await fireEvent.keyDown(tab('Profile'), { key: 'Home' });
		expect(onselect).toHaveBeenLastCalledWith('profile');
	});
});

describe('wheel and drag', () => {
	it('drags with the mouse and swallows the click that ends the drag', async () => {
		const { strip, onselect } = setup();
		overflow(strip);
		strip.scrollLeft = 100;
		await fireEvent.pointerDown(strip, { pointerType: 'mouse', button: 0, clientX: 200, pointerId: 1 });
		await fireEvent.pointerMove(strip, { pointerType: 'mouse', clientX: 150, pointerId: 1 });
		expect(strip.scrollLeft).toBe(150);
		expect(strip.classList.contains('dragging')).toBe(true);
		await fireEvent.pointerUp(strip, { pointerType: 'mouse', pointerId: 1 });
		await fireEvent.click(screen.getByRole('tab', { name: 'Models' }));
		expect(onselect).not.toHaveBeenCalled();
		await tick();
	});
});

describe('tabsPastEnd', () => {
	it('counts the tabs past the right edge, one cut by it included', () => {
		const tabs = [0, 100, 200, 300].map((left) => ({ left, width: 100 }));
		expect(tabsPastEnd(tabs, { scrollLeft: 0, width: 250 })).toBe(2);
		expect(tabsPastEnd(tabs, { scrollLeft: 150, width: 250 })).toBe(0);
	});
});
