import { afterEach, describe, expect, it } from 'vitest';
import { disclosureOpen, disclosureSuccessor, disclosureToggle } from './reader-disclosure';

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

describe('disclosureSuccessor', () => {
	it('is the toggle itself while it stays', () => {
		mount('<button aria-expanded="true"></button>');
		expect(disclosureSuccessor(at('button'))()).toBe(at('button'));
	});

	it('is the fold row that replaces a work log closed from its last line', () => {
		mount('<section class="worklog"><button class="fold" id="end" aria-expanded="true"></button></section>');
		const after = disclosureSuccessor(at('#end'));
		at('.worklog').innerHTML = '<button class="fold" id="closed" aria-expanded="false"></button>';
		expect(after()).toBe(at('#closed'));
	});

	it('is the same run of a live turn, not the first one', () => {
		mount('<section class="worklog"><button class="fold" data-run-fold="0"></button><button class="fold" id="end" data-run-end="1"></button></section>');
		const after = disclosureSuccessor(at('#end'));
		at('#end').outerHTML = '<button class="fold" id="run1" data-run-fold="1"></button>';
		expect(after()).toBe(at('#run1'));
	});
});
