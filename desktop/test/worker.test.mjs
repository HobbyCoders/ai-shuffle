import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import http from 'node:http';
import { tmpdir } from 'node:os';
import net from 'node:net';
import path from 'node:path';
import { test } from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const { resolveRuntime, buildWorkerEnv, fetchHealth, attachTokenHash, isProcessAlive, readWorkerProcessRecord, requestBrowserHandoff, WorkerSupervisor, ATTACH_ANY_ENV} = require('../dist/main/worker.js');
const { writePrivateFile } = require('../dist/main/private-file.js');
const { readProcessIdentity } = require('../dist/main/process-identity.js');
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function fakeBundle(root, platform) {
	const python = platform === 'win32' ? path.join(root, 'python', 'python.exe') : path.join(root, 'python', 'bin', 'python3');
	await mkdir(path.dirname(python), { recursive: true });
	await writeFile(python, '');
	await mkdir(path.join(root, 'server', 'app'), { recursive: true });
	await writeFile(path.join(root, 'server', 'app', 'main.py'), '');
	await writeFile(path.join(root, 'manifest.json'), JSON.stringify({ stub: false, python: { version: '3.12.14' } }));
	return python;
}

test('bundled gh precedes host gh and shares the worker config in agent commands', { skip: process.platform === 'win32' }, async () => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-worker-gh-'));
	try {
		await fakeBundle(path.join(dir, 'worker'), process.platform);
		const runtime = resolveRuntime({ packaged: true, resourcesPath: dir, repoDir: '/nowhere' });
		const bundledBin = path.join(runtime.root, 'bin');
		const hostBin = path.join(dir, 'host-bin');
		for (const [bin, label] of [[bundledBin, 'bundled'], [hostBin, 'host']]) {
			await mkdir(bin, { recursive: true });
			await writeFile(path.join(bin, 'gh'), `#!/bin/sh\nprintf '${label}:%s\\n' "$GH_CONFIG_DIR"\n`, { mode: 0o755 });
		}
		const config = path.join(dir, 'gh-config');
		const env = buildWorkerEnv({ runtime, port: 8000, dataDir: dir, envFile: path.join(dir, 'unused'),
			baseEnv: { PATH: hostBin, GH_CONFIG_DIR: config } });
		const command = spawnSync('gh', ['--version'], { env, encoding: 'utf8' });
		assert.equal(command.status, 0, command.stderr);
		assert.equal(command.stdout.trim(), `bundled:${config}`);
		const repoEnv = buildWorkerEnv({ runtime: { ...runtime, mode: 'repo', nodeBinDir: null }, port: 8000,
			baseEnv: { PATH: hostBin, GH_CONFIG_DIR: config } });
		assert.ok(!repoEnv.PATH.split(':').includes(bundledBin));
	} finally {
		await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
	}
});

test('resolveRuntime uses the repository venv in development', async () => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-repo-'));
	try {
		assert.match(resolveRuntime({ packaged: false, resourcesPath: '/x', repoDir: dir, platform: 'linux', env: {} }).error, /no venv/);
		await mkdir(path.join(dir, 'venv', 'bin'), { recursive: true });
		await writeFile(path.join(dir, 'venv', 'bin', 'python'), '');
		assert.match(resolveRuntime({ packaged: false, resourcesPath: '/x', repoDir: dir, platform: 'linux', env: {} }).error, /frontend build/);
		await mkdir(path.join(dir, 'app', 'static'), { recursive: true });
		await writeFile(path.join(dir, 'app', 'static', 'index.html'), '');
		const runtime = resolveRuntime({ packaged: false, resourcesPath: '/x', repoDir: dir, platform: 'linux', env: {} });
		assert.equal(runtime.mode, 'repo');
		assert.equal(runtime.serverDir, dir);
		assert.equal(runtime.nodeBinDir, null);
	} finally {
		await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
	}
});

