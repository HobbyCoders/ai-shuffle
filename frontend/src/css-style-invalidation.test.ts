import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative, resolve } from 'node:path';

// Chromium invalidates styles by what a selector keys on. A selector on the
// class ATTRIBUTE (`[class~="not-prose"] *`) is keyed to every class change on
// every element, so toggling a class anywhere restyles that element's whole
// subtree. On a long chat that turned each turn-rail scroll into a full restyle
// of the transcript (~1 s at phone CPU). `.not-prose *` matches the same
// elements through the class index. Likewise an inherited custom property set by
// a state class restyles every descendant when the class flips.
const roots = [resolve(process.cwd(), 'src'), resolve(process.cwd(), '../mobile/src')];

function walk(dir: string, out: string[] = []): string[] {
	for (const name of readdirSync(dir)) {
		if (name === 'node_modules' || name.startsWith('.')) continue;
		const path = join(dir, name);
		if (statSync(path).isDirectory()) walk(path, out);
		else if (/\.(css|svelte)$/.test(name)) out.push(path);
	}
	return out;
}

/** The CSS a file ships: a stylesheet, or a component's <style> blocks, without comments. */
function cssOf(path: string): string {
	const source = readFileSync(path, 'utf8');
	const css = path.endsWith('.svelte')
		? [...source.matchAll(/<style[^>]*>([\s\S]*?)<\/style>/g)].map((m) => m[1]).join('\n')
		: source;
	return css.replace(/\/\*[\s\S]*?\*\//g, '');
}

const sheets = roots.flatMap((root) => walk(root)).map((path) => ({ path, css: cssOf(path) }));

describe('styles keep class toggles cheap to restyle', () => {
	it('scans app.css and component styles (so the scan is looking in the right place)', () => {
		const names = sheets.map(({ path }) => relative(process.cwd(), path));
		expect(names).toContain(join('src', 'app.css'));
		expect(names).toContain(join('src', 'lib', 'components', 'chat', 'TurnNavigator.svelte'));
		expect(sheets.find(({ path }) => path.endsWith('app.css'))?.css).toContain('.not-prose *');
	});

	it.each(sheets.map(({ path, css }) => [relative(process.cwd(), path), css]))(
		'%s selects classes with class selectors, not the class attribute',
		(_path, css) => {
			expect(css).not.toMatch(/\[\s*class\s*[~*^$|]?=/);
		}
	);

	it('the turn rail fades its edges without toggling an inherited custom property', () => {
		const rail = sheets.find(({ path }) => path.endsWith('TurnNavigator.svelte'))!.css;
		const stateRules = [...rail.matchAll(/\.turn-rail\.can-scroll-[^{]*\{([^}]*)\}/g)].map((m) => m[1]);
		expect(stateRules.length).toBeGreaterThan(0);
		for (const body of stateRules) expect(body).not.toMatch(/--[\w-]+\s*:/);
	});
});
