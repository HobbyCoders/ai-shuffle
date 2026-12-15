/**
 * The local worker: where its runtime lives, how it is started, watched and
 * stopped.
 *
 * Packaged builds carry the runtime under resources/worker (see
 * scripts/build-worker.mjs). Development runs fall back to the repository:
 * its venv, its app/ package with a built app/static, and Node from PATH.
 * `SHUFFLE_DESKTOP_WORKER_DIR` points a development run at an assembled
 * runtime instead.
 *
 * The worker is `python -m app.main` in local mode, listening on 127.0.0.1.
 * The app's own protected listener on port 8001 is fixed by the server, so
 * only one worker can run per machine. A worker already answering on the
 * default port is adopted only when it proves it is ours: every spawn gets a
 * random attach token (SHUFFLE_DESKTOP_ATTACH_TOKEN) whose SHA-256 the
 * worker reports in /health, and the token plus pid are kept in a private
 * file so the next launch can tell its own orphan from another user's worker
 * or a Docker container. `SHUFFLE_DESKTOP_ATTACH_ANY=1` restores unverified
 * attaching for developers running a manual worker.
 *
 * Each spawn also gets a fresh listener token (SHUFFLE_DESKTOP_LISTENER_TOKEN,
 * see listener.ts). Only this app's window sends it, so the worker can tell
 * the app apart from any other local process that reaches its loopback port.
 */
import { EventEmitter } from 'node:events';
import { randomBytes } from 'node:crypto';
import { spawn, spawnSync, type ChildProcess } from 'node:child_process';
import { createWriteStream, existsSync, renameSync, type WriteStream } from 'node:fs';
import { promises as fs } from 'node:fs';
import { readProcessIdentity } from './process-identity';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { isManagedConnection, type PostgresConfig } from './settings';
import { writePrivateFile } from './private-file';
import { isListenerToken, LISTENER_HEADER, LISTENER_TOKEN_ENV, newListenerToken } from './listener';
import { attachTokenHash, fetchHealth, isPortFree, isProcessAlive, readWorkerProcessRecord, terminateProcessTree, type HealthReply, type WorkerProcessRecord } from './worker-process';

// The process helpers live in worker-process.ts so the installed launcher can use
// them without importing this module; existing callers still import them from here.
export { attachTokenHash, fetchHealth, HEALTH_MAX_BYTES, HEALTH_TOTAL_TIMEOUT_MS, isPortFree, isProcessAlive, quiesceRecordedWorker, readWorkerProcessRecord, terminateProcessTree } from './worker-process';
export type { HealthReply, WorkerProcessRecord } from './worker-process';

export const DEFAULT_PORT = 8000;
/** Default protected listener; isolated previews may choose another loopback port. */
export const PROTECTED_PORT = 8001;

export interface WorkerRuntime {
	mode: 'bundled' | 'repo';
	/** Directory the runtime was resolved from, for diagnostics. */
	root: string;
	python: string;
	/** Working directory for the server; contains the `app` package. */
	serverDir: string;
	/** Directory prepended to PATH so `node` resolves to the bundled binary; null to use PATH. */
	nodeBinDir: string | null;
	toolsDir: string;
	browserMcpEntry: string;
	manifest: Record<string, unknown> | null;
}

export type WorkerPhase = 'idle' | 'starting' | 'ready' | 'stopping' | 'stopped' | 'failed';

export interface WorkerState {
	phase: WorkerPhase;
	/** syncing: checking other workers; restore-point: copying the database before an update's first start. */
	startupStep?: 'syncing' | 'restore-point';
	syncStatus?: string;
	port: number;
	url: string;
	pid: number | null;
	/** True when the app attached to a worker it did not start. */
	external: boolean;
	error: string | null;
	exitCode: number | null;
	startedAt: string | null;
	logPath: string;
	/** Set when the worker's PATH has no `claude`: how to install it. */
	setupNotice?: string | null;
}

export interface ResolveOptions {
	/** Verified application package selected by the desktop launcher, never an environment override. */
	applicationDir?: string;
	packaged: boolean;
	resourcesPath: string;
	repoDir: string;
	platform?: NodeJS.Platform;
	env?: NodeJS.ProcessEnv;
}

export function resolveRuntime(opts: ResolveOptions): WorkerRuntime | { error: string } {
	const platform = opts.platform ?? process.platform;
	const env = opts.env ?? process.env;
	const bundledRoot = opts.packaged ? path.join(opts.resourcesPath, 'worker') : env.SHUFFLE_DESKTOP_WORKER_DIR ?? null;
	if (bundledRoot) {
		const manifestPath = path.join(bundledRoot, 'manifest.json');
		let manifest: Record<string, unknown> | null = null;
		try {
			manifest = JSON.parse(require('node:fs').readFileSync(manifestPath, 'utf8')) as Record<string, unknown>;
		} catch {
			return { error: `The worker runtime is missing (${manifestPath}). Reinstall the app.` };
		}
		if (manifest.stub) return { error: 'This build of the app was packaged without a worker runtime.' };
		const python = platform === 'win32' ? path.join(bundledRoot, 'python', 'python.exe') : path.join(bundledRoot, 'python', 'bin', 'python3');
		const nodeBinDir = platform === 'win32' ? path.join(bundledRoot, 'node') : path.join(bundledRoot, 'node', 'bin');
		const serverDir = opts.applicationDir ?? path.join(bundledRoot, 'server');
		if (!existsSync(python)) return { error: `The bundled Python is missing (${python}). Reinstall the app.` };
		if (!existsSync(path.join(serverDir, 'app', 'main.py'))) return { error: `The bundled server is missing (${serverDir}). Reinstall the app.` };
		return {
			mode: 'bundled',
			root: bundledRoot,
			python,
			serverDir,
			nodeBinDir,
			toolsDir: path.join(serverDir, 'tools'),
			browserMcpEntry: path.join(serverDir, 'browser-mcp', 'dist', 'index.js'),
			manifest
		};
	}
	// Development runs from a worktree can borrow another checkout's venv and build.
	const repo = env.SHUFFLE_DESKTOP_REPO_DIR || opts.repoDir;
	const python = platform === 'win32' ? path.join(repo, 'venv', 'Scripts', 'python.exe') : path.join(repo, 'venv', 'bin', 'python');
	if (!existsSync(python)) {
		return { error: `Development run: no venv at ${python}. Run \`python run_local.py --setup\` in the repository first, or set SHUFFLE_DESKTOP_WORKER_DIR.` };
	}
	if (!existsSync(path.join(repo, 'app', 'static', 'index.html'))) {
		return { error: `Development run: app/static has no frontend build. Run \`python run_local.py --setup\` in the repository first.` };
	}
	return {
		mode: 'repo',
		root: repo,
		python,
		serverDir: repo,
		nodeBinDir: null,
		toolsDir: path.join(repo, 'tools'),
		browserMcpEntry: path.join(repo, 'browser-mcp', 'dist', 'index.js'),
		manifest: null
	};
}

