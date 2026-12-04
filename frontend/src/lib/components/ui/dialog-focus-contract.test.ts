import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join, posix, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

// Every dialog moves focus in, keeps Tab inside and gives focus back on close.
// The shared primitives in components/ui/ (ConfirmDialog, UniversalModal's
// focus trap) already do that; anything else that declares role="dialog" or
// role="alertdialog" must use the shared trap: `use:focusTrap` or
// `wrapTabWithin(...)` from components/ui/focus-trap.
//
// The allowlist names the dialogs that predate this check. It may only shrink:
// an entry that gains the trap (or no longer declares a dialog) fails below
// until it is removed, and MAX_ALLOWLISTED must drop with it.

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '../../../../..');

const MAX_ALLOWLISTED = 19;
const ALLOWLIST = new Set([
	'frontend/src/lib/components/InstallPrompt.svelte',
	'frontend/src/lib/components/NotificationCenter.svelte',
	'frontend/src/lib/components/PermissionRequest.svelte',
	'frontend/src/lib/components/browser/BrowserPicker.svelte',
	'frontend/src/lib/components/chat/ContextUsageBar.svelte',
	'frontend/src/lib/components/chat/ControlsDock.svelte',
	'frontend/src/lib/components/chat/RunningTasksList.svelte',
	'frontend/src/lib/components/chat/VaultPanel.svelte',
	'frontend/src/lib/components/chat/WorkspaceFolderSelector.svelte',
	'frontend/src/lib/components/git/ChangedFilesPanel.svelte',
	'frontend/src/lib/components/git/GitHeaderActions.svelte',
	'frontend/src/lib/components/layout/ExecutionModeBar.svelte',
	'frontend/src/lib/components/layout/SessionPrList.svelte',
	'frontend/src/lib/components/layout/WorkspaceSelector.svelte',
	'frontend/src/lib/components/layout/sidebar/DesktopUpdateButton.svelte',
	'frontend/src/lib/components/layout/sidebar/SidebarSheet.svelte',
	'frontend/src/lib/components/layout/sidebar/WorkspaceCustomize.svelte',
	'frontend/src/lib/components/terminal/TerminalPanel.svelte',
	'mobile/src/shell/ConnectedWorkerBar.svelte'
]);

