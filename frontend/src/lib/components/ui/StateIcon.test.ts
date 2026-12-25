// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import StateIcon from './StateIcon.svelte';
import { workState } from '$lib/utils/work-state';

afterEach(cleanup);
const svgs = (root: Element) => [...root.querySelectorAll('svg')];

describe('StateIcon', () => {
	it('opens still, then draws a state it changes to and drops the old one', async () => {
		const { container, rerender } = render(StateIcon, { state: 'active' });
		expect(svgs(container)).toHaveLength(1);
		expect(container.querySelector('svg.draw')).toBeNull();

		await rerender({ state: 'done' });
		expect(container.querySelector('svg.done.draw .tick')).toBeTruthy();
		const leaving = container.querySelector('svg.leaving')!;
		expect(leaving.classList.contains('active')).toBe(true);
		leaving.dispatchEvent(new Event('animationend'));
		await rerender({ state: 'done' });
		expect(svgs(container)).toHaveLength(1);
	});

	it('is decorative unless it is given words', async () => {
		const { container, rerender } = render(StateIcon, { state: 'failed' });
		expect(container.querySelector('[aria-hidden="true"][data-work-state="failed"]')).toBeTruthy();
		await rerender({ state: 'failed', label: 'Failed' });
		expect(screen.getByRole('img', { name: 'Failed' })).toBeTruthy();
	});
});

describe('workState', () => {
	it.each([
		['running', 'active'], ['in_progress', 'active'], ['completed', 'done'], ['error', 'failed'],
		['killed', 'cancelled'], ['queued', 'idle'], ['starting', 'handoff'], ['blocked', 'blocked'],
		['something new', 'idle'], [null, 'idle']
	])('draws %s as %s', (status, state) => expect(workState(status)).toBe(state));
});