export interface EnvOptions {
	/** Explicit isolated source profile; never inferred from inherited environment. */
	isolated?: boolean;
	runtime: WorkerRuntime;
	port: number;
	protectedPort?: number;
	envFile: string;
	dataDir: string;
	workspaceDir?: string;
	/** Only set for an isolated preview; isolates inherited CLI credential/config paths. */
	profileDir?: string;
	baseEnv?: NodeJS.ProcessEnv;
	/** Computed by the app, never recovered from a delegated environment snapshot. */
	updatePolicyFile?: string;
	/**
	 * The `version` of the signed source release the worker runs (its verified
	 * release.json), passed as APP_VERSION like the container does. Absent for
	 * the installer's built-in build, which reports app.__version__.
	 */
	appVersion?: string;
	platform?: NodeJS.Platform;
}

/** The worker gets a private descriptor, never database environment variables. */
export function buildWorkerEnv(opts: EnvOptions): NodeJS.ProcessEnv {
	const platform = opts.platform ?? process.platform;
	const base = { ...(opts.baseEnv ?? process.env) };
	// glibc reads this at process startup; preserve any explicit user setting.
	if (platform === 'linux') base.MALLOC_ARENA_MAX ??= '2';
	const sep = platform === 'win32' ? ';' : ':';
	const pathKey = platform === 'win32' ? Object.keys(base).find((k) => k.toLowerCase() === 'path') ?? 'Path' : 'PATH';
	const pathParts = [path.dirname(opts.runtime.python)];
	if (opts.runtime.nodeBinDir) pathParts.push(opts.runtime.nodeBinDir);
	// Like Node, bundled gh precedes host tools; agent subprocesses inherit it.
	if (opts.runtime.mode === 'bundled') pathParts.push(path.join(opts.runtime.root, 'bin'));
	if (base[pathKey]) pathParts.push(base[pathKey] as string);
	// The backend reads its version from APP_VERSION or VERSION (app/core/config.py):
	// only the verified release may set it, never an inherited variable.
	for (const key of Object.keys(base)) {
		if (/^(POSTGRES_|DATABASE_|PG|APP_VERSION$|VERSION$|PYTHONHOME$|PYTHONPATH$|VIRTUAL_ENV$|SHUFFLE_DESKTOP_ISOLATED$|SHUFFLE_PROTECTED_PORT$|SHUFFLE_DESKTOP_PROTECTED_PORT$|SHUFFLE_DESKTOP_ATTACH_TOKEN$|SHUFFLE_DESKTOP_LISTENER_TOKEN$)/i.test(key)) delete base[key];
	}
	// An explicitly inherited LAN port (a number, 0 or off) wins over the default.
	const lanPortKey = Object.keys(base).find((k) => k.toUpperCase() === 'SHUFFLE_LAN_PORT');
	const lanPort = lanPortKey ? String(base[lanPortKey] ?? '').trim() : '';
	if (lanPortKey) delete base[lanPortKey];
	let profile: NodeJS.ProcessEnv = {};
	if (opts.profileDir) {
		// The Claude CLI is the user's own install and runs on the user's own
		// `claude` login, so its config dir stays the host one: an inherited
		// CLAUDE_CONFIG_DIR, else ~/.claude of the real home. Everything else
		// (Fluid settings, app data, other CLIs) stays in the private profile.
		const inheritedKey = (name: string) => Object.keys(base).find((k) => k.toUpperCase() === name);
		const configKey = inheritedKey('CLAUDE_CONFIG_DIR');
		const homeKey = inheritedKey(platform === 'win32' ? 'USERPROFILE' : 'HOME');
		const userClaudeDir = (configKey && base[configKey]) || path.join((homeKey && base[homeKey]) || os.homedir(), '.claude');
		// Case-insensitive removal matters on Windows: do not leave HOME/home
		// aliases or inherited config overrides that point at the stable profile.
		for (const key of Object.keys(base)) {
			if (/^(HOME|USERPROFILE|APPDATA|LOCALAPPDATA|XDG_.*|CLAUDE_CONFIG_DIR|CLAUDE_PROJECTS_DIR|FLUID_PROJECTS_DIR|FLUID_SKILLS_DIR|CODEX_HOME|GH_CONFIG_DIR|INSTANCE_ID|CLUSTER_SECRET|AI_SHUFFLE_ENV_FILE|DATA_DIR|WORKSPACE_DIR|SHUFFLE_.*DIR|.*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN)|ADMIN_PASSWORD|SECRET_KEY)$/i.test(key)) delete base[key];
		}
		profile = {
			HOME: opts.profileDir, USERPROFILE: opts.profileDir, CHROME_CDP_PORT: '19221',
			APPDATA: path.join(opts.profileDir, 'AppData', 'Roaming'),
			LOCALAPPDATA: path.join(opts.profileDir, 'AppData', 'Local'),
			XDG_CONFIG_HOME: path.join(opts.profileDir, '.config'),
			XDG_DATA_HOME: path.join(opts.profileDir, '.local', 'share'),
			XDG_CACHE_HOME: path.join(opts.profileDir, '.cache'),
			CLAUDE_CONFIG_DIR: userClaudeDir,
			CODEX_HOME: path.join(opts.profileDir, '.codex'),
			GH_CONFIG_DIR: path.join(opts.profileDir, '.config', 'gh')
		};
	}
	return {
		...base, ...profile,
		[pathKey]: pathParts.join(sep),
		LOCAL_MODE: 'true', HOST: '127.0.0.1', PORT: String(opts.port),
		SHUFFLE_DESKTOP_ISOLATED: opts.isolated ? '1' : '0',
		SHUFFLE_PROTECTED_PORT: String(opts.protectedPort ?? PROTECTED_PORT),
		SHUFFLE_DESKTOP_PROTECTED_PORT: String(opts.protectedPort ?? PROTECTED_PORT),
		// The worker stays on loopback; this second listener answers on the LAN
		// for sealed worker-to-worker sync only (app/serve.py configured_lan_port).
		SHUFFLE_LAN_PORT: lanPort || String(opts.port + 3),
		DATA_DIR: opts.dataDir,
		...(opts.workspaceDir ? { WORKSPACE_DIR: opts.workspaceDir } : {}),
		AI_SHUFFLE_ENV_FILE: opts.envFile,
		...(opts.updatePolicyFile ? { SHUFFLE_UPDATE_POLICY_FILE: opts.updatePolicyFile } : {}),
		...(opts.appVersion ? { APP_VERSION: opts.appVersion } : {}),
		TOOLS_DIR: opts.runtime.toolsDir, BROWSER_MCP_ENTRY: opts.runtime.browserMcpEntry,
		PYTHONPATH: opts.runtime.mode === 'bundled' ? opts.runtime.serverDir : path.join(opts.runtime.serverDir, 'fluid'),
		PYTHONNOUSERSITE: '1', PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8', SHUFFLE_DESKTOP: '1'
	};
}

