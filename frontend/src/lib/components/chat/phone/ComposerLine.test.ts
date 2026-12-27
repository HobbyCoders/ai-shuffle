import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
import ComposerLine from './ComposerLine.svelte';
import { resetAppHistoryForTests } from '$lib/navigation/app-history.svelte';
import '$lib/test-stubs/composer-dom';
vi.mock('$app/navigation', async () => {
	const { page: at } = await import('$app/state');
	const land = async (_url: string, state: App.PageState) => { at.state = state; };
	return { pushState: land, replaceState: land };
});
vi.mock('$lib/stores/active-session', () => ({ activeSession: writable({}) }));

const levels = ['low', 'medium', 'high'].map((value) => ({ value, label: value[0].toUpperCase() + value.slice(1), description: '' }));
const setup = {
	model: 'Opus 5.5', effort: 'High', effortOptions: levels, effortValue: 'high', effortDefault: 'high',
	accessMode: 'default', bypass: false, away: false
};
const reading = { read: true, percent: 62, over: false, used: null, severity: 'neutral' as const, plan: null };

function line(props: Record<string, unknown> = {}) {
	return render(ComposerLine, { sheetOpen: false, onOpenSheet: vi.fn(), setup, usage: reading, ...props } as any);
}
const word = (name: string) => document.querySelector<HTMLButtonElement>(`[data-line="${name}"]`);

beforeEach(resetAppHistoryForTests);
afterEach(cleanup);

describe('the status line', () => {
	it('says the model, its effort and how full this chat is, and nothing else', () => {
		const { container } = line();
		expect([...container.querySelectorAll('.word')].map((el) => el.textContent?.trim())).toEqual(['Opus 5.5', 'High', 'Context 62%']);
		expect(container.querySelector<HTMLElement>('.track i')!.style.transform).toBe('scaleX(0.62)');
		// The number is this chat's context, never the plan: the name says so in full.
		expect(word('usage')!.getAttribute('aria-label')).toBe("Context and usage: this chat's context is 62% full");
	});
	it('names a plan only when the chat has one that is nearly used up', () => {
		line({ usage: { ...reading, plan: { text: 'Plan 6% left', over: false } } });
		expect(word('usage')!.querySelector('.plan')?.textContent).toBe('Plan 6% left');
		expect(word('usage')!.getAttribute('aria-label')).toContain('Plan 6% left');
	});
	it('invents no number: without a reading, over the limit, or with a window nobody knows', () => {
		const said = (usage: unknown) => {
			line({ usage });
			const out = [word('usage')!.textContent!.trim(), document.querySelector<HTMLElement>('.track i')!.style.transform];
			cleanup();
			return out;
		};
		expect(said(null)).toEqual(['Usage', 'scaleX(0)']);
		expect(said({ ...reading, read: false, percent: 0 })).toEqual(['Usage', 'scaleX(0)']);
		expect(said({ ...reading, used: '12k' })).toEqual(['Context 12k', 'scaleX(0)']);
		expect(said({ ...reading, over: true, severity: 'danger' })).toEqual(['Context over limit', 'scaleX(1)']);
	});
	it('opens the model and usage in one tap, and locks both choices with the model', async () => {
		const onOpenSheet = vi.fn();
		const view = line({ onOpenSheet });
		await fireEvent.click(word('model')!);
		await fireEvent.click(word('usage')!);
		expect(onOpenSheet.mock.calls).toEqual([['model'], ['usage']]);
		await view.rerender({ setup: { ...setup, modelLocked: true } } as any);
		expect(word('model')!.getAttribute('aria-label')).toBe('Model: Opus 5.5, locked for this chat');
		expect(word('effort')!.disabled).toBe(true);
	});
	it('puts the effort bar in its own place, and the line back after a pick', async () => {
		const onEffort = vi.fn();
		line({ onEffort });
		await fireEvent.click(word('effort')!);
		const bar = screen.getByRole('slider', { name: 'Reasoning effort' });
		expect(bar.getAttribute('aria-valuetext')).toBe('High');
		await fireEvent.input(bar, { target: { value: '0' } });
		expect(onEffort).not.toHaveBeenCalled();
		await fireEvent.keyDown(bar, { key: 'Enter' });
		expect(onEffort).toHaveBeenCalledExactlyOnceWith('low');
		await waitFor(() => expect(screen.queryByRole('slider')).toBeNull());
	});
	it('lets the one level of a model that names no default be picked', async () => {
		const onEffort = vi.fn();
		const onOpenSheet = vi.fn();
		line({ onEffort, onOpenSheet, setup: { ...setup, effort: 'Default', effortOptions: [levels[2]], effortValue: null, effortDefault: null } });
		expect(word('effort')!.textContent).toBe('Default');
		await fireEvent.click(word('effort')!);
		const only = screen.getByRole('button', { name: 'High', pressed: false });
		// Opened by keyboard (a click with no pointer), so focus goes along.
		expect(document.activeElement).toBe(only);
		await fireEvent.click(only);
		expect(onEffort).toHaveBeenCalledExactlyOnceWith('high');
		expect(onOpenSheet).not.toHaveBeenCalled();
		await waitFor(() => expect(screen.queryByRole('button', { name: 'High', pressed: false })).toBeNull());
	});
	it('has no effort where the model has no levels', () => {
		line({ setup: { ...setup, effort: '', effortOptions: [] } });
		expect(word('effort')).toBeNull();
	});
});