// A role attribute in markup: role="dialog", role='alertdialog'. Not data-role,
// nor a `[role="dialog"]` selector.
const STATIC_DIALOG_ROLE = /(?<![\w\-[])role\s*=\s*["']\s*(?:alert)?dialog\b/;
// The start of a role expression: role={...} or role="{...}".
const ROLE_EXPRESSION = /(?<![\w\-[])role\s*=\s*["']?\{/g;
const DIALOG_LITERAL = /['"`](?:alert)?dialog['"`]/;
// Named imports: import { focusTrap, ... } from '<module>'.
const NAMED_IMPORT = /import\s*\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]/g;
// The shared module, as a repo path without extension. `$lib` is
// frontend/src/lib in both the web and the phone build.
const SHARED_TRAP_MODULE = 'frontend/src/lib/components/ui/focus-trap';
const USES_DIRECTIVE = /\buse:focusTrap\b/;
// A call of the imported function: not a declaration, not a method of something else.
const CALLS_WRAP = /(?<!function\s+)(?<![.$])\bwrapTabWithin\s*\(/;

/**
 * A role attribute or prop that can be a dialog: a static role, or an
 * expression (role={...}, role="{...}") with a dialog literal anywhere in it.
 * The expression runs to its balanced closing brace, so nested braces such as
 * `({ selected }) => ...` do not cut it short.
 */
function declaresDialog(source: string): boolean {
	if (STATIC_DIALOG_ROLE.test(source)) return true;
	for (const match of source.matchAll(ROLE_EXPRESSION)) {
		const start = match.index + match[0].length;
		let depth = 1;
		let end = start;
		while (end < source.length && depth > 0) {
			if (source[end] === '{') depth++;
			else if (source[end] === '}') depth--;
			end++;
		}
		if (DIALOG_LITERAL.test(source.slice(start, end))) return true;
	}
	return false;
}

/**
 * The source without comments, so a note about the trap is not the trap.
 * Plain quoted values (`="..."` without an expression) are emptied first, so
 * one like accept="*\/*" or href="https://..." cannot open a comment. The
 * dialog-role check reads the raw source, so it can only over-report.
 */
function withoutComments(source: string): string {
	return source
		.replace(/=\s*"[^"{\n]*"/g, '=""')
		.replace(/=\s*'[^'{\n]*'/g, "=''")
		.replace(/<!--[\s\S]*?-->/g, '')
		.replace(/\/\*[\s\S]*?\*\//g, '')
		.replace(/(^|[^:\\])\/\/.*$/gm, '$1');
}

/** Whether `specifier`, imported by the file at `importer`, is the shared trap module. */
function isSharedTrapModule(specifier: string, importer: string): boolean {
	const resolved = specifier.startsWith('$lib/')
		? `frontend/src/lib/${specifier.slice('$lib/'.length)}`
		: specifier.startsWith('.')
			? posix.join(posix.dirname(importer), specifier)
			: null;
	return resolved?.replace(/\.(ts|js)$/, '') === SHARED_TRAP_MODULE;
}

/**
 * Runtime names imported under their own name from the shared focus-trap
 * module. `type x` and `x as y` specifiers, and other modules, do not count.
 */
function importedTrapNames(code: string, importer: string): Set<string> {
	const names = new Set<string>();
	for (const [, list, specifier] of code.matchAll(NAMED_IMPORT)) {
		if (!isSharedTrapModule(specifier, importer)) continue;
		for (const part of list.split(',')) {
			const name = part.trim();
			if (/^\w+$/.test(name)) names.add(name);
		}
	}
	return names;
}

/** The shared trap applied with the binding it was imported as. */
function usesSharedTrap(source: string, path: string): boolean {
	const code = withoutComments(source);
	const names = importedTrapNames(code, path);
	return (names.has('focusTrap') && USES_DIRECTIVE.test(code)) || (names.has('wrapTabWithin') && CALLS_WRAP.test(code));
}

function isCheckedSource(path: string): boolean {
	return /\.(svelte|ts|js|mjs)$/.test(path) && !/\.(test|spec)\./.test(path);
}

function isSharedPrimitive(path: string): boolean {
	return path.startsWith('frontend/src/lib/components/ui/');
}

function* sourceFiles(dir: string): Generator<string> {
	for (const entry of readdirSync(dir, { withFileTypes: true })) {
		if (entry.isDirectory()) yield* sourceFiles(join(dir, entry.name));
		else if (isCheckedSource(entry.name)) yield join(dir, entry.name);
	}
}

/** Files that declare a dialog without the shared focus trap. */
function untrapped(files: Iterable<[string, string]>): string[] {
	return Array.from(files)
		.filter(([path]) => isCheckedSource(path) && !isSharedPrimitive(path))
		.filter(([path, source]) => declaresDialog(source) && !usesSharedTrap(source, path))
		.map(([path]) => path)
		.sort();
}

function repoSources(): [string, string][] {
	const files: [string, string][] = [];
	for (const root of ['frontend/src', 'mobile/src']) {
		for (const path of sourceFiles(join(repo, root))) {
			files.push([relative(repo, path).split('\\').join('/'), readFileSync(path, 'utf8')]);
		}
	}
	return files;
}

describe('dialog detection', () => {
	const path = 'frontend/src/lib/components/Example.svelte';

	it.each([
		'<div role="dialog" aria-modal="true">',
		"<div role='alertdialog'>",
		'<div\n\trole="dialog"\n>',
		"<div role={open ? 'dialog' : undefined}>",
		'<section role={"alertdialog"}>',
		"<div role=\"{danger ? 'alertdialog' : 'dialog'}\">",
		"<div role={items.some(({ selected }) => selected) ? 'dialog' : 'region'}>",
		"<div role=\"{items.some(({ selected }) => selected) ? 'dialog' : 'region'}\">"
	])('flags an untrapped dialog: %s', (source) => {
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it.each([
		["the same directory's own focus-trap", "import { focusTrap } from './focus-trap';\n<div role=\"dialog\" use:focusTrap>"],
		['a package of the same name', "import { focusTrap } from 'some-package/focus-trap';\n<div role=\"dialog\" use:focusTrap>"]
	])('does not credit a trap imported from %s', (_, source) => {
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it.each([
		['frontend/src/lib/components/Example.svelte', './ui/focus-trap'],
		['frontend/src/lib/components/chat/Example.svelte', '../ui/focus-trap.ts'],
		['mobile/src/shell/Example.svelte', '../../../frontend/src/lib/components/ui/focus-trap'],
		['mobile/src/shell/Example.svelte', '$lib/components/ui/focus-trap']
	])('credits the shared trap imported by %s as %s', (importer, specifier) => {
		const source = `import { focusTrap } from '${specifier}';\n<div role="dialog" use:focusTrap>`;
		expect(untrapped([[importer, source]])).toEqual([]);
	});

	it('still sees a trap after an attribute that looks like a comment opener', () => {
		const source =
			"import { focusTrap } from '$lib/components/ui/focus-trap';\n<input type=\"file\" accept=\"*/*\" />\n<div role=\"dialog\" use:focusTrap>\n<style>/* panel */</style>";
		expect(untrapped([[path, source]])).toEqual([]);
	});

	const importTrap = "import { focusTrap, wrapTabWithin } from '$lib/components/ui/focus-trap';\n";

	it.each([
		'<div role="dialog" use:focusTrap>',
		"<div role=\"dialog\" use:focusTrap={{ initial: '[data-x]' }}>",
		'<div role="dialog" onkeydown={(e) => wrapTabWithin(panel, e)}>'
	])('accepts a dialog that uses the shared trap: %s', (source) => {
		expect(untrapped([[path, importTrap + source]])).toEqual([]);
	});

	it.each([
		['a comment about the trap', importTrap + '<div role="dialog"><!-- TODO: add use:focusTrap --></div>'],
		['a script comment about the trap', importTrap + '// wrapTabWithin(panel, e) later\n<div role="dialog">'],
		['a local function of the same name', 'function wrapTabWithin(node, e) {}\n<div role="dialog">'],
		['the directive without the shared import', '<div role="dialog" use:focusTrap>'],
		[
			'a local wrapTabWithin beside an import of something else',
			"import { focusableWithin } from '$lib/components/ui/focus-trap';\nconst wrapTabWithin = (n, e) => console.log(e);\n<div role=\"dialog\" onkeydown={(e) => wrapTabWithin(panel, e)}>"
		],
		['the directive with only wrapTabWithin imported', "import { wrapTabWithin } from '$lib/components/ui/focus-trap';\n<div role=\"dialog\" use:focusTrap>"],
		[
			'a type-only import beside a call on something else',
			"import { type wrapTabWithin } from '$lib/components/ui/focus-trap';\n<div role=\"dialog\" onkeydown={(e) => keyboard.wrapTabWithin(panel, e)}>"
		],
		['an aliased import used under its alias', "import { focusTrap as trap } from '$lib/components/ui/focus-trap';\n<div role=\"dialog\" use:trap>"]
	])('does not count %s as the shared trap', (_, source) => {
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it.each([
		"panel.closest('[role=\"dialog\"]')",
		'<div role="menu">',
		'<div role="dialogue">',
		"<div role={items.some(({ selected }) => selected) ? 'menu' : 'region'}>",
		'<button data-role="dialog">',
		"import { focusableWithin } from '$lib/components/ui/focus-trap';\n<div role=\"group\">"
	])('ignores what is not a dialog: %s', (source) => {
		expect(untrapped([[path, source]])).toEqual([]);
	});

	it('still sees a dialog after an attribute that looks like a comment opener', () => {
		// accept="*/*" must not swallow the markup up to the next */ in a style block.
		const source = '<input type="file" accept="*/*" />\n<div role="dialog">\n<style>/* panel */</style>';
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it('errs towards flagging a dialog role that sits in a comment', () => {
		expect(untrapped([[path, '<!-- role="dialog" -->']])).toEqual([path]);
	});

	it('does not accept a bare import of the trap as using it', () => {
		const source = "import { focusTrap } from '$lib/components/ui/focus-trap';\n<div role=\"dialog\">";
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it('leaves the shared primitives in components/ui/ to their own tests', () => {
		const primitive = 'frontend/src/lib/components/ui/Example.svelte';
		expect(untrapped([[primitive, '<div role="dialog">']])).toEqual([]);
	});

	it('skips test files', () => {
		expect(untrapped([['frontend/src/lib/Example.test.ts', '<div role="dialog">']])).toEqual([]);
	});
});

describe('dialog focus contract', () => {
	const offenders = untrapped(repoSources());

	it('every dialog outside components/ui/ uses the shared focus trap', () => {
		const unlisted = offenders.filter((path) => !ALLOWLIST.has(path));
		expect(unlisted, 'add use:focusTrap (or use ui/ConfirmDialog) instead of adding to the allowlist').toEqual([]);
	});

	it('the allowlist only names dialogs that still lack the trap', () => {
		const stale = [...ALLOWLIST].filter((path) => !offenders.includes(path));
		expect(stale, 'fixed: remove these from ALLOWLIST and lower MAX_ALLOWLISTED').toEqual([]);
	});

	it('the allowlist never grows', () => {
		expect(MAX_ALLOWLISTED, 'lower MAX_ALLOWLISTED to the allowlist size').toBe(ALLOWLIST.size);
	});
});
