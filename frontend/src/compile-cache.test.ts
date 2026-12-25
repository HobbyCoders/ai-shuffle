// @vitest-environment node
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import { build, type Rolldown } from 'vite';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { usesCache } from '../scripts/build-mobile-ui.mjs';
import { cachedCompile, compileCache, pruneCache, readEntry, toolchain, writeEntry } from '../scripts/compile-cache.mjs';

let root: string;
let dir: string;

beforeEach(() => {
	root = mkdtempSync(join(tmpdir(), 'compile-cache-'));
	dir = join(root, 'cache');
});
afterEach(() => {
	vi.restoreAllMocks();
	rmSync(root, { recursive: true, force: true });
});

describe('with the installed Svelte plugin', () => {
	const app = (files: Record<string, string>, checkout = 'app') => {
		mkdirSync(join(root, checkout), { recursive: true });
		for (const [name, text] of Object.entries(files)) writeFileSync(join(root, checkout, name), text);
	};

	/** The built files, and how many components the cache supplied. */
	async function run(cached: boolean, compilerOptions = {}, modules?: string, name = 'app') {
		const checkout = join(root, name);
		const log = vi.spyOn(console, 'log').mockImplementation(() => {});
		log.mockClear();
		const [{ output }] = (await build({
			root: checkout,
			configFile: false,
			logLevel: 'silent',
			plugins: [svelte({ configFile: false, compilerOptions: { dev: false, rootDir: `${checkout}/`, ...compilerOptions } }), ...(cached ? [compileCache({ dir, modules, checkout })] : [])],
			build: {
				write: false,
				sourcemap: true,
				lib: { entry: 'App.svelte', formats: ['es'], fileName: 'app' },
				rolldownOptions: { external: /^svelte/ }
			}
		})) as Rolldown.RolldownOutput[];
		const files = output.map((file) => [file.fileName, file.type === 'chunk' ? file.code : String(file.source)]);
		return { files, hits: Number(/(\d+) components from the cache/.exec(log.mock.calls.flat().join('\n'))?.[1] ?? 0) };
	}

	it('builds the same files as a clean build, before and after every kind of edit', async () => {
		const App = `<script>import Row from './Row.svelte'; let n = $state(1);</script><h1>{n}</h1><Row/><style>h1 { color: red }</style>`;
		app({ 'App.svelte': App, 'Row.svelte': '<p>one</p><style>p { margin: 0 }</style>' });
		const clean = await run(false);
		expect(await run(true)).toEqual({ ...clean, hits: 0 });
		expect(await run(true)).toEqual({ ...clean, hits: 2 });

		for (const [edit, hits] of [
			[{ 'App.svelte': App.replace('<h1>', '<h1 class="x">') }, 1],
			[{ 'App.svelte': App.replace('$state(1)', '$state(2)') }, 1],
			[{ 'App.svelte': App.replace('red', 'blue') }, 1],
			[{ 'App.svelte': App, 'Row.svelte': '<p>two</p>' }, 1],
			[{ 'Row.svelte': '<p>one</p><style>p { margin: 0 }</style>' }, 2]
		] as const) {
			app(edit);
			expect(await run(true)).toEqual({ ...(await run(false)), hits });
		}
		const kept = { preserveComments: true };
		expect(await run(true, kept)).toEqual({ ...(await run(false, kept)), hits: 0 });
	});

	it.each([
		['the checkout', (checkout: string) => checkout, true],
		['the phone folder', (checkout: string) => join(checkout, 'mobile'), false],
		['a folder above', () => root, false],
		['unset', () => undefined, false]
	])('gives each checkout its own clean output with rootDir = %s', async (_, rootDir, shared) => {
		const clean = [];
		for (const name of ['one', 'two']) {
			app({ 'App.svelte': '<p>shared</p><style>p { margin: 0 }</style>' }, name);
			const options = { rootDir: rootDir(join(root, name)) };
			clean.push(await run(false, options, undefined, name));
			expect(await run(true, options, undefined, name)).toEqual({ ...clean.at(-1), hits: shared && name === 'two' ? 1 : 0 });
		}
		// The clean scope names differ exactly where the cache has to stay out.
		const [one, two] = clean.map(({ files }) => /p\.(svelte-\w+)/.exec(files.join())![1]);
		expect(one === two).toBe(shared);
	});

	it('compiles everything when it cannot tell which compiler is installed', async () => {
		app({ 'App.svelte': '<p>one</p>' });
		const clean = await run(false);
		for (let build = 0; build < 2; build++) expect(await run(true, {}, join(root, 'missing'))).toEqual({ ...clean, hits: 0 });
	});
});

