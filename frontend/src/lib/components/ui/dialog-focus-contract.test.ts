import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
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

const MAX_ALLOWLISTED = 22;
const ALLOWLIST = new Set([
	'frontend/src/lib/components/InstallPrompt.svelte',
	'frontend/src/lib/components/NotificationCenter.svelte',
	'frontend/src/lib/components/PermissionRequest.svelte',
	'frontend/src/lib/components/browser/BrowserPicker.svelte',
	'frontend/src/lib/components/chat/ContextUsageBar.svelte',
	'frontend/src/lib/components/chat/ControlsDock.svelte',
	'frontend/src/lib/components/chat/MediaLightbox.svelte',
	'frontend/src/lib/components/chat/MessageActions.svelte',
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
	'frontend/src/lib/components/mcp/McpServerForm.svelte',
	'frontend/src/lib/components/terminal/TerminalPanel.svelte',
	'mobile/src/shell/ConnectedWorkerBar.svelte'
]);

// A role attribute in markup or a role prop: role="dialog", role={'dialog'},
// role="{x ? 'alertdialog' : 'dialog'}". Not data-role, nor a `[role="dialog"]` selector.
const DIALOG_ROLE = /(?<![\w\-[])role\s*=\s*(?:["']\s*(?:alert)?dialog\b|["']?\{[^}]*['"`](?:alert)?dialog['"`])/;
// Named imports from the shared module: import { focusTrap, ... } from '.../focus-trap'.
const TRAP_IMPORT = /import\s*\{([^}]*)\}\s*from\s*['"][^'"]*\/focus-trap(?:\.ts|\.js)?['"]/g;
const USES_DIRECTIVE = /\buse:focusTrap\b/;
// A call of the imported function: not a declaration, not a method of something else.
const CALLS_WRAP = /(?<!function\s+)(?<![.$])\bwrapTabWithin\s*\(/;

/**
 * The source without comments, so a note about the trap is not the trap.
 * Only the trap check uses it: a stripper this simple can over-strip (an
 * attribute like accept="*\/*" opens a block comment), which there can only
 * hide a real trap and fail loudly. The dialog-role check reads the raw
 * source, so it can only over-report.
 */
function withoutComments(source: string): string {
	return source
		.replace(/<!--[\s\S]*?-->/g, '')
		.replace(/\/\*[\s\S]*?\*\//g, '')
		.replace(/(^|[^:\\])\/\/.*$/gm, '$1');
}

/**
 * Runtime names imported under their own name from the shared focus-trap
 * module. `type x` and `x as y` specifiers do not count.
 */
function importedTrapNames(code: string): Set<string> {
	const names = new Set<string>();
	for (const [, list] of code.matchAll(TRAP_IMPORT)) {
		for (const part of list.split(',')) {
			const name = part.trim();
			if (/^\w+$/.test(name)) names.add(name);
		}
	}
	return names;
}

/** The shared trap applied with the binding it was imported as. */
function usesSharedTrap(source: string): boolean {
	const code = withoutComments(source);
	const names = importedTrapNames(code);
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
		.filter(([, source]) => DIALOG_ROLE.test(source) && !usesSharedTrap(source))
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
		"<div role=\"{danger ? 'alertdialog' : 'dialog'}\">"
	])('flags an untrapped dialog: %s', (source) => {
		expect(untrapped([[path, source]])).toEqual([path]);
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
