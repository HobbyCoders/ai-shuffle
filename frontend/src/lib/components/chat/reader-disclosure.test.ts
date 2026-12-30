import { afterEach, describe, expect, it, vi } from 'vitest';
import { disclosureControl, disclosureEdge, disclosureOpen, disclosureToggle } from './reader-disclosure';

function mount(html: string): HTMLElement {
	document.body.innerHTML = `<main>${html}</main>`;
	return document.querySelector('main')!;
}
const at = (selector: string) => document.querySelector<HTMLElement>(selector)!;
afterEach(() => document.body.replaceChildren());

describe('disclosureToggle', () => {
	it('finds the control from anything inside it, and reads its state', () => {
		const root = mount('<button aria-expanded="true"><i></i></button><details open><summary><b></b></summary></details>');
		expect(disclosureToggle(at('i'), root)).toBe(at('button'));
		expect(disclosureOpen(at('button'))).toBe(true);
		expect(disclosureToggle(at('b'), root)).toBe(at('summary'));
		expect(disclosureOpen(at('summary'))).toBe(true);
		at('details').removeAttribute('open');
		expect(disclosureOpen(at('summary'))).toBe(false);
	});

	it('ignores menus, plain buttons and controls outside the transcript', () => {
		const root = mount('<button id="menu" aria-haspopup="menu" aria-expanded="false"></button><button id="copy"></button>');
		expect(disclosureToggle(at('#menu'), root)).toBeNull();
		expect(disclosureToggle(at('#copy'), root)).toBeNull();
		document.body.insertAdjacentHTML('beforeend', '<button id="out" aria-expanded="false"></button>');
		expect(disclosureToggle(at('#out'), root)).toBeNull();
	});
});

describe('disclosureEdge', () => {
	const place = (selector: string, top: number, bottom = top + 30) =>
		vi.spyOn(at(selector), 'getBoundingClientRect').mockReturnValue({ top, bottom } as DOMRect);

	it('is the top of the pressed control while it stays', () => {
		mount('<button aria-expanded="true"></button>');
		place('button', 40);
		expect(disclosureEdge(at('button'))()).toBe(40);
	});

	it('is the fold row that replaces a work log header', () => {
		mount('<section class="worklog"><button class="fold" id="head" data-fold-header aria-expanded="true"></button></section>');
		const edge = disclosureEdge(at('#head'));
		at('.worklog').innerHTML = '<button class="fold" id="closed" aria-expanded="false"></button>';
		place('#closed', 70);
		expect(edge()).toBe(70);
	});

	it('is the fold a closed row goes behind', () => {
		mount('<section class="worklog"><button class="fold" id="turn" aria-expanded="false"></button><div id="row"><button id="thought" aria-expanded="true"></button></div></section>');
		place('#thought', 120);
		place('#turn', 80);
		const edge = disclosureEdge(at('#thought'));
		expect(edge()).toBe(120);
		at('#row').hidden = true;
		expect(edge()).toBe(80);
	});

	it('is the fold of its own run for a row closed in a live turn, not the first one', () => {
		mount('<section class="worklog"><button class="fold" data-run-fold="0"></button><button class="fold" id="own" data-run-fold="1"></button><div id="row" data-row-run="1"><button id="thought" aria-expanded="true"></button></div></section>');
		place('#own', 60);
		const edge = disclosureEdge(at('#thought'));
		const control = disclosureControl(at('#thought'));
		expect(control()).toBe(at('#thought'));
		at('#row').remove();
		expect(edge()).toBe(60);
		expect(control()).toBe(at('#own'));
	});

	it('is the end of a finished log closed from its last line, so the reply above stays', () => {
		mount('<section class="worklog"><button class="fold" data-fold-header aria-expanded="true"></button><button class="fold" id="end" aria-expanded="true"></button></section>');
		place('.worklog', -900, 500);
		expect(disclosureEdge(at('#end'))()).toBe(500);
	});

	it('is the same run of a live turn, not the first one', () => {
		mount('<section class="worklog"><button class="fold" data-run-fold="0"></button><button class="fold" id="end" data-run-end="1" aria-expanded="true"></button></section>');
		const edge = disclosureEdge(at('#end'));
		at('#end').outerHTML = '<button class="fold" id="run1" data-run-fold="1"></button>';
		place('#run1', 90);
		expect(edge()).toBe(90);
	});
});
