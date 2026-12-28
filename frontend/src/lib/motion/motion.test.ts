import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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
	describe('text that flies to a new place', () => {
		const place = (text: string, css: string, left: number, top: number, lines = 1) => {
			const el = document.createElement('div');
			el.style.cssText = css;
			el.textContent = text;
			el.dataset.spot = JSON.stringify([left, top, lines]);
			el.getBoundingClientRect = () => ({ left, top, width: 100, height: 20 * lines, right: left + 100, bottom: top + 20 * lines }) as DOMRect;
			document.body.append(el);
			return el;
		};
		const played: { el: Element; frames: Keyframe[] }[] = [];
		beforeEach(() => {
			reduce(false);
			played.length = 0;
			vi.stubGlobal('requestAnimationFrame', (done: FrameRequestCallback) => setTimeout(() => done(0)));
			Element.prototype.animate = function (this: Element, frames: Keyframe[]) {
				played.push({ el: this, frames });
				return { finished: Promise.resolve(), cancel: vi.fn() } as unknown as Animation;
			} as unknown as typeof Element.prototype.animate;
			Range.prototype.getClientRects = function (this: Range) {
				const [left, top, lines] = JSON.parse(this.startContainer.parentElement?.dataset.spot ?? '[0,0,1]');
				return Array.from({ length: lines }, (_, i) => ({ left, top: top + i * 20, width: 100, height: 20, bottom: top + i * 20 + 20 })) as unknown as DOMRectList;
			};
		});
		afterEach(() => {
			delete (Element.prototype as Partial<Element>).animate;
			delete (Range.prototype as Partial<Range>).getClientRects;
		});
		const row = () => place('Fix it', 'font-size: 16px; font-weight: 400; line-height: 20px', 10, 300);
		const big = 'font-size: 32px; font-weight: 640; line-height: 40px; letter-spacing: -1px';

		it('ends in the type of what it becomes, and at its size', async () => {
			const from = row();
			const to = place('Fix it', big, 200, 50);
			await flyText(from, () => to);
			const copy = played.filter(({ el }) => el !== to).map(({ frames }) => frames);
			expect(copy).toContainEqual([{ fontWeight: '400', letterSpacing: '0px' }, { fontWeight: '640', letterSpacing: '-1px' }]);
			expect(copy).toContainEqual([{ transform: 'translate(-190px, 250px) scale(0.5)' }, { transform: 'none' }]);
			expect(document.body.children).toHaveLength(2);
		});

		it('goes up first when asked to, past what stands under the title', async () => {
			const from = row();
			const to = place('Fix it', big, 200, 50);
			await flyText(from, () => to, { rise: true });
			const copy = played.filter(({ el }) => el !== to).map(({ frames }) => frames);
			expect(copy).toContainEqual([{ transform: 'translateY(250px) scale(0.5)' }, { transform: 'none' }]);
			expect(copy).toContainEqual([{ translate: '-190px 0' }, { translate: '0 0' }]);
		});

		it('is wrapped like a title of several lines from the start', async () => {
			const from = row();
			const to = place('Fix it', big, 200, 50, 3);
			await flyText(from, () => to);
			const copy = played.filter(({ el }) => el !== to);
			expect((copy[0].el as HTMLElement).style.width).toBe('100px');
			expect(copy.some(({ frames }) => 'fontWeight' in frames[0])).toBe(false);
		});
	});
	it('changes the theme at once where the browser cannot reveal it', () => {
		const change = vi.fn();
		revealFrom(null, change);
		expect(change).toHaveBeenCalledOnce();
	});
});
