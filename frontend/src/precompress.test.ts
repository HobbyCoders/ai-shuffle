import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { gunzipSync } from 'node:zlib';
import { afterEach, expect, it } from 'vitest';
import { MIN_BYTES, precompress } from '../scripts/precompress.mjs';

let build = '';
afterEach(() => rmSync(build, { recursive: true, force: true }));

it('writes gzip copies of both UIs\' larger hashed text files and nothing else', () => {
	build = mkdtempSync(join(tmpdir(), 'precompress-'));
	const text = 'const a = 1;\n'.repeat(MIN_BYTES);
	const files: Record<string, string> = {
		'_app/immutable/chunks/a1.js': text,
		'_app/immutable/assets/a2.css': text,
		'_app/immutable/chunks/small.js': 'export {};',
		'_app/immutable/assets/font.woff2': text,
		// Not content-hashed: a copy could outlive the file it stands for.
		'_app/version.json': text,
		'sw.js': text,
		'mobile/_app/immutable/chunks/b1.js': text,
		'mobile/index.html': text
	};
	for (const [name, content] of Object.entries(files)) {
		mkdirSync(dirname(join(build, name)), { recursive: true });
		writeFileSync(join(build, name), content);
	}

	expect(precompress(build)).toMatchObject({ files: 3, raw: 3 * text.length });

	const copies = readdirSync(build, { recursive: true, encoding: 'utf8' }).filter((name) => name.endsWith('.gz'));
	expect(copies.map((name) => name.replaceAll('\\', '/')).sort()).toEqual([
		'_app/immutable/assets/a2.css.gz', '_app/immutable/chunks/a1.js.gz', 'mobile/_app/immutable/chunks/b1.js.gz'
	]);
	for (const name of copies) expect(gunzipSync(readFileSync(join(build, name))).toString()).toBe(text);
});

it('accepts a desktop-only build', () => {
	build = mkdtempSync(join(tmpdir(), 'precompress-'));
	mkdirSync(join(build, '_app/immutable'), { recursive: true });
	writeFileSync(join(build, '_app/immutable/a.js'), 'x'.repeat(MIN_BYTES));
	expect(precompress(build).files).toBe(1);
});