test('buildWorkerEnv reports the signed source release version and never an inherited one (#365)', () => {
	const runtime = { mode: 'bundled', root: '/runtime', python: '/runtime/python/bin/python3', serverDir: '/app/server', nodeBinDir: null };
	const baseEnv = { PATH: '/bin', APP_VERSION: '9.9.9', app_version: '9.9.9', VERSION: '8.8.8', Version: '8.8.8', APP_VERSION_NOTE: 'kept' };
	for (const platform of ['win32', 'linux', 'darwin']) {
		const source = buildWorkerEnv({ runtime, port: 8000, platform, baseEnv, appVersion: '1.0.2-dev.337+ga48a61d' });
		assert.equal(source.APP_VERSION, '1.0.2-dev.337+ga48a61d', platform);
		// The installer's built-in build sets none: the backend falls back to app.__version__.
		const baseline = buildWorkerEnv({ runtime, port: 8000, platform, baseEnv });
		assert.equal(baseline.APP_VERSION, undefined, platform);
		for (const env of [source, baseline]) {
			for (const key of ['app_version', 'VERSION', 'Version']) assert.equal(env[key], undefined, `${platform}: inherited ${key} must not set the worker version`);
			assert.equal(env.APP_VERSION_NOTE, 'kept', 'only the exact version variables are dropped');
		}
	}
	assert.equal(baseEnv.APP_VERSION, '9.9.9', 'must not mutate the parent environment');
});

test('buildWorkerEnv preserves non-DB settings and drops ALL inherited DB settings case-insensitively', async () => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-worker-'));
	try {
		await fakeBundle(path.join(dir, 'worker'), 'win32');
		const runtime = resolveRuntime({ packaged: true, resourcesPath: dir, repoDir: '/nowhere', platform: 'win32' });
		const env = buildWorkerEnv({
			runtime,
			dataDir: 'C:\\data',
			port: 8000,
			envFile: 'C:\\data\\.env',
			platform: 'win32',
			baseEnv: { Path: 'C:\\Windows', POSTGRES_HOST: 'leak', DATABASE_URL: 'leak', database_password: 'leak', DATABASE_POOL_SIZE: 'leak', PGPASSWORD: 'leak', PGHOST: 'leak', Postgres_Port: 'leak', PYTHONPATH: 'leak', HOME: 'h', CORS_ORIGINS: 'retained', WORKSPACE_DIR: 'retained-workspace', SECRET_KEY: 'retained-test-key' }
		});
		assert.equal(env.LOCAL_MODE, 'true');
		assert.equal(env.HOST, '127.0.0.1');
		assert.equal(env.PORT, '8000');
		assert.equal(Object.keys(env).some((key) => /^(DATABASE_|POSTGRES_|PG)/i.test(key)), false);
		assert.equal(env.DATA_DIR, 'C:\\data');
		assert.equal(env.WORKSPACE_DIR, 'retained-workspace');
		assert.equal(env.SECRET_KEY, 'retained-test-key');
		assert.equal(env.CORS_ORIGINS, 'retained');
		assert.equal(env.SHUFFLE_DESKTOP_PROTECTED_PORT, '8001');
		assert.equal(env.SHUFFLE_DESKTOP_ISOLATED, '0');
		assert.equal(env.SHUFFLE_PROTECTED_PORT, '8001');
		assert.equal(env.SHUFFLE_LAN_PORT, '8003');
		const isolated = buildWorkerEnv({ runtime, port: 18080, protectedPort: 18081, isolated: true, baseEnv: { shuffle_desktop_isolated: '0', shuffle_protected_port: '8001' } });
		assert.equal(isolated.SHUFFLE_LAN_PORT, '18083');
		// An inherited value (off, 0 or a port) wins; an empty one means the default.
		for (const [value, expected] of [['off', 'off'], ['0', '0'], [' 9100 ', '9100'], ['', '8003'], ['  ', '8003']]) {
			const lanEnv = buildWorkerEnv({ runtime, port: 8000, baseEnv: { shuffle_lan_port: value } });
			assert.equal(lanEnv.SHUFFLE_LAN_PORT, expected);
			assert.equal(lanEnv.shuffle_lan_port, undefined);
		}
		assert.equal(isolated.SHUFFLE_DESKTOP_ISOLATED, '1');
		assert.equal(isolated.SHUFFLE_PROTECTED_PORT, '18081');
		assert.equal(isolated.shuffle_desktop_isolated, undefined);
		assert.equal(env.PYTHONPATH, runtime.serverDir);
		assert.equal(isolated.SHUFFLE_DESKTOP_PROTECTED_PORT, '18081');
		const repo = buildWorkerEnv({ runtime: { ...runtime, mode: 'repo' }, port: 8000 });
		assert.equal(repo.PYTHONPATH, path.join(runtime.serverDir, 'fluid'));
		assert.equal(env.HOME, 'h');
		assert.equal(env.TOOLS_DIR, runtime.toolsDir);
		assert.equal(env.BROWSER_MCP_ENTRY, runtime.browserMcpEntry);
		const parts = env.Path.split(';');
		assert.equal(parts[0], path.dirname(runtime.python));
		assert.equal(parts[1], runtime.nodeBinDir);
		assert.equal(parts[2], path.join(runtime.root, 'bin'));
		assert.equal(parts[3], 'C:\\Windows');
	} finally {
		await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
	}
});

