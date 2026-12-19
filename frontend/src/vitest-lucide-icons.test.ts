import { describe, expect, it } from 'vitest';
import { iconFiles, lucideIcons, rewriteIconImports } from '../scripts/vitest-lucide-icons.js';

const files = iconFiles();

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
});
