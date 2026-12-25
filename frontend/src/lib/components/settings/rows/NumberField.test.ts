// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import NumberField from './NumberField.svelte';

afterEach(cleanup);

function setup(props: Record<string, unknown> = {}) {
	const onchange = vi.fn();
	const { container } = render(NumberField, { value: 20, label: 'Limit', onchange, ...props });
	const [minus, plus] = container.querySelectorAll<HTMLButtonElement>('button.step');
	return { onchange, minus, plus, input: screen.getByRole<HTMLInputElement>('spinbutton', { name: 'Limit' }) };
}

describe('NumberField', () => {
	it('reports each step at once, so a page left straight away loses nothing', async () => {
		const { onchange, plus, input } = setup();
		await fireEvent.click(plus);
		expect(onchange.mock.calls).toEqual([[21]]);
		expect(input.value).toBe('21');
	});

	it('does not save an old typed value again after a step', async () => {
		const { onchange, plus, input } = setup();
		await fireEvent.input(input, { target: { value: '25' } });
		await fireEvent.blur(input);
		await fireEvent.click(plus);
		await fireEvent.focus(input);
		await fireEvent.blur(input);
		expect(onchange.mock.calls).toEqual([[25], [26]]);
		expect(input.value).toBe('26');
	});

	it('steps in the decimals of its step and stops at the ends', async () => {
		const { onchange, plus, minus } = setup({ value: 0.2, step: 0.1, min: 0.2, max: 0.3 });
		expect(minus.disabled).toBe(true);
		await fireEvent.click(plus);
		expect(onchange).toHaveBeenCalledWith(0.3);
		expect(plus.disabled).toBe(true);
	});
});