test('D5: the packaged (non-preview) worker runs on the user\'s own home and Claude Code config dir', async () => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-worker-'));
	try {
		for (const platform of ['win32', 'darwin', 'linux']) {
			await fakeBundle(path.join(dir, platform, 'worker'), platform);
			const runtime = resolveRuntime({ packaged: true, resourcesPath: path.join(dir, platform), repoDir: '/nowhere', platform });
			// No profileDir: that is only ever set for preview and isolated builds.
			const plain = buildWorkerEnv({ runtime, port: 8000, dataDir: '/d', envFile: '/d/.env', platform, baseEnv: { PATH: '/bin', HOME: '/home/me', USERPROFILE: 'C:\\Users\\me' } });
			assert.equal(plain.HOME, '/home/me', platform);
			assert.equal(plain.USERPROFILE, 'C:\\Users\\me', platform);
			assert.equal(plain.CLAUDE_CONFIG_DIR, undefined, `${platform}: the CLI falls back to ~/.claude of the real home`);
			const custom = buildWorkerEnv({ runtime, port: 8000, dataDir: '/d', envFile: '/d/.env', platform, baseEnv: { PATH: '/bin', HOME: '/home/me', CLAUDE_CONFIG_DIR: '/home/me/.config/claude' } });
			assert.equal(custom.CLAUDE_CONFIG_DIR, '/home/me/.config/claude', platform);
		}
	} finally {
		await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
	}
});

// --- Supervisor: crash restart, attach identity, orphan cleanup -------------

const posix = process.platform !== 'win32';
const fakeWorker = fileURLToPath(new URL('./helpers/fake-worker.mjs', import.meta.url));

function freePort() {
	return new Promise((resolve, reject) => {
		const server = net.createServer();
		server.once('error', reject);
		server.listen(0, '127.0.0.1', () => {
			const { port } = server.address();
			server.close(() => resolve(port));
		});
	});
}

test('isolated worker prepares redirected Windows AppData before spawning', async (t) => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-profile-'));
	const port = await freePort();
	const protectedPort = await freePort();
	const profileDir = path.join(dir, 'profile');
	const supervisor = new WorkerSupervisor({
		runtime: { mode: 'repo', root: dir, serverDir: dir, python: process.execPath, toolsDir: dir, browserMcpEntry: path.join(dir, 'index.js') },
		logDir: path.join(dir, 'logs'), dataDir: path.join(dir, 'data'), envFile: path.join(dir, 'worker', '.env'),
		profileDir, port, protectedPort, allowAttach: false, baseEnv: process.env,
		postgres: () => ({ host: '127.0.0.1', port: 5432, user: 'fixture', password: 'fixture', database: 'fixture' }),
	});
	t.after(async () => { await supervisor.stop(); await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }); });
	// Node refuses Python's -m switch; no app or database connection is made.
	const state = await supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.equal(existsSync(path.join(profileDir, 'AppData', 'Roaming')), true);
	assert.equal(existsSync(path.join(profileDir, 'AppData', 'Local')), true);
});

