import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import TurnNavigator from './TurnNavigator.svelte';
import { dockHeight } from './dock-height';
import type { ChatMessage } from '$lib/stores/types';
import { platform } from '$lib/stores/platform.svelte';
import { deriveUserTurnNavigationItems } from '$lib/utils/transcript-navigation';

const items = [
	{ id: 'one', label: 'Set up the project', title: 'Set up the project', preview: '' },
	{
		id: 'two',
		label: 'Fix the transcript',
		title: 'Fix the transcript',
		preview: 'Details about the bug'
	},
	{ id: 'three', label: 'Run verification', title: 'Run verification', preview: '' }
];

describe('TurnNavigator', () => {
	// #2268: the rail counts turns. A steer carries its turn's id and has no
	// rewind checkpoint of its own, so it is not a stop.
	it('reads a steered single turn as turn 1 of 1, and two turns as 1 of 2', async () => {
		const row = (id: string, role: 'user' | 'assistant', content: string, turnId?: string) =>
			({ id, role, content, turnId }) as ChatMessage;
		const steered = [
			row('u1', 'user', 'Run the checks', 't1'),
			row('a1', 'assistant', 'Starting.'),
			row('u2', 'user', 'Reply with steered', 't1'),
			row('a2', 'assistant', 'steered')
		];
		const view = render(TurnNavigator, {
			props: { items: deriveUserTurnNavigationItems(steered), currentIndex: 0, onSelect: vi.fn() }
		});
		expect(screen.getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual([
			'Turn 1 of 1: Run the checks'
		]);
		const twoTurns = [...steered, row('u3', 'user', 'Ship it', 't2'), row('a3', 'assistant', 'Shipped.')];
		await view.rerender({ items: deriveUserTurnNavigationItems(twoTurns), currentIndex: 0, onSelect: vi.fn() });
		expect(screen.getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual([
			'Turn 1 of 2: Run the checks',
			'Turn 2 of 2: Ship it'
		]);
	}); // 1000 rendered ticks: the default 5 s is tight on a slow machine

	it('counts loaded turns while earlier ones are not here', () => {
		render(TurnNavigator, { props: { items, currentIndex: 0, onSelect: vi.fn(), olderTurns: 'available' } });
		expect(screen.getByRole('button', { name: `Loaded turn 1 of ${items.length}: Set up the project` })).toBeTruthy();
		expect(screen.queryByRole('button', { name: /^Turn 1/ })).toBeNull();
	});

	it('moves focus with Home, End and arrows so keyboard users stay on a visible tick', async () => {
		const onSelect = vi.fn();
		const many = Array.from({ length: 45 }, (_, i) => ({ id: String(i), label: `Prompt ${i}`, title: `Prompt ${i}`, preview: '' }));
		render(TurnNavigator, { props: { items: many, currentIndex: 20, onSelect } });
		const tickNamed = (n: number) => screen.getByRole('button', { name: `Turn ${n} of 45: Prompt ${n - 1}` });
		tickNamed(21).focus();
		await fireEvent.keyDown(tickNamed(21), { key: 'End' });
		expect(onSelect).toHaveBeenLastCalledWith(44);
		expect(document.activeElement).toBe(tickNamed(45));
		await fireEvent.keyDown(tickNamed(45), { key: 'ArrowUp' });
		expect(onSelect).toHaveBeenLastCalledWith(43);
		expect(document.activeElement).toBe(tickNamed(44));
		await fireEvent.keyDown(tickNamed(44), { key: 'Home' });
		expect(onSelect).toHaveBeenLastCalledWith(0);
		expect(document.activeElement).toBe(tickNamed(1));
	});

	it('puts one tick in the Tab order: the focused tick, else the current turn', async () => {
		const many = Array.from({ length: 300 }, (_, i) => ({ id: String(i), label: `Prompt ${i}`, title: `Prompt ${i}`, preview: '' }));
		const view = render(TurnNavigator, { props: { items: many, currentIndex: 120, onSelect: vi.fn() } });
		const tabStops = () => screen.getAllByRole('button').filter((tick) => tick.tabIndex === 0);
		const tickNamed = (n: number) => screen.getByRole('button', { name: `Turn ${n} of 300: Prompt ${n - 1}` });
		expect(tabStops()).toEqual([tickNamed(121)]);
		await fireEvent.focus(tickNamed(10));
		expect(tabStops()).toEqual([tickNamed(10)]);
		await fireEvent.blur(tickNamed(10));
		await view.rerender({ items: many, currentIndex: 299, onSelect: vi.fn() });
		expect(tabStops()).toEqual([tickNamed(300)]);
	});

	describe('vertical centring', () => {
		const items = Array.from({ length: 6 }, (_, i) => ({ id: String(i), label: `Prompt ${i}`, title: `Prompt ${i}`, preview: `Body ${i}` }));
		const observers: ResizeObserverCallback[] = [];

		/** jsdom has no layout: fixes the transcript and rail heights by hand. */
		async function mount(hostHeight: number, navHeight: number, composerHeight = 0) {
			observers.length = 0;
			vi.stubGlobal('ResizeObserver', class {
				constructor(callback: ResizeObserverCallback) { observers.push(callback); }
				observe() {}
				disconnect() {}
			});
			const { container } = render(TurnNavigator, { props: { items, currentIndex: 0, onSelect: vi.fn() } });
			const nav = container.querySelector('nav') as HTMLElement;
			Object.defineProperty(nav, 'offsetHeight', { configurable: true, value: navHeight });
			container.classList.add('chat-view');
			const slot = container.appendChild(document.createElement('div'));
			slot.className = 'input-slot';
			const setComposer = (height: number) => Object.defineProperty(slot, 'clientHeight', { configurable: true, value: height });
			setComposer(composerHeight);
			const resizeTo = async (height: number) => {
				Object.defineProperty(container, 'clientHeight', { configurable: true, value: height });
				observers.forEach((callback) => callback([], {} as ResizeObserver));
				await tick();
			};
			Object.defineProperty(container, 'clientHeight', { configurable: true, value: hostHeight });
			await tick();
			return { nav, resizeTo, setComposer, container };
		}

		afterEach(() => vi.unstubAllGlobals());

		it('holds still inside the drift band and moves past it', async () => {
			const { nav, resizeTo } = await mount(400, 100);
			expect(nav.style.top).toBe('150px');
			await resizeTo(440);
			expect(nav.style.top).toBe('150px');
			await resizeTo(600);
			expect(nav.style.top).toBe('250px');
		});

		it('counts what stands above the composer as height the transcript gave up', async () => {
			const { container } = await mount(400, 100, 120);
			expect(dockHeight(container)).toBe(120);
			const prompts = container.insertBefore(document.createElement('div'), container.querySelector('.input-slot'));
			prompts.className = 'prompt-stack';
			Object.defineProperty(prompts, 'offsetTop', { value: 200 });
			Object.defineProperty(container.querySelector('.input-slot'), 'offsetTop', { value: 330 });
			expect(dockHeight(container)).toBe(250);
		});

		it('holds still while a draft grows and is sent, however far the transcript changes', async () => {
			const { nav, resizeTo, setComposer } = await mount(400, 100, 120);
			expect(nav.style.top).toBe('150px');
			setComposer(320);
			await resizeTo(200);
			expect(nav.style.top).toBe('150px');
			setComposer(120);
			await resizeTo(400);
			expect(nav.style.top).toBe('150px');
		});

		it('moves for a draft that leaves it no room, and sending that draft does not move it back', async () => {
			const { nav, resizeTo, setComposer } = await mount(400, 100, 120);
			setComposer(420);
			await resizeTo(100);
			expect(nav.style.top).toBe('0px');
			setComposer(120);
			await resizeTo(400);
			expect(nav.style.top).toBe('0px');
		});

		it('returns to the centre when the window changes after a draft that left it no room is cleared', async () => {
			const { nav, resizeTo, setComposer } = await mount(400, 100, 120);
			setComposer(420);
			await resizeTo(100);
			setComposer(120);
			await resizeTo(400);
			expect(nav.style.top).toBe('0px');
			await resizeTo(600);
			expect(nav.style.top).toBe('250px');
		});

		it('centres on the rail\'s real height while a tall draft squeezes its box to nothing', async () => {
			const { nav, resizeTo, container } = await mount(400, 100);
			expect(nav.style.top).toBe('150px');
			Object.defineProperty(nav, 'offsetHeight', { configurable: true, value: 0 });
			Object.defineProperty(container.querySelector('.turn-rail'), 'scrollHeight', { configurable: true, value: 100 });
			await resizeTo(410);
			expect(nav.style.top).toBe('150px');
		});

		it('applies a resize it held back for a touch scrub once the finger lifts', async () => {
			const { nav, resizeTo } = await mount(400, 100);
			const ticks = screen.getAllByRole('button');
			await fireEvent.pointerDown(ticks[0], { pointerType: 'touch', isPrimary: true, pointerId: 7, clientY: 10 });
			await fireEvent.pointerMove(nav, { pointerType: 'touch', isPrimary: true, pointerId: 7, clientY: 40 });
			await resizeTo(1000);
			expect(nav.style.top).toBe('150px');
			await fireEvent.pointerUp(nav, { pointerType: 'touch', isPrimary: true, pointerId: 7, clientY: 40 });
			await tick();
			expect(nav.style.top).toBe('450px');
		});
	});

	describe('touch scrub', () => {
		const many = Array.from({ length: 6 }, (_, i) => ({ id: String(i), label: `Prompt ${i}`, title: `Prompt ${i}`, preview: `Body ${i}` }));
		/** jsdom has no layout: a rail at viewport y 0..120 with 16px ticks from y 10. */
		function layOut(container: HTMLElement) {
			const rail = container.querySelector('.turn-rail') as HTMLElement;
			rail.getBoundingClientRect = () => ({ top: 0, bottom: 120, left: 0, right: 26, width: 26, height: 120, x: 0, y: 0, toJSON() {} });
			Array.from(rail.children).forEach((tick, index) => {
				Object.defineProperty(tick, 'offsetTop', { value: 10 + index * 16 });
				Object.defineProperty(tick, 'offsetHeight', { value: 16 });
			});
			return rail;
		}
		const centre = (index: number) => 10 + index * 16 + 8;

		afterEach(() => vi.useRealTimers());

		it('selects the tick under the finger when it lifts before resting', async () => {
			vi.useFakeTimers();
			const onSelect = vi.fn();
			const { container } = render(TurnNavigator, { props: { items: many, currentIndex: 0, onSelect } });
			const rail = layOut(container);
			const ticks = screen.getAllByRole('button');
			await fireEvent.pointerDown(ticks[5], { pointerType: 'touch', isPrimary: true, pointerId: 3, clientY: centre(5) });
			await fireEvent.pointerMove(rail, { pointerType: 'touch', isPrimary: true, pointerId: 3, clientY: centre(3) });
			// Past the rail's top the finger reads as the first tick.
			await fireEvent.pointerMove(rail, { pointerType: 'touch', isPrimary: true, pointerId: 3, clientY: -40 });
			await fireEvent.pointerUp(rail, { pointerType: 'touch', isPrimary: true, pointerId: 3, clientY: -40 });
			expect(onSelect).toHaveBeenCalledTimes(1);
			expect(onSelect).toHaveBeenLastCalledWith(0);
			vi.advanceTimersByTime(1000);
			expect(onSelect).toHaveBeenCalledTimes(1);
		});

		it('selects nothing when the system cancels the touch', async () => {
			vi.useFakeTimers();
			const onSelect = vi.fn();
			const { container } = render(TurnNavigator, { props: { items: many, currentIndex: 0, onSelect } });
			const rail = layOut(container);
			await fireEvent.pointerDown(screen.getAllByRole('button')[0], { pointerType: 'touch', isPrimary: true, pointerId: 1, clientY: centre(0) });
			await fireEvent.pointerMove(rail, { pointerType: 'touch', isPrimary: true, pointerId: 1, clientY: centre(3) });
			await fireEvent.pointerCancel(rail, { pointerType: 'touch', isPrimary: true, pointerId: 1 });
			vi.advanceTimersByTime(1000);
			expect(onSelect).not.toHaveBeenCalled();
			expect(container.querySelector('.is-hovered')).toBeNull();
		});

		describe('with a sheet or picker open', () => {
			let trigger: HTMLButtonElement;
			beforeEach(() => {
				trigger = document.createElement('button');
				trigger.setAttribute('aria-haspopup', 'dialog');
				trigger.setAttribute('aria-expanded', 'true');
				document.body.append(trigger);
			});
			afterEach(() => trigger.remove());
			const touch = { pointerType: 'touch', isPrimary: true, pointerId: 2 };
			const closeTrigger = () => trigger.setAttribute('aria-expanded', 'false');

			/** A touch tap in the order a browser sends it, then the wait for the
			 *  rail's decision. `detail` is what tells a real press from a keyboard. */
			async function tap(tick: HTMLElement, index: number) {
				await fireEvent.pointerDown(tick, { ...touch, clientY: centre(index) });
				await fireEvent.pointerUp(tick, { ...touch, clientY: centre(index) });
				await fireEvent.mouseDown(tick);
				await fireEvent.mouseUp(tick);
				await fireEvent.click(tick, { detail: 1 });
				await new Promise((resolve) => setTimeout(resolve, 0));
			}
			it('closing it from the earlier-turns button does not also load the chat', async () => {
				document.addEventListener('click', closeTrigger);
				const onOlder = vi.fn(async () => {});
				render(TurnNavigator, { props: { items: many, currentIndex: 0, onSelect: vi.fn(), olderTurns: 'available', onOlder } });
				const button = screen.getByRole('button', { name: 'Earlier turns' });
				await tap(button, 0);
				document.removeEventListener('click', closeTrigger);
				expect(trigger.getAttribute('aria-expanded')).toBe('false');
				expect(onOlder).not.toHaveBeenCalled();
				// The next tap, with nothing open, is for the button.
				await tap(button, 0);
				expect(onOlder).toHaveBeenCalledTimes(1);
			});
			function renderRail() {
				const onSelect = vi.fn();
				const view = render(TurnNavigator, { props: { items: many, currentIndex: 0, onSelect } });
				const tick = screen.getAllByRole('button', { name: /^Turn/ })[3];
				return { ...view, onSelect, tick };
			}

			// Every way a popup in the app closes on an outside press. The click cases
			// run after the tick's own handler, which is why the rail has to wait.
			const closesOn: [string, string, EventTarget][] = [
				['pointerdown at the document, in capture', 'pointerdown', document],
				['pointerdown at the window', 'pointerdown', window],
				['the mousedown a touch sends before its click', 'mousedown', document],
				['click at the document', 'click', document],
				['click at the window', 'click', window]
			];
			for (const [path, type, target] of closesOn) {
				it(`a tap that closes it on ${path} only closes it`, async () => {
					const capture = path.includes('capture');
					target.addEventListener(type, closeTrigger, capture);
					const { onSelect, tick } = renderRail();
					tick.focus();
					await tap(tick, 3);
					target.removeEventListener(type, closeTrigger, capture);
					expect(trigger.getAttribute('aria-expanded')).toBe('false');
					expect(onSelect).not.toHaveBeenCalled();
					expect(document.activeElement).not.toBe(tick);
				});
			}

			it('a filter the rail cannot close, left behind a collapsed sidebar, never blocks a tap', async () => {
				const column = document.createElement('div');
				column.style.display = 'none';
				column.append(trigger);
				document.body.append(column);
				const { onSelect, tick } = renderRail();
				await tap(tick, 3);
				expect(onSelect).toHaveBeenCalledTimes(1);
				await tap(tick, 3);
				expect(onSelect).toHaveBeenCalledTimes(2);
				expect(trigger.getAttribute('aria-expanded')).toBe('true');
				column.remove();
			});

			it('a slide that closes it on pointerdown neither scrubs nor selects', async () => {
				vi.useFakeTimers();
				document.addEventListener('pointerdown', closeTrigger);
				const { container, onSelect } = renderRail();
				const rail = layOut(container);
				const first = screen.getAllByRole('button', { name: /^Turn/ })[0];
				await fireEvent.pointerDown(first, { ...touch, clientY: centre(0) });
				document.removeEventListener('pointerdown', closeTrigger);
				await fireEvent.pointerMove(rail, { ...touch, clientY: centre(3) });
				expect(container.querySelector('.is-scrubbing')).toBeNull();
				vi.advanceTimersByTime(1000);
				await fireEvent.pointerUp(rail, { ...touch, clientY: centre(3) });
				expect(onSelect).not.toHaveBeenCalled();
			});

			it('a slide over a popup it does not close scrubs at once', async () => {
				vi.useFakeTimers();
				const { container, onSelect } = renderRail();
				const rail = layOut(container);
				const first = screen.getAllByRole('button', { name: /^Turn/ })[0];
				await fireEvent.pointerDown(first, { ...touch, clientY: centre(0) });
				await fireEvent.pointerMove(rail, { ...touch, clientY: centre(3) });
				expect(container.querySelector('.is-scrubbing')).not.toBeNull();
				await fireEvent.pointerUp(rail, { ...touch, clientY: centre(3) });
				expect(onSelect).toHaveBeenCalledWith(3);
			});

			describe('the press the rail acts on keeps its own reading', () => {
				const mouse = { pointerType: 'mouse', isPrimary: true, pointerId: 1 };
				const secondFinger = { pointerType: 'touch', isPrimary: false, pointerId: 9 };
				/** A finger lands on the rail and that press closes the popup. */
				async function pressThatCloses(ticks: HTMLElement[]) {
					document.addEventListener('pointerdown', closeTrigger, true);
					await fireEvent.pointerDown(ticks[0], { ...touch, clientY: centre(0) });
					document.removeEventListener('pointerdown', closeTrigger, true);
					expect(trigger.getAttribute('aria-expanded')).toBe('false');
				}
				function railWithTicks() {
					const view = renderRail();
					return { ...view, rail: layOut(view.container), ticks: screen.getAllByRole('button', { name: /^Turn/ }) };
				}

				it('a second finger does not undo the first finger having closed it', async () => {
					const { onSelect, rail, ticks } = railWithTicks();
					await pressThatCloses(ticks);
					await fireEvent.pointerDown(ticks[2], { ...secondFinger, clientY: centre(2) });
					await fireEvent.pointerMove(rail, { ...touch, clientY: centre(3) });
					await fireEvent.pointerUp(rail, { ...touch, clientY: centre(3) });
					expect(onSelect).not.toHaveBeenCalled();
				});

				it('a mouse press during the finger does not free its tap', async () => {
					const { onSelect, ticks } = railWithTicks();
					await pressThatCloses(ticks);
					await fireEvent.pointerDown(document.body, mouse);
					await fireEvent.pointerUp(ticks[0], { ...touch, clientY: centre(0) });
					await fireEvent.click(ticks[0], { detail: 1 });
					await new Promise((resolve) => setTimeout(resolve, 0));
					expect(onSelect).not.toHaveBeenCalled();
				});

				it('a finger whose lift was lost leaves nothing for a later mouse click or tap', async () => {
					const { onSelect, ticks } = railWithTicks();
					await pressThatCloses(ticks);
					await fireEvent.pointerDown(ticks[1], mouse);
					await fireEvent.click(ticks[1], { detail: 1 });
					expect(onSelect).toHaveBeenCalledTimes(1);
					expect(onSelect).toHaveBeenLastCalledWith(1);
					await tap(ticks[3], 3);
					expect(onSelect).toHaveBeenCalledTimes(2);
					expect(onSelect).toHaveBeenLastCalledWith(3);
				});
			});

			it('leaves a mouse click alone, and selects without waiting', async () => {
				document.addEventListener('click', closeTrigger);
				const { onSelect, tick } = renderRail();
				await fireEvent.pointerDown(tick, { pointerType: 'mouse', isPrimary: true, pointerId: 1 });
				await fireEvent.click(tick, { detail: 1 });
				document.removeEventListener('click', closeTrigger);
				expect(onSelect).toHaveBeenLastCalledWith(3);
			});

			it('with nothing expanded, a tap selects without waiting', async () => {
				closeTrigger();
				const { onSelect, tick } = renderRail();
				await fireEvent.pointerDown(tick, { ...touch, clientY: centre(3) });
				await fireEvent.pointerUp(tick, { ...touch, clientY: centre(3) });
				await fireEvent.click(tick, { detail: 1 });
				expect(onSelect).toHaveBeenLastCalledWith(3);
			});
		});

		it('leaves a mouse drag to hover and click', async () => {
			const onSelect = vi.fn();
			const { container } = render(TurnNavigator, { props: { items: many, currentIndex: 0, onSelect } });
			const rail = layOut(container);
			await fireEvent.pointerDown(screen.getAllByRole('button')[0], { pointerType: 'mouse', isPrimary: true, pointerId: 1, clientY: centre(0) });
			await fireEvent.pointerMove(rail, { pointerType: 'mouse', isPrimary: true, pointerId: 1, clientY: centre(3) });
			await fireEvent.pointerUp(rail, { pointerType: 'mouse', isPrimary: true, pointerId: 1, clientY: centre(3) });
			expect(container.querySelector('.is-scrubbing')).toBeNull();
			expect(onSelect).not.toHaveBeenCalled();
		});
	});

	it('shows for any transcript scroll on the web, and only for the reader\'s own on the phone', async () => {
		const scrollBeside = async (finger: boolean) => {
			const { container, unmount } = render(TurnNavigator, { props: { items, currentIndex: 0, onSelect: vi.fn() } });
			const transcript = container.appendChild(document.createElement('div'));
			if (finger) await fireEvent.touchMove(transcript);
			await fireEvent.scroll(transcript);
			const shown = container.querySelector('.turn-nav')!.classList.contains('is-scrolling');
			unmount();
			return shown;
		};
		expect(await scrollBeside(false)).toBe(true);
		platform.set('mobile');
		try {
			expect(await scrollBeside(false)).toBe(false);
			expect(await scrollBeside(true)).toBe(true);
		} finally {
			platform.set('desktop');
		}
	});

	it('scrolls only the rail to keep the current turn in view, without undoing browsing', async () => {
		const many = Array.from({ length: 80 }, (_, i) => ({ id: String(i), label: `Prompt ${i}`, title: `Prompt ${i}`, preview: '' }));
		const view = render(TurnNavigator, { props: { items: many, currentIndex: 0, onSelect: vi.fn() } });
		const rail = view.container.querySelector('.turn-rail') as HTMLElement;
		// jsdom has no layout: give the rail a 100px viewport over 13px-pitch ticks.
		Object.defineProperty(rail, 'clientHeight', { value: 100 });
		Object.defineProperty(rail, 'scrollHeight', { value: 80 * 13 + 20 });
		Object.defineProperty(rail, 'scrollTop', { value: 0, writable: true });
		Array.from(rail.children).forEach((tick, index) => {
			Object.defineProperty(tick, 'offsetTop', { value: 10 + index * 13 });
			Object.defineProperty(tick, 'offsetHeight', { value: 10 });
		});
		await view.rerender({ items: many, currentIndex: 60, onSelect: vi.fn() });
		const tickTop = 10 + 60 * 13;
		expect(rail.scrollTop).toBeLessThanOrEqual(tickTop);
		expect(rail.scrollTop + 100).toBeGreaterThanOrEqual(tickTop + 10);

		// The reader scrolls the rail elsewhere; a new turn arriving keeps it there.
		rail.scrollTop = 0;
		await view.rerender({ items: [...many, { id: '80', label: 'New', title: 'New', preview: '' }], currentIndex: 60, onSelect: vi.fn() });
		expect(rail.scrollTop).toBe(0);
		await view.rerender({ items: many, currentIndex: 2, onSelect: vi.fn() });
		expect(rail.scrollTop).toBe(0);
	});
});
