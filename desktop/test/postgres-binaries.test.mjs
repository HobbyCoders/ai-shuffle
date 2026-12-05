import assert from 'node:assert/strict';
import { test } from 'node:test';
import { cp, mkdir, mkdtemp, readlink, rm, symlink, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {
	parseSha256Sidecar
} from '../scripts/postgres-binaries.mjs';
import { validateBundledSymlinks } from '../scripts/bundled-symlinks.mjs';

async function postgresFixture(t) {
	const scratch = await mkdtemp(path.join(os.tmpdir(), 'shuffle-postgres-links-'));
	t.after(() => rm(scratch, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
	const dir = path.join(scratch, 'postgres');
	await mkdir(path.join(dir, 'lib'), { recursive: true });
	return dir;
}

const symlinkTest = { skip: process.platform === 'win32' };

test('relative PostgreSQL links remain valid after copying and removing staging', symlinkTest, async (t) => {
	const dir = await postgresFixture(t);
	await writeFile(path.join(dir, 'lib', 'libpq.so.5.16'), 'library');
	await symlink('libpq.so.5.16', path.join(dir, 'lib', 'libpq.so.5'));
	await symlink('libpq.so.5', path.join(dir, 'lib', 'libpq.so'));
	await symlink('libpq.so.5.16', path.join(dir, 'lib', 'libpq.5.dylib'));
	await mkdir(path.join(dir, 'bin'));
	await symlink('../lib/libpq.5.dylib', path.join(dir, 'bin', 'client-library'));
	const copied = path.join(path.dirname(dir), 'copied');
	await cp(dir, copied, { recursive: true, verbatimSymlinks: true });
	await rm(dir, { recursive: true, maxRetries: 10, retryDelay: 100 });
	assert.equal(await readlink(path.join(copied, 'lib', 'libpq.so.5')), 'libpq.so.5.16');
	await validateBundledSymlinks(copied);
});

test('absolute PostgreSQL links are rejected even when their target is inside', symlinkTest, async (t) => {
	const dir = await postgresFixture(t);
	const library = path.join(dir, 'lib', 'libpq.so.5.16');
	await writeFile(library, 'library');
	await symlink(library, path.join(dir, 'lib', 'libpq.so.5'));
	await assert.rejects(validateBundledSymlinks(dir), /Bundled symlink is absolute:.*libpq\.so\.5/);
});

test('relative PostgreSQL links escaping to a sibling directory are rejected', symlinkTest, async (t) => {
	const dir = await postgresFixture(t);
	const sibling = path.join(path.dirname(dir), 'postgres-outside');
	await mkdir(sibling);
	await writeFile(path.join(sibling, 'library'), 'library');
	await symlink('../../postgres-outside/library', path.join(dir, 'lib', 'libpq.so.5'));
	await assert.rejects(validateBundledSymlinks(dir), /Bundled symlink resolves outside resource directory/);
});

test('relative PostgreSQL links escaping through a directory link are rejected', symlinkTest, async (t) => {
	const dir = await postgresFixture(t);
	await writeFile(path.join(path.dirname(dir), 'library'), 'library');
	await symlink('..', path.join(dir, 'z-bridge'), 'dir');
	await symlink('../z-bridge/library', path.join(dir, 'lib', 'libpq.so.5'));
	await assert.rejects(validateBundledSymlinks(dir), /Bundled symlink resolves outside resource directory:.*libpq\.so\.5/);
});

test('dangling relative PostgreSQL links are rejected', symlinkTest, async (t) => {
	const dir = await postgresFixture(t);
	await symlink('missing-library', path.join(dir, 'lib', 'libpq.so.5'));
	await assert.rejects(validateBundledSymlinks(dir), { code: 'ENOENT' });
});

test('the sha256 sidecar is read whether bare or in sha256sum form', () => {
	const digest = 'a'.repeat(64);
	assert.equal(parseSha256Sidecar(`${digest}\n`, 'x'), digest);
	assert.equal(parseSha256Sidecar(`${digest.toUpperCase()}  postgresql-16.10.0-x.tar.gz\n`, 'x'), digest);
	assert.throws(() => parseSha256Sidecar('not a digest', 'x'), /no sha256 digest for x/);
	assert.throws(() => parseSha256Sidecar('', 'x'), /no sha256 digest/);
});

test('the Windows release CertUtil sidecar is parsed without bypassing SHA256', () => {
	const name = 'postgresql-16.10.0-x86_64-pc-windows-msvc.tar.gz';
	const digest = 'c49ab81118d409a02e77b131de7d78a648da31ce159d0cca59298a80468f857d';
	const sidecar = `SHA256 hash of ${name}:\r\n${digest}\r\nCertUtil: -hashfile command completed successfully.\r\n`;
	assert.equal(parseSha256Sidecar(sidecar, name), digest);
	for (const invalid of [
		sidecar.replace(name, 'another-file.tar.gz'),
		sidecar.replace('SHA256 hash', 'MD5 hash'),
		sidecar.replace(digest, digest.slice(1)),
		sidecar.replace(digest, `${digest}\r\n${digest}`),
		sidecar.replace('completed successfully.', 'failed.')
	]) assert.throws(() => parseSha256Sidecar(invalid, name), /no sha256 digest/);
});
