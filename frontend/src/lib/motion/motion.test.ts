import { afterEach, describe, expect, it, vi } from 'vitest';
import { flyFrom, flyText, play, settled } from './move';
import { revealFrom } from './reveal';
import { spring, springs } from './spring';

const reduce = (matches: boolean) => vi.stubGlobal('matchMedia', () => ({ matches }));

afterEach(() => { vi.unstubAllGlobals(); document.body.replaceChildren(); });

describe('springs', () => {
	it('starts at rest and lands exactly', () => {
		for (const s of [...Object.values(springs), spring(300, 0.4)]) {
			const points = s.easing.slice(7, -1).split(',').map(Number);
			expect(points[0]).toBe(0);
			expect(points.at(-1)).toBe(1);
			expect(points.at(-2)).toBeCloseTo(1, 1);
			expect(s.duration).toBeLessThan(1200);
		}
	});
	it('overshoots only when it bounces', () => {
		const top = (s: { easing: string }) => Math.max(...s.easing.slice(7, -1).split(',').map(Number));
		expect(top(spring(400))).toBeLessThanOrEqual(1);
		expect(top(spring(400, 0.3))).toBeGreaterThan(1.02);
	});
});

describe('moving things', () => {
	it('does nothing with reduced motion', async () => {
		reduce(true);
		const el = document.createElement('div');
		el.animate = vi.fn();
		document.body.append(el);
		expect(play(el, [{ opacity: 0 }, { opacity: 1 }])).toBeNull();
		await flyText(el, () => el);
		await settled(null);
		expect(el.animate).not.toHaveBeenCalled();
		expect(document.body.children).toHaveLength(1);
	});
	it('falls back to a plain curve where linear() is not understood', () => {
		reduce(false);
		const el = document.createElement('div');
		const animate = vi.fn((_: unknown, o: KeyframeAnimationOptions) => { if (String(o.easing).startsWith('linear(')) throw new TypeError('easing'); return {} as Animation; });
		el.animate = animate as unknown as typeof el.animate;
		document.body.append(el);
		expect(play(el, [{ opacity: 0 }, { opacity: 1 }])).not.toBeNull();
		expect(animate).toHaveBeenCalledTimes(2);
	});
	it('starts where the other thing was', () => {
		reduce(false);
		const el = document.createElement('div');
		el.getBoundingClientRect = () => ({ left: 10, top: 20, width: 50, height: 10 }) as DOMRect;
		const animate = vi.fn((_f: Keyframe[]) => ({}) as Animation);
		el.animate = animate as unknown as typeof el.animate;
		document.body.append(el);
		flyFrom(el, { left: 110, top: 220, width: 80, height: 20 }, { scale: 2 });
		expect(animate.mock.calls[0][0][0].transform).toBe('translate(100px, 200px) scale(2)');
	});
	it('takes the flying copy away when the target never appears', async () => {
		reduce(false);
		const el = document.createElement('div');
		el.textContent = 'Fix it';
		el.getBoundingClientRect = () => ({ left: 0, top: 0, width: 50, height: 10 }) as DOMRect;
		el.animate = vi.fn();
		document.body.append(el);
		await flyText(el, () => null);
		expect(document.body.children).toHaveLength(1);
	});
	it('changes the theme at once where the browser cannot reveal it', () => {
		const change = vi.fn();
		revealFrom(null, change);
		expect(change).toHaveBeenCalledOnce();
	});
});
