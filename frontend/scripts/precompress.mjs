#!/usr/bin/env node
/**
 * Write a gzip copy (`<file>.gz`) next to every larger text asset of both UIs.
 * The worker sends it instead of the raw file when the client accepts gzip
 * (app/static_assets.py), which cuts the first launch's download to about 28%.
 *
 * Last `postbuild` step: build/ then holds the desktop UI and build/mobile the
 * phone UI, so every way a worker gets its UI (Docker, the in-app updater, the
 * prebuilt UI bundle, the desktop app, run_local) carries the copies. The
 * Android offline demo packs mobile/build instead and stays uncompressed.
 *
 * Only `_app/immutable/` is touched. Those names contain a hash of the content,
 * so a copy can never be out of date with the file it stands for.
 *
 * Gzip and not Brotli: browsers offer Brotli only on https and localhost, and
 * on this build its best level saved 16% more than gzip for about 60 times the
 * CPU time, plus a second copy of every file in each release.
 */
import { existsSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';

const TEXT = /\.(?:m?js|css|json|svg)$/;
/** Below about one network packet a copy saves nothing. */
export const MIN_BYTES = 1400;

/**
 * @param {string} build the frontend build directory
 * @returns {{ files: number, raw: number, compressed: number }}
 */
export function precompress(build) {
	const total = { files: 0, raw: 0, compressed: 0 };
	for (const assets of [join(build, '_app', 'immutable'), join(build, 'mobile', '_app', 'immutable')]) {
		// SHUFFLE_SKIP_MOBILE_UI=1 leaves no phone UI.
		if (!existsSync(assets)) continue;
		for (const name of readdirSync(assets, { recursive: true, encoding: 'utf8' })) {
			if (!TEXT.test(name)) continue;
			const path = join(assets, name);
			const data = readFileSync(path);
			if (data.length < MIN_BYTES) continue;
			const compressed = gzipSync(data, { level: 9 });
			if (compressed.length >= data.length) continue;
			writeFileSync(`${path}.gz`, compressed);
			total.files += 1;
			total.raw += data.length;
			total.compressed += compressed.length;
		}
	}
	return total;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
	const started = performance.now();
	const total = precompress(join(dirname(fileURLToPath(import.meta.url)), '..', 'build'));
	if (!total.files) {
		console.error('[precompress] no text assets under build/_app/immutable');
		process.exit(1);
	}
	const mb = (/** @type {number} */ bytes) => (bytes / 1e6).toFixed(1);
	console.log(`[precompress] ${total.files} files, ${mb(total.raw)} MB -> ${mb(total.compressed)} MB gzip in ${Math.round(performance.now() - started)} ms`);
}
