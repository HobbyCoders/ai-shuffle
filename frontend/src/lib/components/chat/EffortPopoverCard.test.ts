import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/svelte';
import EffortPopoverCard from './EffortPopoverCard.svelte';
import { EFFORT_OPTIONS } from '$lib/constants/model-effort';

const options = [
	{ value: 'low', label: 'Low', description: 'Quick, minimal reasoning' },
	{ value: 'medium', label: 'Medium', description: 'Balanced reasoning' },
	{ value: 'high', label: 'High', description: 'Thorough reasoning' },
	{ value: 'xhigh', label: 'XHigh', description: 'Extreme reasoning' },
	{ value: 'max', label: 'Max', description: 'Maximum reasoning depth' }
];

function slider(): HTMLInputElement {
	return screen.getByRole('slider', { name: /reasoning effort/i }) as HTMLInputElement;
}

describe('EffortPopoverCard', () => {
	it('renders all eight exact stops and emits literal none and minimal', async () => {
		const onSelect = vi.fn();
		render(EffortPopoverCard, { props: { options: EFFORT_OPTIONS, value: null, defaultValue: 'max', onSelect } });
		expect(slider().max).toBe('7');
		expect(slider().value).toBe('6');
		expect(document.querySelectorAll('.tick')).toHaveLength(8);
		await fireEvent.input(slider(), { target: { value: '0' } });
		expect(onSelect).toHaveBeenLastCalledWith('none');
		await fireEvent.input(slider(), { target: { value: '1' } });
		expect(onSelect).toHaveBeenLastCalledWith('minimal');
	});

	it('holds the Fast toggle, neither on nor off, while the chat\'s own value loads (#418)', async () => {
		const onToggleFast = vi.fn();
		const view = render(EffortPopoverCard, { props: { options, value: 'high', onSelect: vi.fn(), fastSupported: true, fastEnabled: false, fastPending: true, onToggleFast } });
		const toggle = screen.getByRole('button', { name: 'Fast mode: loading' }) as HTMLButtonElement;
		expect(toggle.disabled).toBe(true);
		expect(toggle.getAttribute('aria-pressed')).toBe('mixed');
		expect(toggle.classList.contains('on')).toBe(false);
		await fireEvent.click(toggle);
		expect(onToggleFast).not.toHaveBeenCalled();
		await view.rerender({ options, value: 'high', onSelect: vi.fn(), fastSupported: true, fastEnabled: true, fastPending: false, onToggleFast });
		expect(screen.getByRole('button', { name: 'Fast mode' }).getAttribute('aria-pressed')).toBe('true');
	});

	it('emits the option at the dragged stop', async () => {
		const onSelect = vi.fn();
		render(EffortPopoverCard, { props: { options, value: 'high', onSelect } });

		await fireEvent.input(slider(), { target: { value: '4' } });
		expect(onSelect).toHaveBeenCalledWith('max');
	});

	/** jsdom has no PointerEvent and lays nothing out: a bar from 0 to 100px. */
	async function drag(pointerType: string, places: number[], end: 'pointerup' | 'pointercancel') {
		const input = slider();
		input.getBoundingClientRect = () => ({ left: 0, width: 100 }) as DOMRect;
		const send = (target: Element | Window, type: string, clientX: number) => {
			const event = new MouseEvent(type, { bubbles: true, clientX, button: 0 });
			Object.defineProperties(event, { pointerId: { value: 1 }, pointerType: { value: pointerType } });
			return fireEvent(target as Element, event);
		};
		await send(input, 'pointerdown', places[0]);
		for (const place of places.slice(1)) {
			await send(window, 'pointermove', place);
			// The browser moves the input itself for a mouse.
			if (pointerType === 'mouse') await fireEvent.input(input, { target: { value: String(Math.round(place / 25)) } });
		}
		await send(window, end, places[places.length - 1]);
	}

	it.each([null, 'medium'])('saves nothing when a touch becomes a scroll on an unpicked level (default %s)', async (defaultValue) => {
		const onSelect = vi.fn();
		render(EffortPopoverCard, { props: { options, value: null, defaultValue, onSelect } });
		const before = slider().value;
		await drag('touch', [2, 60, 98], 'pointercancel');
		expect(onSelect).not.toHaveBeenCalled();
		expect(slider().value).toBe(before);
	});

	it.each(['touch', 'mouse'])('saves a %s drag once, at the level it lets go of', async (pointerType) => {
		const onSelect = vi.fn();
		render(EffortPopoverCard, { props: { options, value: 'low', onSelect } });
		await drag(pointerType, [2, 30, 98, 75], 'pointerup');
		expect(onSelect.mock.calls).toEqual([['xhigh']]);
	});

	it('saves nothing for a drag that comes back to where it began', async () => {
		const onSelect = vi.fn();
		render(EffortPopoverCard, { props: { options, value: 'low', onSelect } });
		await drag('touch', [2, 60, 2], 'pointerup');
		expect(onSelect).not.toHaveBeenCalled();
	});

	it('asks again for the saved level when a drag comes back before the way out has saved', async () => {
		const answers: (() => void)[] = [];
		const onSelect = vi.fn(() => new Promise<void>((resolve) => { answers.push(resolve); }));
		render(EffortPopoverCard, { props: { options, value: 'high', onSelect } });
		await fireEvent.input(slider(), { target: { value: '1' } });
		await fireEvent.input(slider(), { target: { value: '2' } });
		expect(onSelect.mock.calls).toEqual([['medium'], ['high']]);
		// The older answer does not move the thumb off the newer pick.
		answers[0]();
		await new Promise((resolve) => setTimeout(resolve));
		expect(slider().value).toBe('2');
		expect(slider().getAttribute('aria-valuetext')).toBe('High');
	});

	it('puts the thumb back on the level in force when the chat refuses a pick', async () => {
		let answer!: () => void;
		const onSelect = vi.fn(() => new Promise<void>(resolve => { answer = resolve; }));
		render(EffortPopoverCard, { props: { options, value: 'high', onSelect } });

		await fireEvent.input(slider(), { target: { value: '3' } });
		expect(onSelect).toHaveBeenCalledWith('xhigh');
		expect(slider().value).toBe('3');
		answer();
		await vi.waitFor(() => expect(slider().value).toBe('2'));
		expect(document.querySelector('[data-effort-value]')?.textContent).toBe('High');
	});

	// #1526: the thumb rests on the model's default, so the label names it.
	it('names the model default the thumb rests on while no level is pinned', () => {
		render(EffortPopoverCard, { props: { options, value: null, defaultValue: 'high', onSelect: vi.fn() } });

		expect(slider().getAttribute('aria-valuetext')).toBe('High');
		expect(slider().value).toBe(String(options.findIndex((o) => o.value === 'high')));
		expect(document.querySelector('[data-effort-value]')?.textContent).toBe('High');
		expect(document.querySelector('.slider.unpinned')).toBeNull();
		expect(screen.queryByRole('button', { name: 'Auto' })).toBeNull();
	});

	it('rests grey where the provider does not name its default, and picks the level it is let go on', async () => {
		const onSelect = vi.fn();
		render(EffortPopoverCard, { props: { options, value: null, defaultValue: null, onSelect } });
		expect(slider().getAttribute('aria-valuetext')).toBe('Default');
		expect(document.querySelector('.slider.unpinned')).toBeTruthy();
		await fireEvent.keyDown(slider(), { key: 'Enter' });
		expect(onSelect).toHaveBeenCalledExactlyOnceWith('low');
	});

	it('energizes only a supported, enabled fast tier and leaves effort unchanged', async () => {
		const onSelect = vi.fn();
		const onToggleFast = vi.fn();
		const props = { options, value: 'high', onSelect, fastSupported: true, fastEnabled: false, onToggleFast };
		const view = render(EffortPopoverCard, { props });
		const card = view.container.querySelector('.effort-pop-card')!;
		const toggle = screen.getByRole('button', { name: 'Fast mode' });
		expect(card.classList.contains('fast-active')).toBe(false);
		await fireEvent.click(toggle);
		expect(onToggleFast).toHaveBeenCalledOnce();
		// The parent owns the setting; a click alone must not fake an enabled tier.
		expect(card.classList.contains('fast-active')).toBe(false);
		await view.rerender({ ...props, fastEnabled: true });
		expect(card.classList.contains('fast-active')).toBe(true);
		expect(toggle.getAttribute('aria-pressed')).toBe('true');
		expect(slider().getAttribute('aria-valuetext')).toBe('High');
		expect(onSelect).not.toHaveBeenCalled();
		await view.rerender(props);
		expect(card.classList.contains('fast-active')).toBe(false);
		expect(toggle.getAttribute('aria-pressed')).toBe('false');
		await view.rerender({ ...props, fastEnabled: true, fastSupported: false });
		expect(card.classList.contains('fast-active')).toBe(false);
		expect(screen.queryByRole('button', { name: 'Fast mode' })).toBeNull();
	});
});

