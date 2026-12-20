import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { iconFiles, lucideIcons, rewriteIconImports } from '../scripts/vitest-lucide-icons.js';

const files = iconFiles();
// Vitest runs from frontend/ (iconFiles resolves the package from there too).
const REPO = join(process.cwd(), '..');
const SELF = 'frontend/src/vitest-lucide-icons.test.ts';
// `vi.mock('lucide-svelte', ...)` (or doMock, or an automock), and a mock of one icon's own entry.
const BARREL_MOCK = /vi\.(?:mock|doMock)\(\s*(['"])lucide-svelte\1\s*([,)])/g;
const ICON_MOCK = /vi\.(?:mock|doMock)\(\s*(['"])lucide-svelte\/icons\/([a-z0-9-]+)\1/g;

/** Repo-relative paths of the scripts under dir, outside installed and generated folders. */
function scripts(dir: string): string[] {
	return readdirSync(join(REPO, dir), { withFileTypes: true }).flatMap((entry) => {
		const path = `${dir}/${entry.name}`;
		if (entry.isDirectory()) return entry.name === 'node_modules' || entry.name.startsWith('.') ? [] : scripts(path);
		return entry.isFile() && /\.[cm]?[jt]s$/.test(entry.name) ? [path] : [];
	});
}

/**
 * What a source's barrel mocks stub that components would not see: the rewrite
 * imports each icon from its own entry, so a stubbed name needs that entry mocked
 * too. A barrel mock that names no icon (an automock, a spread) is reported whole.
 */
function bypassedIconMocks(source: string): string[] {
	const entries = new Set([...source.matchAll(ICON_MOCK)].map((match) => match[2]));
	const bypassed: string[] = [];
	for (const match of source.matchAll(BARREL_MOCK)) {
		let factory = '';
		if (match[2] === ',') {
			// The factory runs to the parenthesis that closes the vi.mock call.
			let depth = 1;
			for (let at = match.index + match[0].length; at < source.length && depth > 0; at++) {
				if (source[at] === '(') depth++;
				else if (source[at] === ')') depth--;
				if (depth > 0) factory += source[at];
			}
		}
		const names = [...factory.matchAll(/\b(\w+)\s*:/g)].map((name) => name[1]).filter((name) => files.has(name));
		if (!names.length) bypassed.push('the whole barrel mock');
		bypassed.push(...names.filter((name) => !entries.has(files.get(name)!)));
	}
	return bypassed;
}

describe('lucide icon imports in unit tests', () => {
	it('maps every name the barrel exports to the module the barrel re-exports', async () => {
		// A dynamic import is not rewritten: this loads the real barrel.
		const barrel: Record<string, unknown> = await import('lucide-svelte');
		const icons = Object.keys(barrel).filter((name) => files.has(name));
		// Every icon component the barrel exports has an entry (Icon, icons and the attributes are not icons).
		expect(Object.keys(barrel).filter((name) => !files.has(name)).sort()).toEqual(['Icon', 'defaultAttributes', 'icons']);
		expect(icons.length).toBe(files.size);
		const modules = import.meta.glob('/node_modules/lucide-svelte/dist/icons/*.js');
		for (const name of icons) {
			const entry = modules[`/node_modules/lucide-svelte/dist/icons/${files.get(name)}.js`];
			expect(entry, name).toBeDefined();
			expect(((await entry!()) as { default: unknown }).default, name).toBe(barrel[name]);
		}
		// Loading the whole barrel is the slow path the plugin spares every other test file.
	}, 120_000);

	it('splits named imports, keeping local names and line count, across lines and comments', () => {
		const code = `import { X, Folder as Dir,\n\t// a note\n\tAlertTriangle } from 'lucide-svelte';\nconst a = 1;`;
		expect(rewriteIconImports(code, files)).toBe(
			"import X from 'lucide-svelte/icons/x'; import Dir from 'lucide-svelte/icons/folder'; " +
				"import AlertTriangle from 'lucide-svelte/icons/alert-triangle';\n\n\nconst a = 1;"
		);
		expect(rewriteIconImports(`import { XIcon, LucideCheck } from "lucide-svelte"`, files)).toBe(
			"import XIcon from 'lucide-svelte/icons/x'; import LucideCheck from 'lucide-svelte/icons/check';"
		);
	});

	it('leaves any import it cannot map exactly as written', () => {
		for (const code of [
			"import { X, Icon } from 'lucide-svelte';",
			"import { type IconProps } from 'lucide-svelte';",
			"import type { IconProps } from 'lucide-svelte';",
			"import * as icons from 'lucide-svelte';",
			"import { X } from 'lucide-svelte/icons';",
			"import { NotAnIcon } from 'lucide-svelte';",
			"const lucide = await import('lucide-svelte');"
		]) {
			expect(rewriteIconImports(code, files)).toBe(code);
		}
	});

	it('rewrites components and modules but never a test file or a dependency', () => {
		const transform = lucideIcons().transform;
		const code = "import { X } from 'lucide-svelte';";
		expect(transform(code, '/app/src/lib/components/Thing.svelte')?.code).toBe("import X from 'lucide-svelte/icons/x';");
		expect(transform(code, '/app/src/lib/thing.ts')?.code).toBe("import X from 'lucide-svelte/icons/x';");
		for (const id of ['/app/src/lib/thing.test.ts', '/app/src/routes/page.spec.js', '/app/node_modules/pkg/index.js']) {
			expect(transform(code, id), id).toBeNull();
		}
	});

	it('reports a barrel mock whose stubs the rewrite would bypass', () => {
		const stub = "() => import('./Stub.svelte')";
		const barrel = "vi.mock('lucide-svelte', async () => {\n\tconst { default: icon } = await import('./Stub.svelte');\n\treturn { Loader2: icon, Check: icon };\n});";
		expect(bypassedIconMocks(barrel)).toEqual(['Loader2', 'Check']);
		expect(bypassedIconMocks(`${barrel}\nvi.mock('lucide-svelte/icons/loader-2', ${stub});`)).toEqual(['Check']);
		expect(bypassedIconMocks(`${barrel}\nvi.mock("lucide-svelte/icons/loader-2", ${stub});\nvi.doMock('lucide-svelte/icons/check', ${stub});`)).toEqual([]);
		expect(bypassedIconMocks("vi.mock('lucide-svelte');")).toEqual(['the whole barrel mock']);
		expect(bypassedIconMocks("vi.mock('lucide-svelte', async (original) => ({ ...(await original()) }));")).toEqual(['the whole barrel mock']);
		expect(bypassedIconMocks("vi.mock('lucide-svelte/icons/x', () => ({}));\nimport { X } from 'lucide-svelte';")).toEqual([]);
	});

	it('finds no frontend or mobile test mocking a lucide icon only through the barrel', () => {
		const problems: string[] = [];
		const scanned = ['frontend/src', 'frontend/tests', 'mobile/src', 'mobile/tests'].flatMap(scripts).filter((file) => file !== SELF);
		for (const file of scanned) {
			const source = readFileSync(join(REPO, file), 'utf8');
			const bypassed = source.includes('lucide-svelte') ? bypassedIconMocks(source) : [];
			if (bypassed.length) problems.push(`${file}: also mock lucide-svelte/icons/<name> for ${bypassed.join(', ')}`);
		}
		expect(scanned).toContain('frontend/src/routes/auth-routing.test.ts');
		expect(scanned.some((file) => file.startsWith('mobile/src/'))).toBe(true);
		expect(problems).toEqual([]);
	});
});