/** A runtime whose "python" runs the fake worker; spawns are appended to `log`. */
async function fakeSupervisor(t, extraEnv = {}, options = {}) {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-supervisor-'));
	t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
	const python = path.join(dir, 'python');
	await writeFile(python, '#!/bin/sh\nexec "$FAKE_WORKER_NODE" "$FAKE_WORKER_SCRIPT"\n', { mode: 0o755 });
	await mkdir(path.join(dir, 'server'), { recursive: true });
	const runtime = { mode: 'bundled', root: dir, python, serverDir: path.join(dir, 'server'), nodeBinDir: null, toolsDir: path.join(dir, 'tools'), browserMcpEntry: path.join(dir, 'mcp.js'), manifest: null };
	const log = path.join(dir, 'spawns.log');
	const port = await freePort();
	const protectedPort = await freePort();
	const baseEnv = { PATH: process.env.PATH, FAKE_WORKER_NODE: process.execPath, FAKE_WORKER_SCRIPT: fakeWorker, FAKE_WORKER_LOG: log, ...extraEnv };
	const supervisor = new WorkerSupervisor({
		runtime, logDir: path.join(dir, 'logs'), envFile: path.join(dir, 'worker', '.env'), stateDir: path.join(dir, 'worker'),
		dataDir: path.join(dir, 'data'), port, protectedPort, baseEnv, readyTimeoutMs: 15_000,
		postgres: () => ({ host: '127.0.0.1', port: 5432, user: 'u', password: 'pw', database: 'd' }), ...options
	});
	const states = [];
	const timeline = [];
	const started = Date.now();
	const acknowledged = new Set();
	supervisor.on('state', (state) => {
		states.push(state);
		timeline.push({ ms: Date.now() - started, phase: state.phase, step: state.startupStep, exitCode: state.exitCode });
		if ((extraEnv.FAKE_WORKER_EXIT_AFTER_READY || extraEnv.FAKE_WORKER_FREEZE_FIRST) && state.phase === 'ready' && state.pid && !acknowledged.has(state.pid)) {
			acknowledged.add(state.pid);
			process.kill(state.pid, 'SIGUSR2');
		}
	});
	t.after(async () => { await supervisor.stop().catch(() => {}); });
	const spawns = async () => { try { return (await readFile(log, 'utf8')).trim().split('\n').filter(Boolean); } catch { return []; } };
	const processFile = path.join(dir, 'worker', 'worker-process.json');
	return { dir, port, protectedPort, baseEnv, supervisor, states, timeline, spawns, processFile };
}

function waitFor(supervisor, predicate, timeoutMs = 30_000) {
	return new Promise((resolve, reject) => {
		if (predicate(supervisor.state)) return resolve(supervisor.state);
		const timer = setTimeout(() => { supervisor.off('state', check); reject(new Error(`Timed out waiting for worker state; last ${JSON.stringify(supervisor.state)}`)); }, timeoutMs);
		function check(state) { if (predicate(state)) { clearTimeout(timer); supervisor.off('state', check); resolve(state); } }
		supervisor.on('state', check);
	});
}

/** An in-test stand-in for a worker this app did not start. */
async function foreignWorker(t, port, health) {
	const server = http.createServer((req, res) => {
		res.setHeader('content-type', 'application/json');
		res.end(JSON.stringify(req.url === '/health' ? health : { status: req.url === '/api/v1/network/startup-sync' ? 'synced' : 'ready' }));
	});
	await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve));
	t.after(() => new Promise((resolve) => server.close(resolve)));
	return server;
}

test('a start that fails before the spawn reports failed instead of rejecting or staying starting', async (t) => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-logdir-'));
	t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
	await writeFile(path.join(dir, 'blocker'), '');
	const runtime = { mode: 'bundled', root: dir, python: path.join(dir, 'python'), serverDir: dir, nodeBinDir: null, toolsDir: dir, browserMcpEntry: dir, manifest: null };
	const supervisor = new WorkerSupervisor({
		runtime, logDir: path.join(dir, 'blocker', 'logs'), envFile: path.join(dir, 'worker', '.env'), dataDir: path.join(dir, 'data'),
		port: await freePort(), protectedPort: await freePort(), allowAttach: false,
		postgres: () => ({ host: '127.0.0.1', port: 5432, user: 'u', password: 'pw', database: 'd' })
	});
	const state = await supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.match(state.error, /ENOTDIR|EEXIST|not a directory/i);
	assert.equal(state.pid, null);
});

