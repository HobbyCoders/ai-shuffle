import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import '$lib/test-stubs/composer-dom';
import ForkLine from './ForkLine.svelte';

afterEach(cleanup);
const line = () => document.querySelector<HTMLElement>('.fork-line')!;
async function pull(from: number, to: number, end = 'pointerUp') {
	await fireEvent.pointerDown(line(), { button: 0, pointerId: 1, clientY: from });
	await fireEvent.pointerMove(line(), { pointerId: 1, clientY: to });
	await (fireEvent as any)[end](line(), { pointerId: 1, clientY: to });
}

describe('the line of a new chat', () => {
	it('forks when pulled up and undoes it when pushed down', async () => {
		const onFork = vi.fn();
		const view = render(ForkLine, { forked: false, onFork });
		await pull(100, 90);
		await pull(100, 140);
		expect(onFork).not.toHaveBeenCalled();
		await pull(100, 70);
		expect(onFork).toHaveBeenLastCalledWith(true);
		await view.rerender({ forked: true });
		await pull(100, 70);
		expect(onFork).toHaveBeenCalledOnce();
		await pull(100, 130);
		expect(onFork).toHaveBeenLastCalledWith(false);
	});
	it('a tap does the other one, and a pull the system takes away does nothing', async () => {
		const onFork = vi.fn();
		render(ForkLine, { forked: true, onFork });
		await pull(100, 150, 'pointerCancel');
		expect(onFork).not.toHaveBeenCalled();
		await pull(100, 100);
		expect(onFork).toHaveBeenCalledExactlyOnceWith(false);
	});
	it.each([[80, 0], [80, -4], [-80, 5], [90, -30]])('a sideways swipe (%i, %i) is not its own', async (dx, dy) => {
		const onFork = vi.fn();
		render(ForkLine, { forked: false, onFork });
		await fireEvent.pointerDown(line(), { button: 0, pointerId: 1, clientX: 100, clientY: 100 });
		for (const part of [0.1, 0.5, 1]) await fireEvent.pointerMove(line(), { pointerId: 1, clientX: 100 + dx * part, clientY: 100 + dy * part });
		await fireEvent.pointerUp(line(), { pointerId: 1, clientX: 100 + dx, clientY: 100 + dy });
		expect(onFork).not.toHaveBeenCalled();
	});
	it('with reduced motion it rests, also when let go while someone dictates', async () => {
		vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('reduce'), addEventListener() {}, removeEventListener() {} }));
		const frame = vi.spyOn(globalThis, 'requestAnimationFrame');
		const view = render(ForkLine, { forked: false, listening: true, level: () => 1, onFork: () => void view.rerender({ forked: true }) });
		await pull(100, 100);
		await pull(100, 60);
		expect(frame).not.toHaveBeenCalled();
		expect(line().querySelector('.dot')!.getAttribute('cy')).toBe('44');
		vi.unstubAllGlobals();
		vi.restoreAllMocks();
	});
	it('without a worktree to take it is only a line', async () => {
		render(ForkLine, {});
		await pull(100, 60);
		expect(line().getAttribute('aria-hidden')).toBe('true');
	});
	it('stops drawing once it is still', async () => {
		const view = render(ForkLine, { forked: false });
		await view.rerender({ forked: true });
		await new Promise((done) => setTimeout(done, 1500));
		const frame = vi.spyOn(globalThis, 'requestAnimationFrame');
		await new Promise((done) => setTimeout(done, 120));
		expect(frame).not.toHaveBeenCalled();
		frame.mockRestore();
	});
});
