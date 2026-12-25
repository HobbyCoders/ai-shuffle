// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import Slider from './Slider.svelte';

afterEach(cleanup);

/** jsdom lays nothing out and has no PointerEvent: a bar from 0 to 100px. */
function pointer(target: EventTarget, type: string, clientX: number, pointerType = 'mouse') {
	const event = new MouseEvent(type, { bubbles: true, clientX, button: 0 });
	Object.defineProperties(event, { pointerId: { value: 1 }, pointerType: { value: pointerType } });
	return fireEvent(target as Element, event);
}
function setup(props: Record<string, unknown> = {}) {
	const oninput = vi.fn();
	const onrelease = vi.fn();
	const view = render(Slider, { value: 0, max: 4, stops: 5, 'aria-label': 'Level', oninput, onrelease, ...props });
	const input = screen.getByRole<HTMLInputElement>('slider', { name: 'Level' });
	input.getBoundingClientRect = () => ({ left: 0, width: 100 }) as DOMRect;
	const drawn = () => Number(view.container.querySelector<HTMLElement>('.slider')!.style.getPropertyValue('--p'));
	return { ...view, input, oninput, onrelease, drawn };
}

describe('Slider', () => {
	it('follows the pointer between stops and snaps to the value when it lets go', async () => {
		const { input, drawn, onrelease } = setup({ value: 1 });
		expect(drawn()).toBe(0.25);
		await pointer(input, 'pointerdown', 25);
		await pointer(window, 'pointermove', 26);
		expect(drawn()).toBe(0.25);
		await pointer(window, 'pointermove', 40);
		expect(drawn()).toBeCloseTo(0.4);
		await pointer(window, 'pointerup', 40);
		expect(drawn()).toBe(0.25);
		expect(onrelease).toHaveBeenCalledWith(false);
	});

	it('moves by touch from anywhere on the bar, as iOS does not by itself', async () => {
		const { input, oninput } = setup();
		const changed = vi.fn();
		input.addEventListener('change', changed);
		await pointer(input, 'pointerdown', 70, 'touch');
		await pointer(window, 'pointerup', 74, 'touch');
		expect(oninput).toHaveBeenLastCalledWith(3, expect.anything());
		expect(changed).toHaveBeenCalledOnce();
	});

	it('puts the value back, and saves nothing, when a touch that moved it turns into a scroll', async () => {
		const { input, oninput, onrelease } = setup();
		const changed = vi.fn();
		input.addEventListener('change', changed);
		await pointer(input, 'pointerdown', 4, 'touch');
		await pointer(window, 'pointermove', 52, 'touch');
		expect(oninput).toHaveBeenLastCalledWith(2, expect.anything());
		await pointer(window, 'pointercancel', 52, 'touch');
		expect(oninput).toHaveBeenLastCalledWith(0, expect.anything());
		expect(input.value).toBe('0');
		expect(changed).not.toHaveBeenCalled();
		expect(onrelease).toHaveBeenCalledWith(true);
	});
});
