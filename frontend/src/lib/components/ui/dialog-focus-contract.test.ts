import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join, posix, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';

// Every dialog moves focus in, keeps Tab inside and gives focus back on close.
// The shared primitives in components/ui/ (ConfirmDialog, UniversalModal's
// focus trap) already do that; any other component that declares
// role="dialog" or role="alertdialog" must use the shared trap: `use:focusTrap`
// or `wrapTabWithin(...)` from components/ui/focus-trap.
//
// Components are read with the Svelte parser, so comments, strings and nested
// braces cannot fool the check. Only .svelte files declare dialogs; the .ts
// files that mention a dialog role use it as a selector.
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

// The shared module, as a repo path without extension. `$lib` is
// frontend/src/lib in both the web and the phone build.
const SHARED_TRAP_MODULE = 'frontend/src/lib/components/ui/focus-trap';
const DIALOG_ROLES = new Set(['dialog', 'alertdialog']);

type AstNode = { type?: unknown; [key: string]: unknown };

/** Every AST node under `value`, depth first. */
function* nodesIn(value: unknown, seen = new Set<object>()): Generator<AstNode> {
	if (!value || typeof value !== 'object' || seen.has(value)) return;
	seen.add(value);
	if (Array.isArray(value)) {
		for (const item of value) yield* nodesIn(item, seen);
		return;
	}
	const node = value as AstNode;
	if (typeof node.type === 'string') yield node;
	for (const [key, child] of Object.entries(node)) if (key !== 'parent' && key !== 'loc') yield* nodesIn(child, seen);
}

function namesDialogRole(text: string): boolean {
	return text.trim().split(/\s+/).some((token) => DIALOG_ROLES.has(token));
}