describe('the bolt on the effort bar', () => {
	const fast = { fastEnabled: false, fastPending: false, fastWaitsForNextMessage: false, ultrafastSupported: false, ultrafastEnabled: false, ultrafastBilling: 'api' as const };
	const tiers = { ...fast, ultrafastSupported: true };
	const withSpeed = (speed: Record<string, unknown> | null, over: Record<string, unknown> = {}) => ({ setup: { ...setup, ...over, speed } });
	const bolt = () => screen.getByTestId('speed-bolt') as HTMLButtonElement;
	const bar = () => document.querySelector('.effort');
	const notes = () => [...document.querySelectorAll('.effort [role="status"] p')].map((p) => p.textContent);
	const rest = () => new Promise((done) => setTimeout(done, 500));

	it('turns Fast on and off, and the bar stays open for the next tap', async () => {
		const onToggleFast = vi.fn();
		const onSelectSpeed = vi.fn();
		const handlers = { onToggleFast, onSelectSpeed, onEffort: vi.fn() };
		const view = line({ ...handlers, ...withSpeed(fast) });
		await fireEvent.click(word('effort')!);
		expect(bolt().getAttribute('aria-label')).toBe('Fast mode');
		expect(bolt().getAttribute('aria-pressed')).toBe('false');
		await fireEvent.pointerDown(bolt());
		await fireEvent.click(bolt());
		await view.rerender(withSpeed({ ...fast, fastEnabled: true }) as any);
		expect(bolt().getAttribute('aria-pressed')).toBe('true');
		expect(bolt().querySelectorAll('svg')).toHaveLength(1);
		await rest();
		await fireEvent.click(bolt());
		expect(onToggleFast).toHaveBeenCalledTimes(2);
		expect(onSelectSpeed).not.toHaveBeenCalled();
		expect(handlers.onEffort).not.toHaveBeenCalled();
	});
	it('steps Standard, Fast, Ultrafast, Standard where the route carries Ultrafast', async () => {
		const onSelectSpeed = vi.fn();
		const view = line({ onEffort: vi.fn(), onSelectSpeed, ...withSpeed(tiers) });
		await fireEvent.click(word('effort')!);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Standard');
		expect(notes()).toEqual([]);
		await fireEvent.click(bolt());
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true }) as any);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Fast');
		// Read before the tap that picks it.
		expect(notes()).toEqual(['Ultrafast costs several times the Standard price']);
		await fireEvent.click(bolt());
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true, ultrafastEnabled: true, ultrafastBilling: 'plan' }) as any);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Ultrafast');
		expect(bolt().querySelectorAll('svg')).toHaveLength(2);
		expect(notes()).toEqual(['Ultrafast uses about 8x the plan allowance']);
		await fireEvent.click(bolt());
		expect(onSelectSpeed.mock.calls).toEqual([['fast'], ['ultrafast'], ['standard']]);
		expect(bar()).toBeTruthy();
	});
	it('a second quick tap moves on from the first while the chat still saves it', async () => {
		const onSelectSpeed = vi.fn(() => new Promise<void>(() => {}));
		line({ onEffort: vi.fn(), onSelectSpeed, ...withSpeed(tiers) });
		await fireEvent.click(word('effort')!);
		await fireEvent.click(bolt());
		await fireEvent.click(bolt());
		expect(onSelectSpeed.mock.calls).toEqual([['fast'], ['ultrafast']]);
		expect(bolt().getAttribute('aria-label')).toBe('Speed: Ultrafast');
	});
	it('takes no tap, and claims no speed, while the chat\'s own setting loads', async () => {
		const onToggleFast = vi.fn();
		line({ onEffort: vi.fn(), onToggleFast, ...withSpeed({ ...fast, fastEnabled: true, fastPending: true }) });
		expect(word('effort')!.getAttribute('aria-label')).toBe('Effort: High');
		await fireEvent.click(word('effort')!);
		expect(bolt().disabled).toBe(true);
		expect(bolt().getAttribute('aria-busy')).toBe('true');
		expect(bolt().getAttribute('aria-label')).toBe('Fast mode: loading');
		await fireEvent.click(bolt());
		expect(onToggleFast).not.toHaveBeenCalled();
		expect(notes()).toEqual([]);
	});
	it('a tap on the bolt while a picked level rests keeps the bar open; the pick alone closes it', async () => {
		const onEffort = vi.fn();
		line({ onEffort, onToggleFast: vi.fn(), ...withSpeed(fast) });
		await fireEvent.click(word('effort')!);
		const slider = screen.getByRole('slider', { name: 'Reasoning effort' });
		await fireEvent.input(slider, { target: { value: '0' } });
		await fireEvent.keyDown(slider, { key: 'Enter' });
		await fireEvent.pointerDown(bolt());
		await rest();
		expect(bar()).toBeTruthy();
		await fireEvent.click(bolt());
		await rest();
		expect(bar()).toBeTruthy();
		await fireEvent.keyDown(slider, { key: 'Enter' });
		await waitFor(() => expect(bar()).toBeNull());
	});
	it('says when a change counts from the next message, only while the bar is open', async () => {
		line({ onEffort: vi.fn(), ...withSpeed({ ...fast, fastEnabled: true, fastWaitsForNextMessage: true }) });
		expect(document.body.textContent).not.toContain('next message');
		await fireEvent.click(word('effort')!);
		expect(notes()).toEqual(['Fast costs more', 'Fast mode turns on with your next message. This turn finishes at its current speed.']);
		await fireEvent.keyDown(document.body, { key: 'Escape' });
		await waitFor(() => expect(bar()).toBeNull());
		expect(document.body.textContent).not.toContain('next message');
	});
	it('says the speed in the word and in its name', async () => {
		const view = line({ onEffort: vi.fn(), ...withSpeed(tiers) });
		const said = () => [word('effort')!.textContent!.trim(), word('effort')!.getAttribute('aria-label'), word('effort')!.querySelector<HTMLElement>('.speed-label')!.dataset.speed];
		expect(said()).toEqual(['High', 'Effort: High', 'standard']);
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true }) as any);
		expect(said()).toEqual(['High', 'Effort: High, Fast', 'fast']);
		await view.rerender(withSpeed({ ...tiers, fastEnabled: true, ultrafastEnabled: true }) as any);
		expect(said()).toEqual(['High', 'Effort: High, Ultrafast', 'ultrafast']);
	});
	it('keeps Fast in reach of a model without levels: one word, the same in every speed', async () => {
		const onOpenSheet = vi.fn();
		const onToggleFast = vi.fn();
		const none = { effort: '', effortOptions: [] };
		const view = line({ onEffort: vi.fn(), onOpenSheet, onToggleFast, ...withSpeed(fast, none) });
		expect(word('effort')!.textContent!.trim()).toBe('Speed');
		expect(word('effort')!.getAttribute('aria-label')).toBe('Speed: Standard');
		await fireEvent.click(word('effort')!);
		expect(onOpenSheet).not.toHaveBeenCalled();
		expect(screen.queryByRole('slider')).toBeNull();
		expect(document.activeElement).toBe(bolt());
		await fireEvent.click(bolt());
		expect(onToggleFast).toHaveBeenCalledOnce();
		await view.rerender(withSpeed({ ...fast, fastEnabled: true }, none) as any);
		expect(document.querySelector('.effort .level')!.textContent).toBe('Fast');
		expect(word('effort')!.textContent!.trim()).toBe('Speed');
		expect(word('effort')!.getAttribute('aria-label')).toBe('Speed: Fast');
	});
	it('a level whose choices are not known opens the panel, which says why, unless there is a bolt to show', async () => {
		const onNoEffort = vi.fn();
		const pinned = { effort: 'minimal', effortOptions: [] };
		const view = line({ onEffort: vi.fn(), onNoEffort, ...withSpeed(null, pinned) });
		await fireEvent.click(word('effort')!);
		expect(onNoEffort).toHaveBeenCalledOnce();
		await view.rerender(withSpeed(fast, pinned) as any);
		await fireEvent.click(word('effort')!);
		expect(onNoEffort).toHaveBeenCalledOnce();
		expect(document.querySelector('.effort .level')!.textContent).toBe('minimal, Standard');
		expect(bolt()).toBeTruthy();
	});
	it('a locked model shows its speed and offers no change; without Fast there is no bolt', async () => {
		const view = line({ onEffort: vi.fn(), ...withSpeed({ ...fast, fastEnabled: true }, { modelLocked: true }) });
		expect(word('effort')!.disabled).toBe(true);
		expect(word('effort')!.getAttribute('aria-label')).toBe('Effort: High, Fast');
		await view.rerender(withSpeed(fast, { modelLocked: true, effort: '', effortOptions: [] }) as any);
		expect(word('effort')).toBeNull();
		await view.rerender(withSpeed({ ...fast, fastEnabled: true }, { modelLocked: true, effort: '', effortOptions: [] }) as any);
		expect([word('effort')!.textContent!.trim(), word('effort')!.getAttribute('aria-label'), word('effort')!.disabled]).toEqual(['Fast', 'Speed: Fast', true]);
		await view.rerender(withSpeed(null) as any);
		await fireEvent.click(word('effort')!);
		expect(screen.getByRole('slider')).toBeTruthy();
		expect(screen.queryByTestId('speed-bolt')).toBeNull();
	});
});