test('a worker log file that cannot be opened does not crash the app', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	// worker.log is a directory and cannot be rotated away (worker.prev.log is a non-empty directory).
	await mkdir(path.join(f.dir, 'logs', 'worker.log'), { recursive: true });
	await mkdir(path.join(f.dir, 'logs', 'worker.prev.log', 'keep'), { recursive: true });
	assert.equal((await f.supervisor.start()).phase, 'ready');
	assert.ok(f.supervisor.tail().some((line) => line.startsWith('--- worker start')), 'the in-memory tail still records the run');
});

test('DESK-01: a worker that crashes after becoming ready is respawned, twice per five minutes, then reported', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, { FAKE_WORKER_EXIT_AFTER_READY: '300', FAKE_WORKER_SYNC_DELAY_MS: '1000' });
	const started = Date.now();
	const first = await f.supervisor.start();
	assert.equal(first.phase, 'ready', JSON.stringify({
		error: first.error?.replace(/[a-f0-9]{64}/gi, '[redacted]').slice(0, 500), exitCode: first.exitCode,
		elapsedMs: Date.now() - started, timeline: f.timeline,
		fixtureTiming: f.supervisor.tail().filter(line => line.startsWith('fake-worker:')).slice(-10)
	}));
	assert.equal(first.external, false);
	const firstPid = first.pid;
	const failed = await waitFor(f.supervisor, (s) => s.phase === 'failed', 60_000);
	assert.match(failed.error, /keeps stopping unexpectedly/);
	const spawns = await f.spawns();
	assert.equal(spawns.length, 3, `expected the original spawn plus two restarts, got ${spawns.length}`);
	assert.equal(new Set(spawns.map((line) => line.split(' ')[0])).size, 3);
	assert.equal(spawns[0].split(' ')[0], String(firstPid));
	assert.equal(new Set(spawns.map((line) => line.split(' ')[1])).size, 3, 'every spawn gets a fresh attach token');
	const restarting = f.states.filter((s) => s.phase === 'starting' && /restarting it/.test(s.error ?? ''));
	assert.equal(restarting.length, 2);
	// Each restart actually reached ready again (the old early return left the phase stuck at starting).
	assert.equal(f.states.filter((s) => s.phase === 'ready').length, 3);
	assert.equal(f.supervisor.state.pid, null);
	await sleep(2000);
	assert.equal((await f.spawns()).length, 3, 'no further spawn after giving up');
});

test('DESK-01: a ready worker that stops answering without exiting is ended and restarted', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, { FAKE_WORKER_FREEZE_FIRST: '1' }, { livenessIntervalMs: 1000, livenessFailures: 3, healthTotalMs: 800 });
	// The replacement starts a fresh in-memory tail, so collect the lines of both runs.
	const lines = [];
	f.supervisor.on('log', (line) => lines.push(line));
	const first = await f.supervisor.start();
	assert.equal(first.phase, 'ready');
	const restarting = await waitFor(f.supervisor, (s) => s.phase === 'starting' && s.pid === null);
	assert.match(restarting.error, /stopped responding; restarting it/);
	const second = await waitFor(f.supervisor, (s) => s.phase === 'ready');
	assert.notEqual(second.pid, first.pid);
	assert.equal(isProcessAlive(first.pid), false, 'the frozen worker is gone, not left holding the port');
	assert.ok(lines.some((line) => /has not answered 3 checks in a row/.test(line)));
	// The interval runs from one check's start to the next: 1000 ms apart, not
	// 1800 ms (the interval added after each check's 800 ms unanswered wait).
	const arrivals = lines.map((line) => /^fake-worker: silent check at (\d+)ms/.exec(line)).filter(Boolean).map((m) => Number(m[1]));
	assert.equal(arrivals.length, 3, `expected three silent checks, got ${arrivals.join(', ')}`);
	for (let i = 1; i < arrivals.length; i++) {
		const gap = arrivals[i] - arrivals[i - 1];
		assert.ok(gap >= 900 && gap < 1500, `checks ${i} and ${i + 1} started ${gap} ms apart`);
	}
	// The healthy replacement outlives more checks than the limit.
	await sleep(4500);
	assert.equal(f.supervisor.state.phase, 'ready');
	assert.equal(f.supervisor.state.pid, second.pid);
	assert.equal((await f.spawns()).length, 2);
});