/** How to install the Claude Code CLI with Anthropic's installer on this platform. */
export function claudeCliSetupMessage(platform: NodeJS.Platform = process.platform): string {
	const install = platform === 'win32'
		? 'irm https://claude.ai/install.ps1 | iex   (in PowerShell)'
		: 'curl -fsSL https://claude.ai/install.sh | bash';
	return `Claude cannot run on this worker: the Claude Code CLI is not installed. Install it in Settings > Providers > Claude.\nManual fallback:\n  ${install}`;
}

/**
 * The `claude` the worker would run: the first match on the worker's PATH, or
 * null. Copies inside a Python package dir (the Agent SDK's vendored binary)
 * do not count; the worker never runs those.
 */
export function findClaudeOnPath(env: NodeJS.ProcessEnv, platform: NodeJS.Platform = process.platform, exists: (file: string) => boolean = existsSync): string | null {
	const pathKey = platform === 'win32' ? Object.keys(env).find((k) => k.toLowerCase() === 'path') ?? 'Path' : 'PATH';
	const names = platform === 'win32' ? ['claude.exe', 'claude.cmd', 'claude.bat'] : ['claude'];
	const join = platform === 'win32' ? path.win32.join : path.posix.join;
	for (const dir of (env[pathKey] ?? '').split(platform === 'win32' ? ';' : ':')) {
		if (!dir || /[\\/](site|dist)-packages([\\/]|$)/i.test(dir)) continue;
		for (const name of names) {
			const candidate = join(dir, name);
			if (exists(candidate)) return candidate;
		}
	}
	return null;
}

/** Private, atomic handoff to the backend; called before spawning it. */
export async function writeManagedPostgres(dataDir: string, config: PostgresConfig): Promise<void> {
	if (!isManagedConnection(config)) throw new Error('The embedded PostgreSQL endpoint is invalid.');
	const { host, port, user, password, database } = config;
	await writePrivateFile(path.join(dataDir, 'managed-postgres.json'), JSON.stringify({ version: 1, host, port, user, password, database }));
}

