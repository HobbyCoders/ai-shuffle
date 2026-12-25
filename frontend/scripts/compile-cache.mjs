/**
 * Compiled Svelte components on disk, for `npm run build:cached` only.
 *
 * Most of a UI build is the Svelte compiler, run on nearly the same components
 * for the desktop and the phone app and again in every later build. This plugin
 * wraps the compile function of vite-plugin-svelte. Preprocessing, bundling and
 * everything else still run each time.
 *
 * An entry is found by a hash of everything the compiler reads (`cacheKey`), so
 * a changed input is a different entry: nothing is ever invalidated or updated.
 * Any doubt (an unreadable or damaged entry, an option that cannot be hashed, an
 * output that names this checkout's folder) means compiling as usual.
 *
 * The entries live in the clone's Git folder: every worktree shares them, they
 * go away with the clone, and Git, Docker and the packagers never see them.
 * Deleting the folder is always safe.
 */
import { execFileSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, readdirSync, renameSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

/** Raise when an entry's content or meaning changes. */
const FORMAT = 1;
const DAY = 24 * 60 * 60 * 1000;
const MAX_AGE = 14 * DAY;
const MAX_BYTES = 512 * 1024 * 1024;
/** What turns a component into code. The installed lockfile covers their dependencies. */
const COMPILER_PACKAGES = ['svelte', '@sveltejs/vite-plugin-svelte', 'esrap'];

const FRONTEND = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const CHECKOUT = resolve(FRONTEND, '..');

/** @param {string[]} parts */
function sha256(...parts) {
	const hash = createHash('sha256');
	// Lengths keep ['ab', 'c'] and ['a', 'bc'] apart.
	for (const part of parts) hash.update(`${Buffer.byteLength(part)}:`).update(part);
	return hash.digest('hex');
}

/** The shared folder, or undefined outside a Git clone (a source archive). */
export function cacheDir() {
	try {
		const git = execFileSync('git', ['rev-parse', '--git-common-dir'], { cwd: FRONTEND, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] });
		return join(resolve(FRONTEND, git.trim()), 'ui-compile-cache');
	} catch {
		return undefined;
	}
}

/**
 * The installed compiler: npm's record of every installed version, plus the
 * compiler's own files, which also change when someone edits or links them.
 * @param {string} modules
 */
export function toolchain(modules = join(FRONTEND, 'node_modules')) {
	const parts = [readFileSync(join(modules, '.package-lock.json'), 'utf8')];
	for (const name of COMPILER_PACKAGES) {
		const root = join(modules, name);
		parts.push(readFileSync(join(root, 'package.json'), 'utf8'));
		const files = readdirSync(join(root, 'src'), { recursive: true, withFileTypes: true }).filter((entry) => entry.isFile());
		for (const path of files.map((entry) => join(entry.parentPath, entry.name)).sort()) {
			parts.push(path.slice(root.length), readFileSync(path, 'utf8'));
		}
	}
	return sha256(...parts);
}

/**
 * The checkout's path as it can appear inside JSON. It is left out of the key, so
 * worktrees share entries, and an output that contains it is not stored.
 * @param {string} checkout
 */
const spellings = (checkout) => [...new Set([checkout, checkout.replaceAll('\\', '/')])].map((path) => JSON.stringify(path).slice(1, -1));

/**
 * CSS scope names and `<svelte:head>` markers hash the path below the compiler's
 * `rootDir`. Only from the checkout itself is that the same path in every worktree:
 * from any other folder, some component's name comes from the checkout's own path,
 * which the key leaves out.
 * @param {any} options
 * @param {string} checkout
 */
function namesFromCheckout(options, checkout) {
	const rootDir = options.compilerOptions?.rootDir ?? process.cwd();
	return String(rootDir).replaceAll('\\', '/').replace(/\/$/, '') === checkout.replaceAll('\\', '/');
}

/**
 * The entry for one compile, or undefined when an input cannot be hashed.
 * @param {string} tools
 * @param {any} request
 * @param {string} code the preprocessed source
 * @param {any} options
 * @param {any} sourcemap from the original source to `code`
 * @param {string} [checkout]
 */
export function cacheKey(tools, request, code, options, sourcemap, checkout = CHECKOUT) {
	if (options.dynamicCompileOptions || !namesFromCheckout(options, checkout)) return undefined;
	let opaque = false;
	let inputs = JSON.stringify(
		{
			format: FORMAT,
			tools,
			filename: request.filename,
			ssr: request.ssr,
			raw: request.raw,
			emitCss: options.emitCss,
			compilerOptions: options.compilerOptions,
			sourcemap: sourcemap ?? null
		},
		(_, value) => {
			// A function (cssHash, warningFilter) can read anything.
			if (typeof value === 'function' || value instanceof RegExp || value instanceof Map || value instanceof Set) opaque = true;
			return value;
		}
	);
	if (opaque) return undefined;
	for (const path of spellings(checkout)) inputs = inputs.replaceAll(path, '<checkout>');
	return sha256(inputs, code);
}

/**
 * @param {string} dir
 * @param {string} key
 */
export function readEntry(dir, key) {
	try {
		const file = join(dir, key);
		const text = readFileSync(file, 'utf8');
		const end = text.indexOf('\n');
		const body = text.slice(end + 1);
		if (end < 0 || text.slice(0, end) !== sha256(key, body)) return undefined;
		const entry = JSON.parse(body);
		// Mark it as used, at most once a day: `pruneCache` removes idle entries.
		if (Date.now() - statSync(file).mtimeMs > DAY) utimesSync(file, new Date(), new Date());
		return entry;
	} catch {
		return undefined;
	}
}