/** A string literal (or a template part) that is a dialog role. */
function isDialogLiteral(node: AstNode): boolean {
	if (node.type === 'Literal') return typeof node.value === 'string' && namesDialogRole(node.value);
	if (node.type === 'TemplateElement') return namesDialogRole((node.value as { cooked?: string }).cooked ?? '');
	return false;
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

/** Whether a component declares a dialog without applying the shared focus trap. */
function lacksTrap(path: string, source: string): boolean {
	const ast = parse(source, { modern: true });
	const scripts = [ast.instance?.content, ast.module?.content].filter(Boolean);

	// A role taken from a variable or prop (role={role}, {role}) counts as a
	// dialog when that name is given a dialog role in the script: its
	// initializer, its prop default or an assignment to it, directly or
	// through another such name (`let { role = DEFAULT_ROLE } = $props()`).
	const dialogNames = new Set<string>();
	const nameOf = (node: unknown) => ((node as AstNode | undefined)?.type === 'Identifier' ? String((node as AstNode).name) : null);
	const hasDialogLiteral = (node: unknown) => [...nodesIn(node)].some(isDialogLiteral);
	const namesDialog = (expression: unknown) =>
		hasDialogLiteral(expression) || [...nodesIn(expression)].some((node) => dialogNames.has(nameOf(node) ?? ''));
	const bindings: [string, unknown][] = [];
	for (const node of nodesIn(scripts)) {
		const [target, value] =
			node.type === 'VariableDeclarator' ? [node.id, node.init]
			: node.type === 'AssignmentPattern' || node.type === 'AssignmentExpression' ? [node.left, node.right]
			: [null, null];
		const name = nameOf(target);
		if (name && value) bindings.push([name, value]);
	}
	// Repeat until no name is added, so a chain of names resolves in any order.
	for (let grew = true; grew; ) {
		grew = false;
		for (const [name, value] of bindings) {
			if (!dialogNames.has(name) && namesDialog(value)) {
				dialogNames.add(name);
				grew = true;
			}
		}
	}
	let dialog = false;
	let directive = false;
	for (const node of nodesIn(ast.fragment)) {
		if (node.type === 'UseDirective' && node.name === 'focusTrap') directive = true;
		if (node.type !== 'Attribute' || node.name !== 'role' || node.value === true) continue;
		const parts = (Array.isArray(node.value) ? node.value : [node.value]) as AstNode[];
		for (const part of parts) {
			if (part.type === 'Text' && namesDialogRole(String(part.data))) dialog = true;
			if (part.type === 'ExpressionTag' && namesDialog(part.expression)) dialog = true;
		}
	}
	if (!dialog) return false;

	// Runtime names imported under their own name from the shared module.
	const imported = new Set<string>();
	for (const node of nodesIn(scripts)) {
		if (node.type !== 'ImportDeclaration' || node.importKind === 'type') continue;
		if (!isSharedTrapModule(String((node.source as AstNode).value), path)) continue;
		for (const spec of node.specifiers as AstNode[]) {
			const name = (spec.imported as AstNode | undefined)?.name;
			if (spec.type === 'ImportSpecifier' && spec.importKind !== 'type' && name === (spec.local as AstNode).name) imported.add(String(name));
		}
	}
	const wraps = [...nodesIn([scripts, ast.fragment])].some(
		(node) => node.type === 'CallExpression' && (node.callee as AstNode).type === 'Identifier' && (node.callee as AstNode).name === 'wrapTabWithin'
	);
	return !((imported.has('focusTrap') && directive) || (imported.has('wrapTabWithin') && wraps));
}

function isCheckedSource(path: string): boolean {
	return path.endsWith('.svelte');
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
		.filter(([path, source]) => lacksTrap(path, source))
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
	const script = (body: string) => `<script lang="ts">\n${body}\n</script>\n`;
	const importTrap = script("import { focusTrap, wrapTabWithin } from '$lib/components/ui/focus-trap';\nlet panel: HTMLElement;");

	it.each([
		'<div role="dialog" aria-modal="true"></div>',
		"<div role='alertdialog'></div>",
		'<div\n\trole="dialog"\n></div>',
		"<div role={open ? 'dialog' : undefined}></div>",
		'<section role={"alertdialog"}></section>',
		'<section role={`dialog`}></section>',
		"<div role=\"{danger ? 'alertdialog' : 'dialog'}\"></div>",
		"<div role={items.some(({ selected }) => selected) ? 'dialog' : 'region'}></div>",
		"<div role=\"{items.some(({ selected }) => selected) ? 'dialog' : 'region'}\"></div>",
		"<div role={previewOpen && text.trimEnd().endsWith('}') ? 'dialog' : 'region'}></div>",
		script("let { role = 'dialog' }: { role?: 'dialog' | 'menu' } = $props();") + '<div {role}></div>',
		script("const kind = danger ? 'alertdialog' : 'dialog';") + '<div role={kind}></div>',
		script("let kind = 'region';\n$effect(() => { if (open) kind = 'dialog'; });") + '<div role={kind}></div>',
		script("const DEFAULT_ROLE = 'dialog';\nlet { role = DEFAULT_ROLE } = $props();") + '<div {role}></div>',
		script("let { role = DEFAULT_ROLE } = $props();\nconst DEFAULT_ROLE = BASE;\nconst BASE = 'dialog';") + '<div {role}></div>',
		"{#if open}<Sheet role=\"dialog\" />{/if}"
	])('flags an untrapped dialog: %s', (source) => {
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it.each([
		`<div role="dialog" use:focusTrap></div>`,
		`<div role="dialog" use:focusTrap={{ initial: '[data-x]' }}></div>`,
		`<div bind:this={panel} role="dialog" onkeydown={(e) => wrapTabWithin(panel, e)}></div>`
	])('accepts a dialog that uses the shared trap: %s', (source) => {
		expect(untrapped([[path, importTrap + source]])).toEqual([]);
	});

	it.each([
		['a comment about the trap', importTrap + '<div role="dialog"><!-- TODO: add use:focusTrap --></div>'],
		['a script comment about the trap', script("import { wrapTabWithin } from '$lib/components/ui/focus-trap';\n// wrapTabWithin(panel, e) later") + '<div role="dialog"></div>'],
		['a local function of the same name', script('function wrapTabWithin(node: HTMLElement, e: KeyboardEvent) {}') + '<div role="dialog"></div>'],
		['the directive without the shared import', '<div role="dialog" use:focusTrap></div>'],
		[
			'a local wrapTabWithin beside an import of something else',
			script("import { focusableWithin } from '$lib/components/ui/focus-trap';\nconst wrapTabWithin = (n: unknown, e: unknown) => console.log(e);") +
				'<div role="dialog" onkeydown={(e) => wrapTabWithin(panel, e)}></div>'
		],
		['the directive with only wrapTabWithin imported', script("import { wrapTabWithin } from '$lib/components/ui/focus-trap';") + '<div role="dialog" use:focusTrap></div>'],
		[
			'a type-only import beside a call on something else',
			script("import { type wrapTabWithin } from '$lib/components/ui/focus-trap';") + '<div role="dialog" onkeydown={(e) => keyboard.wrapTabWithin(panel, e)}></div>'
		],
		['an import type declaration', script("import type { focusTrap } from '$lib/components/ui/focus-trap';") + '<div role="dialog" use:focusTrap></div>'],
		['an aliased import used under its alias', script("import { focusTrap as trap } from '$lib/components/ui/focus-trap';") + '<div role="dialog" use:trap></div>'],
		["the same directory's own focus-trap", script("import { focusTrap } from './focus-trap';") + '<div role="dialog" use:focusTrap></div>'],
		['a package of the same name', script("import { focusTrap } from 'some-package/focus-trap';") + '<div role="dialog" use:focusTrap></div>']
	])('does not count %s as the shared trap', (_, source) => {
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it.each([
		['frontend/src/lib/components/Example.svelte', './ui/focus-trap'],
		['frontend/src/lib/components/chat/Example.svelte', '../ui/focus-trap.ts'],
		['mobile/src/shell/Example.svelte', '../../../frontend/src/lib/components/ui/focus-trap'],
		['mobile/src/shell/Example.svelte', '$lib/components/ui/focus-trap']
	])('credits the shared trap imported by %s as %s', (importer, specifier) => {
		const source = script(`import { focusTrap } from '${specifier}';`) + '<div role="dialog" use:focusTrap></div>';
		expect(untrapped([[importer, source]])).toEqual([]);
	});

	it.each([
		['accept="*/*"', '<input type="file" accept="*/*" />'],
		['a MIME wildcard in an expression', "<input type=\"file\" accept={imagesOnly ? 'image/*' : 'video/*'} />"]
	])('still sees a trap after %s and a CSS comment', (_, input) => {
		const source = `${importTrap}${input}\n<div role="dialog" use:focusTrap></div>\n<style>/* panel */</style>`;
		expect(untrapped([[path, source]])).toEqual([]);
	});

	it.each([
		['a selector in the script', script("panel.closest('[role=\"dialog\"]');") + '<div></div>'],
		['a menu', '<div role="menu"></div>'],
		['a near miss', '<div role="dialogue"></div>'],
		['a data attribute', '<button data-role="dialog"></button>'],
		['a role expression without a dialog', "<div role={items.some(({ selected }) => selected) ? 'menu' : 'region'}></div>"],
		[
			'an unrelated script string beside a dynamic non-dialog role',
			script("let { title = 'Could not open the dialog', urgent = false } = $props();\nconst kind = urgent ? 'alert' : 'status';") +
				'<div role={kind}>{title}</div>'
		],
		['a role prop typed with dialog but defaulting to another role', script("let { role = 'menu' }: { role?: 'dialog' | 'menu' } = $props();") + '<div {role}></div>'],
		['a dialog role in a markup comment', '<!-- <div role="dialog"> --><div></div>'],
		['a CSS selector', '<div class="panel"></div>\n<style>.panel[role="dialog"] { inset: 0; }</style>'],
		['an import of something else', script("import { focusableWithin } from '$lib/components/ui/focus-trap';") + '<div role="group"></div>']
	])('ignores what is not a dialog: %s', (_, source) => {
		expect(untrapped([[path, source]])).toEqual([]);
	});

	it('does not accept a bare import of the trap as using it', () => {
		const source = script("import { focusTrap } from '$lib/components/ui/focus-trap';") + '<div role="dialog"></div>';
		expect(untrapped([[path, source]])).toEqual([path]);
	});

	it('leaves the shared primitives in components/ui/ to their own tests', () => {
		const primitive = 'frontend/src/lib/components/ui/Example.svelte';
		expect(untrapped([[primitive, '<div role="dialog"></div>']])).toEqual([]);
	});

	it('reads only components', () => {
		expect(untrapped([['frontend/src/lib/Example.test.ts', '<div role="dialog"></div>']])).toEqual([]);
		expect(untrapped([['frontend/src/lib/example.ts', "el.setAttribute('role', 'dialog');"]])).toEqual([]);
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