/** Retain non-database application settings; remove obsolete database entries. */
export async function prepareWorkerConfig(file: string): Promise<void> {
	let content = '';
	try { content = await fs.readFile(file, 'utf8'); }
	catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
	const clean = content.split(/\r?\n/).filter((line) => !/^\s*(?:export\s+)?(?:DATABASE_|POSTGRES_)[A-Z0-9_]*\s*=/i.test(line)).join('\n');
	await writePrivateFile(file, clean);
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** Owner-only launch barrier, also used when attaching to a running local worker. */
export function syncBeforeOpen(port: number, listener: string | null = null): Promise<{ status: string }> {
	return new Promise((resolve, reject) => {
		const req = http.request({
			host: '127.0.0.1', port, path: '/api/v1/network/startup-sync', method: 'POST',
			timeout: 65_000, headers: { accept: 'application/json', 'content-length': '0', ...listenerHeaders(listener) }
		}, (res) => {
			let body = '';
			res.setEncoding('utf8');
			res.on('error', reject);
			res.on('data', (chunk) => {
				body += chunk;
				if (body.length > 4096) req.destroy(new Error('Startup sync response too large'));
			});
			res.on('end', () => {
				if (res.statusCode !== 200) return reject(new Error(`Startup sync failed (${res.statusCode}). Update the worker and try again.`));
				try {
					const reply = JSON.parse(body);
					if (typeof reply?.status !== 'string' || !reply.status.trim()) throw new Error('Invalid startup sync response');
					resolve(reply);
				} catch (error) { reject(error); }
			});
		});
		req.on('timeout', () => req.destroy(new Error('Startup sync did not respond in time. Try again.')));
		req.on('error', reject);
		req.end();
	});
}


function listenerHeaders(listener: string | null): Record<string, string> {
	return isListenerToken(listener) ? { [LISTENER_HEADER]: listener } : {};
}

export const HANDOFF_PATH = '/api/v1/owner/handoff';

/**
 * "Open in Browser": the default browser has no listener token, so the
 * worker hands it a session through a one-time URL instead. Only this app can
 * ask for one (the request carries the listener token); the URL works once,
 * for a minute, from this computer only. Resolves null when the worker has no
 * handoff (started without a listener token), where the plain URL still works.
 */
export function requestBrowserHandoff(port: number, listener: string | null): Promise<string | null> {
	if (!isListenerToken(listener)) return Promise.resolve(null);
	return new Promise((resolve, reject) => {
		const req = http.request({
			host: '127.0.0.1', port, path: HANDOFF_PATH, method: 'POST',
			timeout: 10_000, headers: { accept: 'application/json', 'content-length': '0', ...listenerHeaders(listener) }
		}, (res) => {
			let body = '';
			res.setEncoding('utf8');
			res.on('error', reject);
			res.on('data', (chunk) => {
				body += chunk;
				if (body.length > 4096) req.destroy(new Error('Browser handoff response too large'));
			});
			res.on('end', () => {
				if (res.statusCode === 404) return resolve(null);
				if (res.statusCode !== 200) return reject(new Error(`The worker did not open a browser session (${res.statusCode}).`));
				try {
					const reply = JSON.parse(body);
					if (typeof reply.path !== 'string' || !reply.path.startsWith(HANDOFF_PATH + '?token=')) throw new Error('Invalid browser handoff response');
					resolve(`http://127.0.0.1:${port}${reply.path}`);
				} catch (error) { reject(error); }
			});
		});
		req.on('timeout', () => req.destroy(new Error('The worker did not answer in time.')));
		req.on('error', reject);
		req.end();
	});
}

/** Authenticated, loopback-only control of the child we launched. Never a renderer API. */
export type LifecycleAction = 'active-sessions' | 'stop-sessions' | 'update-policy' | 'update-bridge' | 'update-wake' | 'source-lease';
const LIFECYCLE_POSTS: ReadonlySet<LifecycleAction> = new Set(['stop-sessions', 'update-bridge', 'update-wake']);
export function requestLifecycle(port: number, token: string, action: LifecycleAction, state?: object, listener: string | null = null, signal?: AbortSignal): Promise<Record<string, unknown>> {
	// A lease envelope is up to 4 KiB on its own (the hub's header limit).
	const limit = action === 'source-lease' ? 16_384 : 4096;
	return new Promise((resolve, reject) => {
		const req = http.request({
			host: '127.0.0.1', port, path: `/api/v1/internal/desktop/${action}`,
			method: LIFECYCLE_POSTS.has(action) ? 'POST' : 'GET',
			timeout: action === 'active-sessions' ? 3000 : action === 'update-wake' ? 65_000 : 30_000, signal,
			headers: { authorization: `Bearer ${token}`, accept: 'application/json', 'content-type': 'application/json', ...listenerHeaders(listener) }
		}, (res) => {
			let body = '';
			res.setEncoding('utf8');
			res.on('error', reject);
			res.on('data', (chunk) => {
				body += chunk;
				if (body.length > limit) req.destroy(new Error('Worker response too large'));
			});
			res.on('end', () => {
				if (res.statusCode === 409) {
					// A refused update action says why (e.g. still waiting on the last install).
					let detail = '';
					try { detail = String(JSON.parse(body).detail ?? ''); } catch { /* Fall through to the status. */ }
					return reject(new Error(detail || 'Worker refused the request (409)'));
				}
				if (res.statusCode !== 200) return reject(Object.assign(new Error(`Worker lifecycle request failed (${res.statusCode})`), { status: res.statusCode }));
				try { resolve(JSON.parse(body)); } catch { reject(new Error('Invalid worker response')); }
			});
		});
		req.on('timeout', () => req.destroy(new Error('Worker did not respond in time')));
		req.on('error', reject);
		req.end(state ? JSON.stringify(state) : undefined);
	});
}

/** One long-held authenticated hint request. Old workers fall back to the
 * unchanged heartbeat; failures back off instead of spinning or replaying. */
export function followUpdateRequests(request: (generation: number, signal: AbortSignal) => Promise<Record<string, unknown>>, wake: () => void): () => void {
	const controller = new AbortController();
	let retryTimer: ReturnType<typeof setTimeout> | null = null, retryDone: (() => void) | null = null;
	const pause = () => new Promise<void>(resolve => {
		retryDone = resolve;
		retryTimer = setTimeout(() => { retryTimer = null; retryDone = null; resolve(); }, 30_000);
	});
	void (async () => {
		let generation = 0;
		while (!controller.signal.aborted) {
			try {
				const reply = await request(generation, controller.signal);
				if (controller.signal.aborted) return;
				if (!Number.isSafeInteger(reply.generation) || (reply.generation as number) < 0) throw new Error('Invalid update wake generation');
				if (reply.generation !== generation) { generation = reply.generation as number; wake(); }
			} catch (error) {
				if (controller.signal.aborted || (error as { status?: number }).status === 404) return;
				await pause();
			}
		}
	})();
	return () => { controller.abort(); if (retryTimer) clearTimeout(retryTimer); retryTimer = null; retryDone?.(); retryDone = null; };
}

export interface SupervisorOptions {
	isolated?: boolean;
	runtime: WorkerRuntime;
	logDir: string;
	envFile: string;
	dataDir: string;
	workspaceDir?: string;
	profileDir?: string;
	port?: number;
	protectedPort?: number;
	allowAttach?: boolean;
	/** Private directory for the spawned worker's pid and attach token; defaults to the env file's directory. */
	stateDir?: string;
	baseEnv?: NodeJS.ProcessEnv;
	updatePolicyFile?: string;
	/** See EnvOptions.appVersion. */
	appVersion?: string;
	postgres: () => PostgresConfig | null;
	readyTimeoutMs?: number;
	/** Overall limit of one health probe; defaults to HEALTH_TOTAL_TIMEOUT_MS. */
	healthTotalMs?: number;
	/** worker.log size at which it rotates to worker.prev.log during a run; defaults to WORKER_LOG_MAX_BYTES. */
	logMaxBytes?: number;
	/** Pause between liveness checks of a ready worker; defaults to LIVENESS_INTERVAL_MS. */
	livenessIntervalMs?: number;
	/** Unanswered liveness checks in a row that end a ready worker; defaults to LIVENESS_FAILURES. */
	livenessFailures?: number;
}

export const ATTACH_ANY_ENV = 'SHUFFLE_DESKTOP_ATTACH_ANY';
/**
 * A ready worker this app started is asked this often whether its event loop
 * still answers, and ended so it can restart after this many unanswered checks
 * in a row: five minutes, the container supervisor's rule for a frozen
 * interpreter (docker/container_runtime.py, #436). A busy worker answers
 * late, not never.
 */
export const LIVENESS_INTERVAL_MS = 30_000;
export const LIVENESS_FAILURES = 10;
export const LIVENESS_TIMEOUT_MS = 10_000;
/** A wedged interpreter runs no signal handler, so the polite stop is kept short. */
const HUNG_WORKER_GRACE_MS = 3000;
/** worker.log rotates to worker.prev.log at each start and whenever it grows past this during a run. */
export const WORKER_LOG_MAX_BYTES = 20 * 1024 ** 2;

export class WorkerSupervisor extends EventEmitter {
	private child: ChildProcess | null = null;
	private starting: Promise<WorkerState> | null = null;
	private logStream: WriteStream | null = null;
	/** Bytes in the current worker.log, as far as this run has written them. */
	private logBytes = 0;
	private _state: WorkerState;
	private stopping = false;
	/** Other workers running subagents for this worker's chats, from the last activity check. */
	private _remoteWorkers: string[] = [];
	private readonly lifecycleToken = randomBytes(32).toString('hex');
	private recentLog: string[] = [];
	private crashRestarts: number[] = [];
	/** Set by a post-ready crash so the scheduled start() proceeds although the phase already says 'starting'. */
	private restartPending = false;
	private restartTimer: NodeJS.Timeout | null = null;
	private livenessTimer: NodeJS.Timeout | null = null;
	/** The child this app ended for not answering, so its exit is reported as a freeze. */
	private hung: ChildProcess | null = null;
	private readonly processFile: string;
	/** The listener token of the worker this app talks to; null when it does not know one. */
	private listener: string | null = null;

	constructor(private readonly opts: SupervisorOptions) {
		super();
		this.processFile = path.join(opts.stateDir ?? path.dirname(opts.envFile), 'worker-process.json');
		this._state = {
			phase: 'idle',
			port: opts.port ?? DEFAULT_PORT,
			url: `http://127.0.0.1:${opts.port ?? DEFAULT_PORT}`,
			pid: null,
			external: false,
			error: null,
			exitCode: null,
			startedAt: null,
			logPath: path.join(opts.logDir, 'worker.log')
		};
	}

	get state(): WorkerState {
		return { ...this._state };
	}

	/** For the window's session and IPC only; never part of the state sent to pages. */
	get listenerToken(): string | null {
		return this.listener;
	}

	/** The last few hundred log lines, for the status page. */
	tail(lines = 120): string[] {
		return this.recentLog.slice(-lines);
	}

	private set(patch: Partial<WorkerState>): void {
		this._state = { ...this._state, ...patch };
		this.emit('state', this.state);
	}

	start(): Promise<WorkerState> {
		if (this.starting) return this.starting;
		this.starting = this.doStart()
			.catch((error: unknown) => {
				// An unexpected failure before the spawn (for example a log directory
				// that cannot be created) ends this start instead of leaving it 'starting'.
				this.set({ phase: 'failed', startupStep: undefined, error: error instanceof Error ? error.message : String(error) });
				return this.state;
			})
			.finally(() => { this.starting = null; });
		return this.starting;
	}

	private async doStart(): Promise<WorkerState> {
		if (this._state.phase === 'ready' || (this._state.phase === 'starting' && !this.restartPending)) return this.state;
		this.restartPending = false;
		this.stopping = false;
		this.set({ phase: 'starting', startupStep: undefined, syncStatus: undefined, error: null, exitCode: null, pid: null, external: false });
		this.listener = null;

		const port = this.opts.port ?? DEFAULT_PORT;
		const protectedPort = this.opts.protectedPort ?? PROTECTED_PORT;
		const previous = await readWorkerProcessRecord(this.processFile);
		const orphanAlive = !!previous?.pid && isProcessAlive(previous.pid);
		// Preview NEVER attaches to an existing worker, even on its own port, and
		// does not probe an unrelated one; it only looks for its own orphan.
		const health: HealthReply = this.opts.allowAttach !== false || orphanAlive ? await fetchHealth(port, '/health', 2500, this.opts.healthTotalMs) : { ok: false };
		if (this.stopping) return this.state;
		if (health.ok && health.service === 'ai-shuffle') {
			const ours = !!previous && health.attach === attachTokenHash(previous.token);
			if (ours && orphanAlive) {
				// Our own orphan from a run that did not shut down: stop it and start
				// fresh on the current database rather than adopting it as external.
				this.log(`stopping worker ${previous!.pid} left behind by a previous run`);
				if (!previous!.identity) throw new Error('The previous worker has no verified OS process identity; close it normally before restarting');
				if (!(await terminateProcessTree(previous!.pid!, 10_000, previous!.identity)) || !(await this.waitForFreePorts([port, protectedPort]))) {
					this.set({ phase: 'failed', error: `A worker from a previous run (pid ${previous!.pid}) is still holding port ${port} and could not be stopped.` });
					return this.state;
				}
				if (this.stopping) return this.state;
			} else if (this.opts.allowAttach !== false && (ours || (this.opts.baseEnv ?? process.env)[ATTACH_ANY_ENV] === '1')) {
				// A worker we started keeps the listener token it was started with.
				this.listener = ours ? previous!.listener ?? null : null;
				this.set({ external: true, port, url: `http://127.0.0.1:${port}`, startedAt: new Date().toISOString() });
				await this.finishStartup(port);
				return this.state;
			} else if (this.opts.allowAttach !== false) {
				this.set({ phase: 'failed', error: `Port ${port} is in use by another AI Shuffle worker that this app did not start (another user's app, a Docker container or a manual run). Stop it and try again, or set ${ATTACH_ANY_ENV}=1 to attach to it anyway.` });
				return this.state;
			}
		}
		for (const candidate of [port, protectedPort]) {
			if (!(await isPortFree(candidate))) {
				const why = candidate === port && health.reason ? ` ${health.reason}.` : '';
				this.set({ phase: 'failed', error: `Port ${candidate} is in use by another program.${why} Free it and restart the worker.` });
				return this.state;
			}
		}
		if (this.stopping) return this.state;
		const postgres = this.opts.postgres();
		if (!postgres) {
			this.set({ phase: 'failed', error: 'The embedded PostgreSQL server is not ready.' });
			return this.state;
		}

		await fs.mkdir(this.opts.logDir, { recursive: true });
		try {
			await writeManagedPostgres(this.opts.dataDir, postgres);
			await prepareWorkerConfig(this.opts.envFile);
			const profile = this.opts.profileDir;
			// Windows known-folder lookup rejects nonexistent redirected AppData.
			// Chrome then treats even an explicit profile as the default and refuses CDP.
			for (const dir of [this.opts.workspaceDir, profile,
				...(profile ? [path.join(profile, 'AppData', 'Roaming'), path.join(profile, 'AppData', 'Local')] : [])]) {
				if (dir) await fs.mkdir(dir, { recursive: true, mode: 0o700 });
			}
		} catch {
			this.set({ phase: 'failed', error: 'Could not prepare the private embedded database connection.' });
			return this.state;
		}
		await this.rotateLog();
		if (this.stopping) {
			this.closeLog('--- worker start cancelled by app shutdown ---');
			return this.state;
		}
		const env = buildWorkerEnv({ ...this.opts, port });
		env.SHUFFLE_DESKTOP_LIFECYCLE_TOKEN = this.lifecycleToken;
		const attachToken = randomBytes(32).toString('hex');
		env.SHUFFLE_DESKTOP_ATTACH_TOKEN = attachToken;
		const listener = newListenerToken();
		env[LISTENER_TOKEN_ENV] = listener;
		this.listener = listener;
		// The preview job owns descendants even after an intermediate parent exits.
		// Normal installed workers retain their existing lifecycle.
		const entry = process.platform === 'win32' && this.opts.runtime.mode === 'repo'
			&& this.opts.profileDir && env.AI_SHUFFLE_PREVIEW === '1'
			? 'app.preview_process' : 'app.main';
		const child = spawn(this.opts.runtime.python, ['-m', entry], {
			cwd: this.opts.runtime.serverDir,
			env,
			stdio: ['ignore', 'pipe', 'pipe'],
			windowsHide: true,
			detached: process.platform !== 'win32'
		});
		this.child = child;
		this.recentLog = [];
		this.log(`--- worker start ${new Date().toISOString()} (${this.opts.runtime.mode} runtime at ${this.opts.runtime.root}) ---`);
		// Claude sessions run the user's own `claude` from PATH, never a bundled copy.
		const claudeCli = findClaudeOnPath(env);
		const setupNotice = claudeCli ? null : claudeCliSetupMessage();
		this.log(claudeCli ? `Claude Code CLI: ${claudeCli}` : setupNotice!);
		this.set({ setupNotice });
		child.stdout?.on('data', (chunk: Buffer) => this.log(chunk.toString('utf8')));
		child.stderr?.on('data', (chunk: Buffer) => this.log(chunk.toString('utf8')));
		const exited = new Promise<number | null>((resolve) => {
			child.once('exit', (code, signal) => resolve(code ?? (signal ? -1 : null)));
			child.once('error', (error) => {
				this.log(`spawn error: ${error.message}`);
				resolve(-2);
			});
		});
		void exited.then((code) => this.onExit(code, child));
		this.set({ pid: child.pid ?? null, port, url: `http://127.0.0.1:${port}`, startedAt: new Date().toISOString() });
		try {
			const identity = child.pid ? await readProcessIdentity(child.pid) : undefined;
			// Capture the actual image of our child (venv/script launchers may exec a
			// different image). Never turn a PID read after child exit into ownership.
			if (this.child !== child || child.exitCode !== null || child.signalCode !== null) throw new Error('Worker exited before its OS identity could be recorded');
			const record: WorkerProcessRecord = { version: 1, pid: child.pid ?? null, token: attachToken, port, listener, identity };
			await writePrivateFile(this.processFile, JSON.stringify(record));
		} catch (error) {
			this.log(`could not record the worker process: ${(error as Error).message}`);
			if (this.child === child && child.exitCode === null && child.signalCode === null) {
				await this.stop({ force: true });
				this.set({ phase: 'failed', error: 'Could not persist the worker OS process identity; startup stopped safely' });
				return this.state;
			}
		}

		const deadline = Date.now() + (this.opts.readyTimeoutMs ?? 180_000);
		while (Date.now() < deadline) {
			if (this.child !== child || this.state.phase !== 'starting') return this.state;
			const ready = await fetchHealth(port, '/health/ready', 2000, this.opts.healthTotalMs);
			if (ready.ok) {
				// A script/venv launcher may exec its interpreter after spawn. Refresh
				// from the still-owned child before publishing readiness.
				const identity = await readProcessIdentity(child.pid!);
				if (this.child !== child || child.exitCode !== null || child.signalCode !== null) throw new Error('Worker exited before its identity could be confirmed');
				await writePrivateFile(this.processFile, JSON.stringify({ version: 1, pid: child.pid, token: attachToken, port, listener, identity }));
				await this.finishStartup(port);
				this.watchLiveness(child, port);
				return this.state;
			}
			await sleep(700);
		}
		if (this.child === child && this.state.phase === 'starting') {
			this.log('worker did not become ready in time; stopping it');
			await this.stop();
			this.set({ phase: 'failed', error: 'The worker did not become ready in time. See the log for details.' });
		}
		return this.state;
	}

	/** True while `child` is the ready worker this app runs and is not stopping. */
	private serving(child: ChildProcess): boolean {
		return this.child === child && !this.stopping && this.state.phase === 'ready';
	}

	/**
	 * A worker can stop answering without exiting: its interpreter is wedged,
	 * so no exit ever arrives and nothing restarts it, while its window keeps
	 * retrying a socket that cannot come back. Ask the event loop itself
	 * (/health/live touches no database, pool or lock). Any HTTP answer counts,
	 * also from a revision without that route; only an unbroken run of silent
	 * checks ends the process, and its exit then takes the crash path below.
	 * Checks are counted, not timed, so a suspended computer adds none.
	 */
	private watchLiveness(child: ChildProcess, port: number): void {
		if (!this.serving(child)) return;
		const limit = this.opts.livenessFailures ?? LIVENESS_FAILURES;
		const interval = this.opts.livenessIntervalMs ?? LIVENESS_INTERVAL_MS;
		let silent = 0;
		const check = async (): Promise<void> => {
			this.livenessTimer = null;
			if (!this.serving(child)) return;
			// The interval runs between check starts: a silent check uses its whole
			// timeout, and that wait must not be added on top of the interval.
			const began = performance.now();
			const reply = await fetchHealth(port, '/health/live', LIVENESS_TIMEOUT_MS, this.opts.healthTotalMs ?? LIVENESS_TIMEOUT_MS);
			if (!this.serving(child)) return;
			silent = reply.ok || reply.status !== undefined ? 0 : silent + 1;
			if (silent >= limit && child.pid) {
				silent = 0;
				this.log(`worker has not answered ${limit} checks in a row; ending it so it can restart`);
				this.hung = child;
				const ended = await terminateProcessTree(child.pid, HUNG_WORKER_GRACE_MS).catch(() => false);
				if (!ended && this.child === child) {
					this.hung = null;
					this.log('the unresponsive worker could not be ended; still watching it');
				}
			}
			if (!this.serving(child)) return;
			this.livenessTimer = setTimeout(() => void check(), Math.max(0, interval - (performance.now() - began)));
		};
		this.livenessTimer = setTimeout(() => void check(), interval);
	}

	private clearLiveness(): void {
		if (this.livenessTimer) clearTimeout(this.livenessTimer);
		this.livenessTimer = null;
	}

	private onExit(code: number | null, exited: ChildProcess): void {
		// A child that outlived its stop (it ignored even SIGKILL for a while) and
		// exits after a newer one was spawned must not end the newer one's state,
		// log or process record, nor drop the handle a later stop needs.
		if (this.child !== null && this.child !== exited) return;
		const child = this.child;
		this.child = null;
		this.clearLiveness();
		const froze = this.hung === exited;
		this.hung = null;
		this.closeLog(`--- worker ${this.stopping ? 'stopped by the app' : `exited (${code ?? 'signal'})`} ${new Date().toISOString()} ---`);
		void fs.rm(this.processFile, { force: true }).catch(() => {});
		if (this.stopping) {
			this.set({ phase: 'stopped', pid: null, exitCode: code });
			return;
		}
		if (this._state.phase === 'starting') {
			this.set({ phase: 'failed', pid: null, exitCode: code, error: this.describeExit(code, 'The worker stopped while starting.') });
			return;
		}
		// Crash after it was ready: restart a couple of times, then give up loudly.
		const now = Date.now();
		this.crashRestarts = this.crashRestarts.filter((t) => now - t < 5 * 60_000);
		if (child && this.crashRestarts.length < 2) {
			this.crashRestarts.push(now);
			this.restartPending = true;
			this.set({ phase: 'starting', pid: null, exitCode: code, error: this.describeExit(code, `The worker stopped ${froze ? 'responding' : 'unexpectedly'}; restarting it.`) });
			this.restartTimer = setTimeout(() => {
				this.restartTimer = null;
				if (this.restartPending) void this.start();
			}, 1500);
			return;
		}
		this.set({ phase: 'failed', pid: null, exitCode: code, error: this.describeExit(code, froze ? 'The worker keeps freezing.' : 'The worker keeps stopping unexpectedly.') });
	}

	private describeExit(code: number | null, lead: string): string {
		// The worker's own last words; not the "--- worker exited" marker logged just before.
		const last = this.recentLog.filter((l) => l.trim() && !l.startsWith('--- worker ')).slice(-3).join('\n');
		return `${lead}${code !== null ? ` (exit code ${code})` : ''}${last ? `\n${last}` : ''}`;
	}

	/** Only work owned by this app will be stopped; attached workers stay up. */
	async exchangeUpdateState(state: object): Promise<Record<string, unknown>> {
		if (this._state.external || this._state.phase !== 'ready') return {};
		return this.lifecycleRequest('update-bridge', state);
	}

	/** Owned worker only; detach on restart/shutdown so no wait outlives it. */
	watchUpdateRequests(wake: () => void): () => void {
		let key: string | null = null, stop = () => {};
		const changed = () => {
			const next = !this._state.external && this._state.phase === 'ready'
				? `${this._state.pid}:${this._state.startedAt}:${this._state.port}` : null;
			if (next === key) return;
			stop(); stop = () => {}; key = next;
			if (next) stop = followUpdateRequests((generation, signal) => this.lifecycleRequest('update-wake', { generation }, signal), wake);
		};
		this.on('state', changed); changed();
		return () => { this.off('state', changed); stop(); };
	}

	async updatesAllowed(): Promise<boolean> {
		if (this._state.external || this._state.phase !== 'ready') return false;
		const reply = await this.lifecycleRequest('update-policy');
		return reply.allow_updates === true;
	}

	async activeSessionCount(): Promise<number> {
		this._remoteWorkers = [];
		if (this._state.external || this._state.phase !== 'ready') return 0;
		const reply = await this.lifecycleRequest('active-sessions');
		if (!Number.isSafeInteger(reply.active_sessions) || (reply.active_sessions as number) < 0) {
			throw new Error('Invalid active-session response');
		}
		// Older workers send no list; quitting leaves these running (#1808).
		const names = Array.isArray(reply.remote_workers) ? reply.remote_workers : [];
		this._remoteWorkers = names.filter((name): name is string => typeof name === 'string' && name.trim() !== '').map(name => name.trim().slice(0, 80)).slice(0, 8);
		return reply.active_sessions as number;
	}

	/** Workers that keep running this worker's subagents after it quits, as of the last {@link activeSessionCount}. */
	get remoteWorkers(): string[] { return [...this._remoteWorkers]; }

	private async finishStartup(port: number): Promise<void> {
		this.set({ startupStep: 'syncing' });
		const started = Date.now();
		try {
			const result = await syncBeforeOpen(port, this.listener);
			if (this.stopping || this._state.phase !== 'starting') return;
			// The worker's own log names the slow phase ("Startup sync: ... took").
			this.log(`startup sync: ${result.status} after ${((Date.now() - started) / 1000).toFixed(1)}s`);
			this.set({ phase: 'ready', startupStep: undefined, syncStatus: result.status });
		} catch (error) {
			if (this.stopping || this._state.phase !== 'starting') return;
			this.set({ phase: 'failed', startupStep: undefined, error: error instanceof Error ? error.message : String(error) });
		}
	}

	/** A one-time URL that signs the default browser in, or null when the plain URL works. */
	browserHandoffUrl(): Promise<string | null> {
		if (this._state.phase !== 'ready') return Promise.resolve(null);
		return requestBrowserHandoff(this._state.port, this.listener);
	}

	private lifecycleRequest(action: LifecycleAction, state?: object, signal?: AbortSignal): Promise<Record<string, unknown>> {
		return requestLifecycle(this._state.port, this.lifecycleToken, action, state, this.listener, signal);
	}

	/**
	 * Stop the worker we launched. `force` skips asking it to stop its sessions
	 * first; only the quit path uses it, after that request already failed or
	 * hung, so a wedged worker cannot keep the app open.
	 */
	async stop({ force = false }: { force?: boolean } = {}): Promise<void> {
		// Windows taskkill does not run Python's lifespan cleanup. Persist Stop
		// BEFORE terminating the process tree, while PostgreSQL is still alive.
		if (!force && this.child && this.child.exitCode === null && this._state.phase === 'ready' && !this._state.external) {
			const reply = await this.lifecycleRequest('stop-sessions');
			if (reply.stopped !== true) throw new Error('Worker did not finish stopping sessions');
		}
		this.stopping = true;
		this.restartPending = false;
		this.clearLiveness();
		if (this.restartTimer) {
			clearTimeout(this.restartTimer);
			this.restartTimer = null;
		}
		const child = this.child;
		if (!child || child.exitCode !== null) {
			if (this.starting) await this.starting;
			if (this._state.phase !== 'idle') this.set({ phase: 'stopped', pid: null });
			return;
		}
		this.stopping = true;
		this.set({ phase: 'stopping' });
		const exited = new Promise<void>((resolve) => child.once('exit', () => resolve()));
		if (process.platform === 'win32') {
			spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
		} else {
			try {
				process.kill(-(child.pid as number), 'SIGTERM');
			} catch {
				child.kill('SIGTERM');
			}
		}
		const timeout = sleep(10_000).then(() => 'timeout' as const);
		if ((await Promise.race([exited.then(() => 'exited' as const), timeout])) === 'timeout') {
			try {
				if (process.platform !== 'win32') process.kill(-(child.pid as number), 'SIGKILL');
				else child.kill('SIGKILL');
			} catch {
				/* already gone */
			}
			await Promise.race([exited, sleep(3000)]);
		}
		if (child.pid && isProcessAlive(child.pid)) throw new Error('The worker could not be reaped; database recovery is blocked');
	}

	/** Called only after the worker and database have stopped on app exit. */
	async clearConnectionFile(): Promise<void> {
		await fs.rm(path.join(this.opts.dataDir, 'managed-postgres.json'), { force: true });
	}

	private async waitForFreePorts(ports: number[], timeoutMs = 10_000): Promise<boolean> {
		const deadline = Date.now() + timeoutMs;
		while (Date.now() < deadline) {
			let free = true;
			for (const port of ports) if (!(await isPortFree(port))) free = false;
			if (free) return true;
			await sleep(250);
		}
		return false;
	}

	private async rotateLog(): Promise<void> {
		const current = this._state.logPath;
		const previous = path.join(this.opts.logDir, 'worker.prev.log');
		try {
			await fs.rename(current, previous);
		} catch {
			/* first run */
		}
		try { this.logBytes = (await fs.stat(current)).size; } catch { this.logBytes = 0; }
		this.openLog(current);
	}

	private openLog(file: string): void {
		const stream = createWriteStream(file, { flags: 'a' });
		// A log file that cannot be opened must not take the app down; the status page keeps the tail.
		stream.on('error', () => { if (this.logStream === stream) this.logStream = null; });
		this.logStream = stream;
	}

	/**
	 * A long run rotates on size too. The old stream is renamed while still
	 * open, so writes it has queued land in worker.prev.log, then ended; new
	 * output goes to a fresh worker.log. A rename that fails (the file is held
	 * open elsewhere) keeps the current file and tries again after another cap.
	 */
	private rotateDuringRun(): void {
		const old = this.logStream;
		// Not open yet: renaming now would let it create a second worker.log.
		if (!old || old.pending) return;
		const current = this._state.logPath;
		this.logBytes = 0;
		try {
			renameSync(current, path.join(this.opts.logDir, 'worker.prev.log'));
		} catch {
			return;
		}
		old.end();
		this.openLog(current);
		this.log(`--- worker.log passed ${this.opts.logMaxBytes ?? WORKER_LOG_MAX_BYTES} bytes; earlier output of this run is in worker.prev.log ---`);
	}

	private log(text: string): void {
		const lines = text.replace(/\r\n/g, '\n').split('\n');
		for (const line of lines) {
			if (!line) continue;
			this.recentLog.push(line);
			this.emit('log', line);
		}
		if (this.recentLog.length > 600) this.recentLog.splice(0, this.recentLog.length - 600);
		if (!this.logStream) return;
		const out = text.endsWith('\n') ? text : `${text}\n`;
		this.logStream.write(out);
		this.logBytes += Buffer.byteLength(out);
		if (this.logBytes > (this.opts.logMaxBytes ?? WORKER_LOG_MAX_BYTES)) this.rotateDuringRun();
	}

	private closeLog(finalLine: string): void {
		this.log(finalLine);
		this.logStream?.end();
		this.logStream = null;
	}
}