/**
 * A file that cannot be removed (Windows, still open elsewhere) waits for a later prune.
 * @param {string} path
 */
function remove(path) {
	try {
		rmSync(path, { force: true });
	} catch {}
}

/**
 * Written under another name and renamed, so a reader never sees half an entry.
 * @param {string} dir
 * @param {string} key
 * @param {string} body
 */
export function writeEntry(dir, key, body) {
	const temporary = join(dir, `${key}.${randomUUID()}.tmp`);
	try {
		mkdirSync(dir, { recursive: true });
		writeFileSync(temporary, `${sha256(key, body)}\n${body}`);
		renameSync(temporary, join(dir, key));
	} catch {
		// A full disk, or Windows refusing to replace a file another build has open.
		remove(temporary);
	}
}

/**
 * Drop entries no build used for two weeks, then the longest unused over the size limit.
 * @param {string | undefined} [dir]
 * @param {number} [maxBytes]
 */
export function pruneCache(dir = cacheDir(), maxBytes = MAX_BYTES) {
	if (!dir) return;
	const files = [];
	try {
		for (const name of readdirSync(dir)) {
			const { mtimeMs, size } = statSync(join(dir, name));
			files.push({ path: join(dir, name), idle: Date.now() - mtimeMs, size, temporary: name.endsWith('.tmp') });
		}
	} catch {
		return; // No cache yet, or another build is pruning it.
	}
	let kept = 0;
	for (const file of files.sort((a, b) => a.idle - b.idle)) {
		const keep = file.temporary ? file.idle < DAY : file.idle < MAX_AGE && (kept += file.size) <= maxBytes;
		if (!keep) remove(file.path);
	}
}

/** @typedef {(request: any, code: string, options: any, environment: any, sourcemap: any) => Promise<any>} Compile */

/**
 * Wrap vite-plugin-svelte's compile function.
 * @param {Compile} compile
 * @param {{ dir: string, tools: string, checkout?: string, count?: { cached: number, compiled: number } }} cache
 * @returns {Compile}
 */
export function cachedCompile(compile, { dir, tools, checkout = CHECKOUT, count = { cached: 0, compiled: 0 } }) {
	return async (request, code, options, environment, sourcemap) => {
		const { filename, normalizedFilename, cssId, ssr } = request;
		// vite-plugin-svelte appends this import; its absolute path is the only
		// part of the output that differs between worktrees.
		const cssImport = `\nimport ${JSON.stringify(cssId)};\n`;
		const key = cacheKey(tools, request, code, options, sourcemap, checkout);
		const entry = key && readEntry(dir, key);
		if (entry) {
			count.cached++;
			const { lang, importsCss, compiled } = entry;
			if (importsCss) compiled.js.code += cssImport;
			return { filename, normalizedFilename, cssId, lang, compiled, ssr };
		}

		count.compiled++;
		const result = await compile(request, code, options, environment, sourcemap);
		if (key) {
			const { js, css, warnings } = result.compiled;
			const importsCss = js.code.endsWith(cssImport);
			const body = JSON.stringify({
				lang: result.lang,
				importsCss,
				compiled: { js: { ...js, code: importsCss ? js.code.slice(0, -cssImport.length) : js.code }, css, warnings }
			});
			if (!spellings(checkout).some((path) => body.includes(path))) writeEntry(dir, key, body);
		}
		return result;
	};
}

/**
 * @param {{ dir?: string, modules?: string, checkout?: string }} [folders]
 * @returns {import('vite').Plugin}
 */
export function compileCache({ dir = cacheDir(), modules, checkout = CHECKOUT } = {}) {
	const count = { cached: 0, compiled: 0 };
	return {
		name: 'svelte-compile-cache',
		apply: 'build',
		configResolved: {
			// After vite-plugin-svelte's config plugin sets the function, before its compile plugin reads it.
			order: 'pre',
			handler(config) {
				const { api } = config.plugins.find((plugin) => plugin.name === 'vite-plugin-svelte:config') ?? {};
				const off = (/** @type {string} */ why) => config.logger.warn(`[compile-cache] off, compiling everything: ${why}`);
				if (!dir) return off('not a Git clone');
				if (typeof api?.compileSvelte !== 'function') return off('this vite-plugin-svelte has no compile function to wrap');
				/** @type {Compile | undefined} */
				let cached;
				/** @type {Compile} */
				const compile = api.compileSvelte;
				const start = (/** @type {any} */ options) => {
					if (!namesFromCheckout(options, checkout)) {
						off('the Svelte option rootDir is not the checkout');
						return compile;
					}
					try {
						return cachedCompile(compile, { dir, tools: toolchain(modules), checkout, count });
					} catch (error) {
						off(`cannot tell which compiler is installed (${error})`);
						return compile;
					}
				};
				// Hash the compiler only when something is compiled: SvelteKit also resolves this config in its workers.
				api.compileSvelte = (/** @type {Parameters<Compile>} */ ...args) => (cached ??= start(args[2]))(...args);
			}
		},
		closeBundle() {
			if (count.cached + count.compiled) console.log(`[compile-cache] ${count.cached} components from the cache, ${count.compiled} compiled`);
			count.cached = count.compiled = 0;
		}
	};
}
