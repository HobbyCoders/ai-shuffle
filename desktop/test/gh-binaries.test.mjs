import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, readFile, readdir, rm, stat, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { GH_ASSETS, GH_VERSION, ghAsset, installGh } from '../scripts/gh-binaries.mjs';
import { download, extract, findRoot } from '../scripts/build-worker.mjs';
import { validateBundledSymlinks } from '../scripts/bundled-symlinks.mjs';

async function scratch(t) {
	const dir = await mkdtemp(path.join(os.tmpdir(), 'shuffle-gh-test-'));
	t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
	return dir;
}
const digest = (data) => createHash('sha256').update(data).digest('hex');

test('download verifies fresh and cached bytes, refetches corrupt cache, rejects mismatch', async (t) => {
	const dir = await scratch(t);
	const archive = path.join(dir, 'fixture.tar.gz');
	const data = 'verified fixture bytes';
	let calls = 0;
	t.mock.method(globalThis, 'fetch', async () => { calls++; return new Response(data); });
	await download('https://fixture.invalid/archive', archive, digest(data));
	assert.equal(await readFile(archive, 'utf8'), data);
	await download('https://fixture.invalid/archive', archive, digest(data));
	assert.equal(calls, 1);
	await writeFile(archive, 'corrupt cache');
	await download('https://fixture.invalid/archive', archive, digest(data));
	assert.equal(calls, 2);
	await assert.rejects(download('https://fixture.invalid/archive', path.join(dir, 'bad'), '0'.repeat(64)), /checksum mismatch/);
	assert.deepEqual((await readdir(dir)).sort(), ['fixture.tar.gz']);
});

for (const target of Object.keys(GH_ASSETS)) {
	test(`install ${target}: pinned download, only executable/license, manifest and relocatable output`, async (t) => {
		const dir = await scratch(t);
		const [platform, arch] = target.split('-');
		const outDir = path.join(dir, 'worker');
		const cacheDir = path.join(dir, 'cache');
		const binary = platform === 'win32' ? 'gh.exe' : 'gh';
		const entry = await installGh({ platform, arch, outDir, cacheDir, findRoot,
			download: async (url, dest, sha256) => {
				const pin = ghAsset(platform, arch);
				assert.equal(url, pin.url);
				assert.equal(dest, path.join(cacheDir, pin.name));
				assert.equal(sha256, pin.sha256);
			},
			extract: async (_archive, staging, strip) => {
				assert.equal(strip, 0);
				// Windows archives can have no wrapping directory; tar/macOS wrap.
				const root = platform === 'win32' ? staging : path.join(staging, 'gh-release');
				await mkdir(path.join(root, 'bin'), { recursive: true });
				await writeFile(path.join(root, 'bin', binary), 'gh fixture');
				await writeFile(path.join(root, 'LICENSE'), 'MIT license fixture');
				await writeFile(path.join(root, 'README.md'), 'not shipped');
			}
		});
		assert.equal(await readFile(path.join(outDir, entry.binary), 'utf8'), 'gh fixture');
		assert.equal(await readFile(path.join(outDir, entry.license), 'utf8'), 'MIT license fixture');
		assert.deepEqual((await readdir(path.join(outDir, 'bin'))).sort(), [binary, 'gh-LICENSE'].sort());
		assert.equal(entry.version, GH_VERSION);
		assert.equal(entry.sha256, ghAsset(platform, arch).sha256);
		assert.equal(entry.archive, ghAsset(platform, arch).name);
		assert.equal(entry.source, 'cli/cli');
		assert.deepEqual(await readdir(cacheDir), []); // staging gone
		// File modes are a property of the build host, not the target archive.
		if (process.platform !== 'win32' && platform !== 'win32') assert.equal((await stat(path.join(outDir, entry.binary))).mode & 0o777, 0o755);
		await validateBundledSymlinks(outDir, platform);
	});
}