describe('cache entries', () => {
	const compile = vi.fn(async (request: any, code: string) => ({
		lang: 'ts',
		compiled: { js: { code: `js of ${code}\nimport ${JSON.stringify(request.cssId)};\n`, map: null }, css: { code: 'css' }, warnings: [] }
	}));
	const request = (checkout: string) => {
		const filename = `${checkout}/frontend/src/A.svelte`;
		return { filename, normalizedFilename: '/src/A.svelte', cssId: `${filename}?svelte&type=style&lang.css`, ssr: false, raw: false };
	};
	const options = { emitCss: true, compilerOptions: { dev: false, rootDir: '/one/' } };
	/** Compile once in a checkout and say whether the compiler ran. */
	async function once({ code = 'source', checkout = '/one', tools = 'tools', opts = options as any, map = null as any } = {}) {
		compile.mockClear();
		const rootDir = opts.compilerOptions.rootDir.replace('/one', checkout);
		const result = await cachedCompile(compile as any, { dir, tools, checkout })(
			request(checkout), code, { ...opts, compilerOptions: { ...opts.compilerOptions, rootDir } }, undefined, map
		);
		return { ran: compile.mock.calls.length === 1, js: result.compiled.js.code };
	}

	it('is shared by worktrees, each with its own path in the output', async () => {
		expect((await once()).ran).toBe(true);
		const other = await once({ checkout: '/two' });
		expect(other).toEqual({ ran: false, js: 'js of source\nimport "/two/frontend/src/A.svelte?svelte&type=style&lang.css";\n' });
		expect((await once({ checkout: '/two', code: 'other content' })).ran).toBe(true);
		expect((await once()).js).toContain('js of source\nimport "/one/');
	});

	it('compiles again for another compiler, option, folder or source map', async () => {
		await once();
		expect((await once()).ran).toBe(false);
		expect((await once({ tools: 'newer' })).ran).toBe(true);
		expect((await once({ opts: { ...options, emitCss: false } })).ran).toBe(true);
		expect((await once({ opts: { ...options, compilerOptions: { ...options.compilerOptions, dev: true } } })).ran).toBe(true);
		expect((await once({ opts: { ...options, compilerOptions: { ...options.compilerOptions, rootDir: '/one/frontend' } } })).ran).toBe(true);
		expect((await once({ map: { mappings: 'AAAA' } })).ran).toBe(true);
	});

	it('never stores what it cannot describe', async () => {
		const opaque = { ...options, compilerOptions: { ...options.compilerOptions, cssHash: () => 'x' } };
		for (const setup of [{ opts: opaque }, { opts: { ...options, dynamicCompileOptions: () => ({}) } }, { code: '/one/frontend' }]) {
			expect((await once(setup)).ran).toBe(true);
			expect((await once(setup)).ran).toBe(true);
		}
	});

	it('replaces a damaged, truncated, empty or misplaced entry', async () => {
		const good = await once();
		const [name] = readdirSync(dir);
		const text = readFileSync(join(dir, name), 'utf8');
		writeEntry(dir, 'other', text.slice(text.indexOf('\n') + 1));
		const misplaced = readFileSync(join(dir, 'other'), 'utf8');
		for (const bad of [text.replace('source', 'sauce'), text.slice(0, -5), text.slice(0, 20), '', misplaced]) {
			writeFileSync(join(dir, name), bad);
			expect(await once()).toEqual(good);
			expect(readFileSync(join(dir, name), 'utf8')).toBe(text);
		}
	});

	it('still builds when the folder cannot be written', async () => {
		writeFileSync(dir, 'a file, not a folder');
		expect((await once()).ran).toBe(true);
	});

	it('prunes idle entries, then the longest unused over the limit', () => {
		const age = (name: string, days: number) => utimesSync(join(dir, name), new Date(), new Date(Date.now() - days * 86_400_000));
		for (const [name, days] of [['new', 0], ['recent', 2], ['older', 5], ['idle', 20], ['left.tmp', 2]] as const) {
			writeEntry(dir, name, 'x'.repeat(100));
			age(name, days);
		}
		pruneCache(dir, 400);
		expect(readdirSync(dir).sort()).toEqual(['new', 'recent']);
		expect(readEntry(dir, 'new')).toBeUndefined(); // not JSON
		pruneCache(join(dir, 'missing'));
	});
});

it('sees an edited or upgraded compiler', () => {
	const file = (path: string, text: string) => {
		mkdirSync(join(root, path, '..'), { recursive: true });
		writeFileSync(join(root, path), text);
	};
	file('.package-lock.json', '{}');
	for (const name of ['svelte', '@sveltejs/vite-plugin-svelte', 'esrap']) {
		file(`${name}/package.json`, '{}');
		file(`${name}/src/deep/index.js`, '1');
	}
	const seen = [toolchain(root)];
	for (const path of ['.package-lock.json', 'svelte/src/deep/index.js', '@sveltejs/vite-plugin-svelte/package.json', 'esrap/src/deep/index.js']) {
		file(path, 'changed');
		seen.push(toolchain(root));
	}
	expect(new Set(seen).size).toBe(5);
});

it('is off without the flag and on CI', () => {
	expect(usesCache(['--with-frontend', '--cached'], {})).toBe(true);
	expect(usesCache(['--with-frontend'], {})).toBe(false);
	expect(usesCache(['--cached'], { CI: 'true' })).toBe(false);
});
