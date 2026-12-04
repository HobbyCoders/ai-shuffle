import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative, resolve } from 'node:path';

// Cascade layers are ordered by where each name first appears, and a build
// links an eagerly loaded chunk's stylesheet before the main one (app.css,
// which brings Tailwind's layers). A stylesheet outside app.css that opens a
// `@layer base { … }` block can therefore come first and put base under
// Tailwind's theme layer, whose default --font-sans then beats app.css's
// Inter across the whole app (seen in the phone app). Every such file has to
// restate Tailwind's order before its first layer block.
const ORDER = '@layer properties, theme, base, components, utilities;';
const roots = [resolve(process.cwd(), 'src'), resolve(process.cwd(), '../mobile/src')];
const appCss = resolve(process.cwd(), 'src/app.css');

function walk(dir: string, out: string[] = []): string[] {
	for (const name of readdirSync(dir)) {
		if (name === 'node_modules' || name.startsWith('.')) continue;
		const path = join(dir, name);
		if (statSync(path).isDirectory()) walk(path, out);
		else if (/\.(css|svelte)$/.test(name)) out.push(path);
	}
	return out;
}

const withLayerBlocks = roots
	.flatMap((root) => walk(root))
	.filter((path) => path !== appCss)
	.map((path) => ({ path, css: readFileSync(path, 'utf8') }))
	.filter(({ css }) => /@layer\s+[\w-]+\s*\{/.test(css));

describe('stylesheets with cascade layers keep Tailwind’s layer order', () => {
	it('finds the Settings stylesheet (so the scan is looking in the right place)', () => {
		expect(withLayerBlocks.map(({ path }) => relative(process.cwd(), path))).toContain(
			join('src', 'lib', 'components', 'settings', 'shell', 'settings.css')
		);
	});

	it.each(withLayerBlocks.map(({ path, css }) => [relative(process.cwd(), path), css]))(
		'%s states the full layer order before its first layer block',
		(_path, css) => {
			const order = css.indexOf(ORDER);
			const firstBlock = css.search(/@layer\s+[\w-]+\s*\{/);
			expect(order, `missing "${ORDER}"`).toBeGreaterThan(-1);
			expect(order).toBeLessThan(firstBlock);
		}
	);
});
