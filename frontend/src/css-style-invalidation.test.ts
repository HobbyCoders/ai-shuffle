import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// Chromium invalidates styles by what a selector keys on. A class-ATTRIBUTE
// selector followed by a descendant (`[class~="not-prose"] *`) is keyed to
// every class change on every element, and the change restyles that element's
// whole subtree. On a long chat each turn-rail scroll became a full restyle of
// the transcript (~1 s at phone CPU). `.not-prose *` matches the same elements
// through the class index. Likewise an inherited custom property set by a state
// class restyles every descendant when the class flips.

/** CSS without comments: a stylesheet, or a component's <style> blocks. */
function cssOf(path: string): string {
	const source = readFileSync(resolve(process.cwd(), path), 'utf8');
	const css = path.endsWith('.svelte')
		? [...source.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)].map((m) => m[1]).join('\n')
		: source;
	return css.replace(/\/\*[\s\S]*?\*\//g, '');
}

/** Selector lists of every rule whose selector names `needle`. */
function selectorsNaming(css: string, needle: string): string[] {
	return [...css.matchAll(/([^{}]+)\{/g)].map((m) => m[1].trim()).filter((s) => s.includes(needle));
}

// A class-attribute selector with a descendant or universal selector after it.
const SUBTREE_CLASS_ATTRIBUTE = /\[\s*class\s*[~*^$|]?=[^\]]*\]\s*(?:\*|[\s>+~]+[^\s,)])/;

describe('class toggles stay cheap to restyle', () => {
	it('recognises the subtree pattern, and only it', () => {
		expect('.prose :where(p):not(:where([class~="not-prose"] *))').toMatch(SUBTREE_CLASS_ATTRIBUTE);
		expect('[class*="x"] .y').toMatch(SUBTREE_CLASS_ATTRIBUTE);
		expect('[class=x]>p').toMatch(SUBTREE_CLASS_ATTRIBUTE);
		expect('code[class^="language-"]').not.toMatch(SUBTREE_CLASS_ATTRIBUTE);
		expect('pre > code[class^="language-"]').not.toMatch(SUBTREE_CLASS_ATTRIBUTE);
		expect('.prose :where(p):not(:where(.not-prose *))').not.toMatch(SUBTREE_CLASS_ATTRIBUTE);
	});

	it('the prose rules opt out by class, not by the class attribute', () => {
		const prose = selectorsNaming(cssOf('src/app.css'), '.prose');
		expect(prose.join('\n').split('.not-prose *').length - 1).toBeGreaterThanOrEqual(25);
		for (const selector of prose) expect(selector).not.toMatch(SUBTREE_CLASS_ATTRIBUTE);
	});

	it('the turn rail fades its edges without an inherited custom property or a subtree class match', () => {
		const css = cssOf('src/lib/components/chat/TurnNavigator.svelte');
		const stateRules = [...css.matchAll(/\.turn-rail\.can-scroll-[^{]*\{([^}]*)\}/g)].map((m) => m[1]);
		expect(stateRules.length).toBeGreaterThan(0);
		for (const body of stateRules) expect(body).not.toMatch(/--[\w-]+\s*:/);
		for (const selector of selectorsNaming(css, 'turn-')) expect(selector).not.toMatch(SUBTREE_CLASS_ATTRIBUTE);
	});
});