test('DESK-01: a worker that answers its liveness check with an error is left running', { skip: !posix }, async (t) => {
	// A revision older than /health/live answers 404: its event loop is alive.
	const f = await fakeSupervisor(t, { FAKE_WORKER_NO_LIVE_ROUTE: '1' }, { livenessIntervalMs: 50, livenessFailures: 2, healthTotalMs: 300 });
	const first = await f.supervisor.start();
	assert.equal(first.phase, 'ready');
	await sleep(1000);
	assert.equal(f.supervisor.state.phase, 'ready');
	assert.equal(f.supervisor.state.pid, first.pid);
	assert.equal((await f.spawns()).length, 1);
});

test('DESK-03: a worker this app did not start is not attached and nothing is spawned', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	await foreignWorker(t, f.port, { status: 'healthy', service: 'ai-shuffle', version: '1.0.0' });
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.equal(state.external, false);
	assert.match(state.error, /Port \d+ is in use by another AI Shuffle worker that this app did not start/);
	assert.match(state.error, /SHUFFLE_DESKTOP_ATTACH_ANY=1/);
	assert.deepEqual(await f.spawns(), []);
	assert.equal(existsSync(f.processFile), false);
});

test('DESK-03: a wrong attach hash is treated like no hash', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	await writePrivateFile(f.processFile, JSON.stringify({ version: 1, pid: null, token: 'a'.repeat(64), port: f.port }));
	await foreignWorker(t, f.port, { status: 'healthy', service: 'ai-shuffle', attach: attachTokenHash('b'.repeat(64)) });
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.match(state.error, /did not start/);
	assert.deepEqual(await f.spawns(), []);
});

test('DESK-03: a matching attach hash proves the worker is ours and it is adopted', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	const token = 'c'.repeat(64);
	await writePrivateFile(f.processFile, JSON.stringify({ version: 1, pid: null, token, port: f.port }));
	await foreignWorker(t, f.port, { status: 'healthy', service: 'ai-shuffle', attach: attachTokenHash(token) });
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'ready');
	assert.equal(state.external, true);
	assert.equal(state.url, `http://127.0.0.1:${f.port}`);
	assert.deepEqual(await f.spawns(), []);
});

test('DESK-03: SHUFFLE_DESKTOP_ATTACH_ANY=1 restores attaching to any local worker', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, { [ATTACH_ANY_ENV]: '1' });
	await foreignWorker(t, f.port, { status: 'healthy', service: 'ai-shuffle', version: '1.0.0' });
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'ready');
	assert.equal(state.external, true);
	assert.deepEqual(await f.spawns(), []);
	// A program that is not an AI Shuffle worker is still refused.
	const g = await fakeSupervisor(t, { [ATTACH_ANY_ENV]: '1' });
	await foreignWorker(t, g.port, { status: 'healthy', service: 'something-else' });
	const other = await g.supervisor.start();
	assert.equal(other.phase, 'failed');
	assert.match(other.error, /in use by another program/);
});