describe('EffortPopoverCard — Ultrafast through the corner bolt', () => {
	const base = { options, value: 'high', onSelect: vi.fn(), fastSupported: true };
	const bolt = () => screen.getByTestId('speed-bolt');
	const bolts = () => bolt().querySelectorAll('svg').length;

	it('keeps the plain Fast toggle where the route has no Ultrafast', async () => {
		const onToggleFast = vi.fn();
		const onSelectSpeed = vi.fn();
		render(EffortPopoverCard, { props: { ...base, fastEnabled: true, onToggleFast, onSelectSpeed } });
		expect(screen.getByRole('button', { name: 'Fast mode' })).toBe(bolt());
		expect(bolts()).toBe(1);
		expect(screen.queryByRole('radiogroup')).toBeNull();
		expect(screen.queryByTestId('ultrafast-cost')).toBeNull();
		await fireEvent.click(bolt());
		expect(onToggleFast).toHaveBeenCalledOnce();
		expect(onSelectSpeed).not.toHaveBeenCalled();
	});

	it('cycles Standard → Fast → Ultrafast → Standard from the same bolt', async () => {
		const onSelectSpeed = vi.fn();
		const onToggleFast = vi.fn();
		const props = { ...base, ultrafastSupported: true, onSelectSpeed, onToggleFast };
		const view = render(EffortPopoverCard, { props: { ...props, fastEnabled: false } });
		const card = view.container.querySelector('.effort-pop-card')!;
		// No segmented picker: the bolt is the only speed control.
		expect(screen.queryByRole('radiogroup')).toBeNull();
		expect(screen.queryAllByRole('radio')).toHaveLength(0);

		expect(bolt().getAttribute('aria-label')).toBe('Speed: Standard');
		expect(bolt().getAttribute('aria-pressed')).toBe('false');
		expect(bolt().getAttribute('title')).toMatch(/Click for Fast/);
		expect(bolts()).toBe(1);
		expect(bolt().classList.contains('tiers')).toBe(true);
		// An API-key route states the price before Ultrafast is picked, and the
		// line stays put through the cycle so the bolt never moves.
		expect(screen.getByTestId('ultrafast-cost').textContent).toMatch(/several times the Standard API price/);
		await fireEvent.click(bolt());
		expect(onSelectSpeed).toHaveBeenLastCalledWith('fast');

		await view.rerender({ ...props, fastEnabled: true });
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Fast');
		expect(bolt().getAttribute('aria-pressed')).toBe('true');
		expect(bolt().getAttribute('title')).toMatch(/Click for Ultrafast/);
		expect(bolts()).toBe(1);
		expect(card.classList.contains('fast-active')).toBe(true);
		expect(card.classList.contains('ultrafast-active')).toBe(false);
		expect(screen.getByTestId('ultrafast-cost')).toBeTruthy();
		await fireEvent.click(bolt());
		expect(onSelectSpeed).toHaveBeenLastCalledWith('ultrafast');

		await view.rerender({ ...props, fastEnabled: true, ultrafastEnabled: true });
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Ultrafast');
		expect(bolt().dataset.speed).toBe('ultrafast');
		expect(bolt().getAttribute('title')).toMatch(/back to Standard/);
		expect(bolts()).toBe(2);
		expect(card.classList.contains('ultrafast-active')).toBe(true);
		expect(screen.getByTestId('ultrafast-cost')).toBeTruthy();
		// One hit target in every tier (the width rule rides on this class).
		expect(bolt().classList.contains('tiers')).toBe(true);
		await fireEvent.click(bolt());
		expect(onSelectSpeed).toHaveBeenLastCalledWith('standard');
		expect(onSelectSpeed).toHaveBeenCalledTimes(3);
		expect(onToggleFast).not.toHaveBeenCalled();

		// A ChatGPT sign-in keeps the two bolts without a cost paragraph.
		await view.rerender({ ...props, fastEnabled: true, ultrafastEnabled: true, ultrafastBilling: 'plan' });
		expect(bolts()).toBe(2);
		expect(screen.queryByTestId('ultrafast-cost')).toBeNull();
	});
});
