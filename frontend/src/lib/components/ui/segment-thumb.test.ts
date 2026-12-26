// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
import { segmentThumb } from './segment-thumb';

let stop: (() => void) | undefined;
afterEach(() => { stop?.(); document.body.innerHTML = ''; });

function mount(html: string) {
	document.body.innerHTML = `<div>${html}</div>`;
	const row = document.body.firstElementChild as HTMLElement;
	[...row.children].forEach((child, i) => Object.defineProperties(child, {
		offsetLeft: { value: 2 + i * 50 }, offsetTop: { value: 2 }, offsetWidth: { value: 50, configurable: true }, offsetHeight: { value: 24 }
	}));
	stop = segmentThumb(row).destroy;
	return row;
}
const x = (row: HTMLElement) => row.style.getPropertyValue('--seg-x');

describe('segmentThumb', () => {
	it('starts on the pressed segment and follows a later pick', async () => {
		const row = mount('<button aria-pressed="true">A</button><button aria-pressed="false">B</button>');
		expect(x(row)).toBe('2px');
		row.children[0].setAttribute('aria-pressed', 'false');
		row.children[1].setAttribute('aria-pressed', 'true');
		await Promise.resolve();
		expect(x(row)).toBe('52px');
	});

	it('follows native radios, whose checked state is not an attribute', () => {
		const row = mount('<label><input type="radio" name="s" checked></label><label><input type="radio" name="s"></label>');
		const second = row.querySelectorAll('input')[1];
		second.checked = true;
		second.dispatchEvent(new Event('change', { bubbles: true }));
		expect(x(row)).toBe('52px');
		expect([...row.children].map((child) => child.hasAttribute('data-seg-on'))).toEqual([false, true]);
	});

	it('follows a choice made in code, which fires no event, by its class', async () => {
		const row = mount('<label class="on"><input type="radio" name="r" checked></label><label><input type="radio" name="r"></label>');
		row.querySelectorAll('input')[1].checked = true;
		row.children[0].classList.remove('on');
		row.children[1].classList.add('on');
		await Promise.resolve();
		expect(x(row)).toBe('52px');
	});

	it('draws no thumb when nothing is chosen', async () => {
		const row = mount('<button aria-pressed="true">A</button>');
		expect(row.hasAttribute('data-seg-thumb')).toBe(true);
		row.children[0].setAttribute('aria-pressed', 'false');
		await Promise.resolve();
		expect(row.hasAttribute('data-seg-thumb')).toBe(false);
	});
});