test('DESK-03: the attach token reaches the worker and never leaks in from the parent environment', async (t) => {
	const dir = await mkdtemp(path.join(tmpdir(), 'shuffle-worker-'));
	t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
	await fakeBundle(path.join(dir, 'worker'), 'linux');
	const runtime = resolveRuntime({ packaged: true, resourcesPath: dir, repoDir: '/nowhere', platform: 'linux' });
	const env = buildWorkerEnv({ runtime, port: 8000, baseEnv: { PATH: '/bin', SHUFFLE_DESKTOP_ATTACH_TOKEN: 'inherited', shuffle_desktop_attach_token: 'inherited', SHUFFLE_DESKTOP_LISTENER_TOKEN: 'inherited', shuffle_desktop_listener_token: 'inherited' } });
	assert.equal(env.SHUFFLE_DESKTOP_ATTACH_TOKEN, undefined);
	assert.equal(env.SHUFFLE_DESKTOP_LISTENER_TOKEN, undefined);
	assert.equal(env.shuffle_desktop_listener_token, undefined);
	assert.equal(env.shuffle_desktop_attach_token, undefined);
	assert.equal(attachTokenHash('abc'), 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad');
	assert.equal(await readWorkerProcessRecord(path.join(dir, 'missing.json')), null);
	await writeFile(path.join(dir, 'bad.json'), JSON.stringify({ version: 1, token: 'short' }));
	assert.equal(await readWorkerProcessRecord(path.join(dir, 'bad.json')), null);
});

test('SEC-08: every spawn gets a fresh listener token that the app sends and records privately', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, { SHUFFLE_DESKTOP_LISTENER_TOKEN: 'f'.repeat(64) });
	const state = await f.supervisor.start();
	// The fake worker refuses startup sync without the header, so ready proves the app sent it.
	assert.equal(state.phase, 'ready');
	const [spawn] = await f.spawns();
	const listener = spawn.split(' ')[2];
	assert.match(listener, /^[a-f0-9]{64}$/);
	assert.notEqual(listener, 'f'.repeat(64), 'an inherited token never reaches the worker');
	assert.equal(f.supervisor.listenerToken, listener);
	assert.equal(JSON.stringify(f.supervisor.state).includes(listener), false, 'worker state sent to pages never carries the token');
	assert.equal((await readWorkerProcessRecord(f.processFile)).listener, listener);
	await f.supervisor.stop();
	await f.supervisor.start();
	const second = (await f.spawns())[1].split(' ')[2];
	assert.notEqual(second, listener);
	assert.equal(f.supervisor.listenerToken, second);
});

test('SEC-08: Open in Browser asks the worker for a one-time session URL with the listener token', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	assert.equal(await f.supervisor.browserHandoffUrl(), null, 'nothing before the worker is ready');
	assert.equal((await f.supervisor.start()).phase, 'ready');
	// The fake worker refuses the handoff without the header, so a URL proves the app sent it.
	assert.equal(await f.supervisor.browserHandoffUrl(), `http://127.0.0.1:${f.port}/api/v1/owner/handoff?token=one-time`);
	assert.equal(await requestBrowserHandoff(f.port, null), null, 'no token, no handoff: the plain URL works');
	await assert.rejects(requestBrowserHandoff(f.port, 'e'.repeat(64)), /403/);
});

test('SEC-08: an adopted worker of ours keeps its recorded listener token; a foreign one gets none', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	const token = 'c'.repeat(64);
	const listener = 'd'.repeat(64);
	await writePrivateFile(f.processFile, JSON.stringify({ version: 1, pid: null, token, port: f.port, listener }));
	await foreignWorker(t, f.port, { status: 'healthy', service: 'ai-shuffle', attach: attachTokenHash(token) });
	assert.equal((await f.supervisor.start()).external, true);
	assert.equal(f.supervisor.listenerToken, listener);
	const g = await fakeSupervisor(t, { [ATTACH_ANY_ENV]: '1' });
	await foreignWorker(t, g.port, { status: 'healthy', service: 'ai-shuffle' });
	assert.equal((await g.supervisor.start()).external, true);
	assert.equal(g.supervisor.listenerToken, null);
	await writeFile(path.join(g.dir, 'bad-listener.json'), JSON.stringify({ version: 1, token, listener: 'short' }));
	assert.equal((await readWorkerProcessRecord(path.join(g.dir, 'bad-listener.json'))).listener, undefined);
});

