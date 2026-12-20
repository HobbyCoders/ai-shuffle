/**
 * Unit tests only: load each lucide icon a module names, not the whole set.
 *
 * `import { X, Folder } from 'lucide-svelte'` goes through the package's
 * barrel, which re-exports about 1,700 icon components and their aliases. A
 * production build tree-shakes that away, but Vitest evaluates every module
 * the barrel names, once per test file, so each file that renders a component
 * paid for all of them. This rewrites such an import into the package's own
 * per-icon entries (`import X from 'lucide-svelte/icons/x'`, its `./icons/*`
 * export), which are the very modules the barrel re-exports, so a test renders
 * the same components.
 *
 * Names are looked up in the barrel's own export lists (icons, aliases, the
 * Lucide- prefixed and -Icon suffixed names). An import with any other name
 * (`Icon`, `icons`, a type) or another shape is left exactly as written, and
 * so are test files themselves (none imports the barrel).
 *
 * A test that stubs an icon must mock its own entry (`vi.mock('lucide-svelte/icons/x', ...)`):
 * a mock of the barrel alone no longer reaches the components. The plugin's
 * test fails, naming the file, for a barrel mock without those entry mocks.
 */
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';

const PACKAGE = 'lucide-svelte';
const LISTS = ['icons/index.js', 'aliases/aliases.js', 'aliases/prefixed.js', 'aliases/suffixed.js'];
// `export { default as Name } from './file.svelte'` (or '../icons/file.js'),
// with an optional deprecation comment before `default`.
const EXPORT = /export\s*\{\s*(?:\/\*[\s\S]*?\*\/\s*)?default\s+as\s+(\w+)\s*\}\s*from\s*['"][./]*(?:icons\/)?([a-z0-9-]+)\.(?:svelte|js)['"]/g;
// A plain named import of the barrel: `import { A, B as C } from 'lucide-svelte';`
const IMPORT = /import\s*\{([^{}]*)\}\s*from\s*(['"])lucide-svelte\2\s*;?/g;
const NAME = /^(\w+)(?:\s+as\s+(\w+))?$/;
const TEST_FILE = /\.(?:test|spec)\.[cm]?[jt]s(?:\?|$)/;

/** @param {string} [root] where to resolve the package from */
export function iconFiles(root = process.cwd()) {
	const require = createRequire(join(root, 'package.json'));
	// The package exports no package.json; one icon entry locates its dist/.
	const dist = dirname(dirname(require.resolve(`${PACKAGE}/icons/x`)));
	/** @type {Map<string, string>} */
	const files = new Map();
	for (const list of LISTS) {
		for (const [, name, file] of readFileSync(join(dist, list), 'utf8').matchAll(EXPORT)) files.set(name, file);
	}
	if (files.size < 1000) throw new Error(`${PACKAGE}: read only ${files.size} icon exports; its layout changed`);
	return files;
}

/**
 * The code with every rewritable lucide-svelte import split into per-icon imports.
 * @param {string} code
 * @param {Map<string, string>} files
 */
export function rewriteIconImports(code, files) {
	return code.replace(IMPORT, (/** @type {string} */ statement, /** @type {string} */ list) => {
		const specifiers = list.split(',').map((part) => part.replace(/\/\/[^\n]*|\/\*[\s\S]*?\*\//g, '').trim()).filter(Boolean);
		const imports = [];
		for (const specifier of specifiers) {
			const match = NAME.exec(specifier);
			if (!match || !files.has(match[1])) return statement;
			imports.push(`import ${match[2] ?? match[1]} from '${PACKAGE}/icons/${files.get(match[1])}';`);
		}
		// Keep the statement's line count so later lines (and stack traces) stay put.
		return imports.length ? imports.join(' ') + '\n'.repeat(statement.split('\n').length - 1) : statement;
	});
}

/** The Vite plugin for vitest.config.ts. */
export function lucideIcons() {
	/** @type {Map<string, string> | undefined} */
	let files;
	return {
		name: 'vitest-lucide-icons',
		enforce: /** @type {const} */ ('pre'),
		/** @param {string} code @param {string} id */
		transform(code, id) {
			// Test files are left alone: their strings may hold import text as data.
			if (id.includes('/node_modules/') || TEST_FILE.test(id) || !code.includes(PACKAGE)) return null;
			files ??= iconFiles();
			const rewritten = rewriteIconImports(code, files);
			return rewritten === code ? null : { code: rewritten, map: null };
		}
	};
}