test('DESK-04: an orphaned worker from a previous run is stopped by pid and a fresh one started', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t);
	const token = 'd'.repeat(64);
	const orphan = spawn(process.execPath, [fakeWorker], { env: { ...f.baseEnv, PORT: String(f.port), SHUFFLE_DESKTOP_ATTACH_TOKEN: token }, detached: true, stdio: 'ignore' });
	t.after(() => { try { process.kill(-orphan.pid, 'SIGKILL'); } catch { /* gone */ } });
	const orphanExit = new Promise((resolve) => orphan.once('exit', resolve));
	for (let i = 0; i < 50 && !(await fetchHealth(f.port)).ok; i++) await sleep(100);
	assert.equal((await fetchHealth(f.port)).attach, attachTokenHash(token));
	await writePrivateFile(f.processFile, JSON.stringify({ version: 1, pid: orphan.pid, token, port: f.port, identity: await readProcessIdentity(orphan.pid) }));
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'ready');
	assert.equal(state.external, false, 'the orphan is not adopted');
	assert.notEqual(state.pid, orphan.pid);
	await orphanExit;
	const spawns = await f.spawns();
	assert.equal(spawns.length, 2);
	assert.equal(spawns[0].split(' ')[0], String(orphan.pid));
	assert.equal(spawns[1].split(' ')[0], String(state.pid));
	const record = JSON.parse(await readFile(f.processFile, 'utf8'));
	assert.equal(record.pid, state.pid);
	assert.equal((await fetchHealth(f.port)).attach, attachTokenHash(record.token), 'the record holds the running worker\'s token');
	await f.supervisor.stop();
	assert.equal(f.supervisor.state.phase, 'stopped');
	for (let i = 0; i < 20 && existsSync(f.processFile); i++) await sleep(50);
	assert.equal(existsSync(f.processFile), false, 'a clean stop removes the process record');
});

// --- Supervisor: start-up failures, port collisions, log rotation ----------

/** A server on `port` that answers each request with `reply(req, res)`. */
async function rawServer(t, port, reply) {
	const server = http.createServer(reply);
	await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve));
	t.after(() => new Promise((resolve) => { server.closeAllConnections?.(); server.close(resolve); }));
	return server;
}

const within = (promise, ms, what) => Promise.race([promise, sleep(ms).then(() => { throw new Error(`${what} did not settle within ${ms} ms`); })]);

test('a health reply cut off mid-body resolves as not ok instead of hanging the probe', async (t) => {
	const port = await freePort();
	await rawServer(t, port, (req, res) => {
		res.writeHead(200, { 'content-type': 'application/json', 'content-length': '1000' });
		res.write('{"service":');
		setTimeout(() => req.socket.destroy(), 20);
	});
	const reply = await within(fetchHealth(port), 2000, 'fetchHealth');
	assert.equal(reply.ok, false);
});

test('the protected port held by another program fails the start before anything is spawned', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, {}, { allowAttach: false });
	const holder = net.createServer();
	await new Promise((resolve) => holder.listen(f.protectedPort, '127.0.0.1', resolve));
	t.after(() => new Promise((resolve) => holder.close(resolve)));
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.match(state.error, new RegExp(`Port ${f.protectedPort} is in use by another program`));
	assert.equal(state.pid, null);
	assert.deepEqual(await f.spawns(), []);
	assert.equal(existsSync(f.processFile), false);
	// Once the port is free, a retry starts normally.
	await new Promise((resolve) => holder.close(resolve));
	assert.equal((await f.supervisor.start()).phase, 'ready');
});

test('no embedded database means no spawn and a stated reason', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, {}, { postgres: () => null });
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.match(state.error, /embedded PostgreSQL server is not ready/);
	assert.deepEqual(await f.spawns(), []);
});

test('a worker that exits while starting is reported with its exit code and last output, without a restart', { skip: !posix }, async (t) => {
	const f = await fakeSupervisor(t, { FAKE_WORKER_EXIT_BEFORE_READY: '4' });
	const state = await f.supervisor.start();
	assert.equal(state.phase, 'failed');
	assert.equal(state.exitCode, 4);
	assert.match(state.error, /stopped while starting\. \(exit code 4\)/);
	// The last lines are the worker's own output, not the supervisor's exit marker.
	assert.match(state.error, /fatal: could not parse settings$/);
	assert.doesNotMatch(state.error, /--- worker/);
	await sleep(1800);
	assert.equal((await f.spawns()).length, 1, 'crash restarts are only for a worker that was ready');
	assert.equal(f.states.some((s) => /restarting it/.test(s.error ?? '')), false);
});
