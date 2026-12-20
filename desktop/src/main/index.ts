/**
 * AI Shuffle desktop: process entry.
 *
 * One instance, one window, one local worker with its own database. On
 * launch the app starts the bundled PostgreSQL, then the worker (or attaches
 * to one already running on this computer), and opens its web UI. A first
 * run needs no setup: the embedded cluster is created on the spot.
 */
import { app, dialog, Notification, safeStorage, session, shell } from 'electron';
import { QuitGuard } from './quit';
import { showCloseDialog } from './close-dialog';
import { existsSync, mkdirSync, promises as fsPromises, readFileSync } from 'node:fs';
import { managedContext } from './managed-context';
import { loginItemControl } from './login-item';
import { installedContext } from './installed-entry';
import { installedLaunchArgs, launcherVersion, LAUNCHER_VERSION_ENV } from './installed-host';
import { installerRecommended, readContract, runningLauncher } from './installer-advice';
import { replaceInstalledLauncher } from './launcher-swap';
import path from 'node:path';
import { registerIpc, type DesktopState, type PostgresStatus, type WorkerControl } from './ipc';
import { installMenu } from './menu';
import { forgetServiceWorkers, installPermissionPolicy } from './navigation';
import { CapturePolicy } from './capture';
import { installListenerHeader, type ListenerTarget } from './listener';
import { AGENT_ACCESS, agentAccessDetail, DisclosureStore, ensureAgentAccessAcknowledged } from './disclosure';
import { PostgresSupervisor, resolvePostgresBinaries } from './postgres';
import { RestorePointError } from './source-updates';
import { quiesceRecordedWorker } from './worker-process';
import { plainCipher, SettingsStore, type Cipher } from './settings';
import { desktopIdentity, stableDataDir } from './identity';
import { installTray } from './tray';
import { timedPhase } from './timed-phase';
import { Updater } from './updater';
import { installerNewer, isFirstStart, releaseStarts, retryableStarts } from './failed-start';
import { checkRestorePointStructure, launcherValidatedRestorePoint, RESTORE_POINT_VALIDATING_LAUNCHERS, COMPATIBLE_POINT_LAUNCHERS, HELD_POINT_MESSAGE, pointHeldFor, RestorePointCopyError } from './update-restore-point';
import { IncrementalClusterCopy } from './incremental-restore-point';
import { pruneDependencies } from './dependency-cleanup';
import { launcherImage, launchUpdateSplash } from './update-splash';
import { InstallerUpdates, installerPlatform } from './installer-updates';
import { MainWindow, PARTITION } from './window';
import { CallPopout } from './call-popout';
import { resolveRuntime, WorkerSupervisor, type WorkerState } from './worker';

/**
 * How long an update's first start may take before its worker counts as failed
 * (which marks the update failed). A freshly built Python runtime on a disk an
 * antivirus is scanning can take several minutes; the status page says so.
 */
const FIRST_START_READY_MS = 10 * 60_000;

// Packaged previews use metadata; source tests require an explicit isolated profile.
const isolation = managedContext()?.profile;
const baseIdentity = desktopIdentity(app.isPackaged, require(path.join(app.getAppPath(), 'package.json')));
const identity = isolation ? { ...baseIdentity, preview: true, name: 'AI Shuffle Isolated', appId: 'com.hobbycoders.aishuffle.isolated', port: isolation.port, protectedPort: isolation.protectedPort, allowAttach: false, updates: true } : baseIdentity;
app.setAppUserModelId(identity.appId);
if (isolation) {
	const userData = path.join(managedContext()!.root, 'profile');
	mkdirSync(path.join(userData, 'browser'), { recursive: true });
	app.setName(identity.name);
	app.setPath('userData', userData);
	app.setPath('sessionData', path.join(userData, 'browser'));
} else if (identity.preview) {
	app.setName(identity.name);
	app.setPath('userData', path.join(app.getPath('appData'), identity.name));
}

// Development helpers: an isolated profile and a headless screenshot, so the
// shell can be exercised from a script or CI without a person at the screen.
if (!app.isPackaged && !managedContext() && process.env.SHUFFLE_DESKTOP_USER_DATA) {
	app.setPath('userData', process.env.SHUFFLE_DESKTOP_USER_DATA);
}

// Linux source delegation keeps the installed process and its existing lock.
if (!app.hasSingleInstanceLock() && !app.requestSingleInstanceLock()) {
	app.quit();
} else {
	// A startup failure must not leave a windowless process behind.
	main().catch((error) => {
		dialog.showErrorBox('AI Shuffle could not start', error instanceof Error ? error.message : String(error));
		app.quit();
	});
}

async function main(): Promise<void> {
	const userData = app.getPath('userData');
	const window = new MainWindow(userData, isolation ? identity.name : 'AI Shuffle', !isolation);
	const updater = new Updater(identity.updates);
	const managed = managedContext();
	const installation = installedContext();
	const applications = managed?.installersOnly || installation?.installersOnly ? null : managed?.updates ?? installation?.updates ?? null;
	const installedExecutable = managed?.host?.executable ?? installation?.executable;
	const updateRoot = managed?.root ?? installation?.root;
	const updatePolicyFile = updateRoot ? path.join(updateRoot, 'allow-updates.json') : undefined;
	if (applications) updater.useApplications(applications, installedExecutable, installedLaunchArgs(process.argv.slice(1), app.commandLine.getSwitchValue('remote-debugging-port')).filter(arg => arg.startsWith('--')));
	// An update's first start: a freshly built runtime may be scanned by antivirus software as it loads.
	const firstStart = !!managed?.root && !!managed.application?.revision && await isFirstStart(managed.root, managed.application.revision);
	if (applications && updateRoot) {
		// The launcher marks an update failed when its process never reported back, even one that
		// was only slow to load. When the launcher put everything back, offer it again (failed-start.ts).
		updater.onFailedStart({
			release: async () => {
				const released = await releaseStarts(updateRoot, await retryableStarts(updateRoot));
				if (released.length) await applications.load();
				return released;
			},
			installerNewer: () => installerNewer(app.getVersion())
		});
	}
	// An in-app update keeps the installed launcher; say when only the latest installer brings this
	// version's (installer-advice.ts). Read now: a source relaunch drops the launcher's variable.
	const advisedHost = managed?.host;
	if (applications && advisedHost && !managed.profile && managed.application) {
		const buildFile = app.isPackaged ? path.join(process.resourcesPath, 'worker', 'desktop-build.json')
			: path.join(path.dirname(advisedHost.executable), 'resources', 'worker', 'desktop-build.json');
		const running = runningLauncher(process.env[LAUNCHER_VERSION_ENV], app.getAppPath(), buildFile);
		const contract = readContract(path.join(managed.application.desktopDir, 'launcher.json'));
		updater.onInstallerAdvice(async () => installerRecommended({ running: await running, contract: await contract }));
	}
	// A separate source Electron process survives this app quitting. Packaged
	// executables cannot run its entry script, so retain the notification fallback.
	let closeUpdateSplash: (() => void) | null = null;
	updater.onRestarting(() => {
		const revision = applications?.pendingVersion;
		if (process.platform === 'win32' && managed && !app.isPackaged && updateRoot && revision) {
			closeUpdateSplash?.();
			closeUpdateSplash = launchUpdateSplash({ electron: process.execPath, mainDir: __dirname, root: updateRoot,
				revision, release: updater.current.release ?? revision.slice(0, 12), profile: path.join(userData, 'update-splash'), launcher: launcherImage(installedExecutable) });
			// spawn() returning is not proof the child rendered. Keep the notification too.
		}
		if (typeof Notification !== 'function' || !Notification.isSupported()) return;
		new Notification({ title: 'Starting the new version of AI Shuffle', body: 'This can take a few minutes. AI Shuffle opens again by itself. Follow any recovery or installer dialog that appears.' }).show();
	});

	app.on('second-instance', () => window.focus());
	app.on('window-all-closed', () => {
		if (process.platform !== 'darwin') app.quit();
	});
	// No aishuffle:// link is produced anywhere and the app never read one, so
	// the scheme is no longer registered: it only let any web page launch the
	// app with arguments of its choosing. Drop the handler older builds set.
	if (!isolation) forgetProtocolHandler(identity.protocol, installedExecutable, managed);

	await app.whenReady();

	const cipher = safeStorageCipher();
	const settings = new SettingsStore(path.join(userData, 'worker-settings.json'), cipher);
	await settings.load();

	// The bundled PostgreSQL: under resources/postgres in a packaged app,
	// SHUFFLE_DESKTOP_POSTGRES_DIR in development. Always app-managed.
	const logDir = path.join(userData, 'logs');
	const pgResolved = resolvePostgresBinaries({ packaged: app.isPackaged || !!managed, resourcesPath: managed?.application.resources ?? process.resourcesPath });
	const postgresError = 'error' in pgResolved ? pgResolved.error : null;
	const postgres =
		'error' in pgResolved
			? null
			: new PostgresSupervisor({
					binaries: pgResolved,
					root: path.join(userData, 'postgres'),
					logDir,
					...(managed?.subprocessEnv ? { runtime: { env: managed.subprocessEnv } } : {}),
					credentials: {
						load: () => settings.postgres(),
						save: (config) => settings.savePostgres({ ...config, managed: true })
					}
				});

	let supervisor: WorkerSupervisor | null = null;
	let runtimeError: string | null = null;
	let initialized = false;
	let initializing = false;
	let initialization: Promise<void> | null = null;
	/** Set once this launch starts the database; a first boot quit before then cannot have migrated it. */
	let stackStarted = false;
	/** Set while this build copies the database for its own update restore point. */
	let preparingRestorePoint = false;
	/** Why that copy failed; Try again repeats it in this process. */
	let restorePointFailure: string | null = null;
	/** Set while an update's restore point is ready for another revision: this version must not open the database. */
	let heldPoint = false;
	async function initializeRuntime(): Promise<void> {
		const repoDir = path.resolve(__dirname, '..', '..', '..');
		const selected = managed?.application;
		const resolved = selected ? {
			mode: 'bundled' as const, root: path.join(selected.resources, 'worker'),
			python: selected.python, serverDir: selected.serverDir,
			nodeBinDir: path.dirname(selected.node), toolsDir: path.join(selected.serverDir, 'tools'),
			browserMcpEntry: path.join(selected.serverDir, 'browser-mcp/dist/index.js'), manifest: null
		} : resolveRuntime({ packaged: app.isPackaged, resourcesPath: process.resourcesPath, repoDir });
		// A source update reports its signed release version (e.g. a nightly's -dev.N+g<sha>),
		// as the container does; the installer's built-in build keeps app.__version__.
		let appVersion: string | undefined;
		if (selected) {
			try { appVersion = (await managed!.updates.release(selected.revision)).version; }
			catch (error) { console.error('Could not read the running release version', error); }
		}
		runtimeError = 'error' in resolved ? resolved.error : null;
		supervisor =
			'error' in resolved
				? null
				: new WorkerSupervisor({
						runtime: resolved,
						baseEnv: managed?.subprocessEnv,
						updatePolicyFile,
						...(appVersion ? { appVersion } : {}),
						logDir,
						envFile: path.join(userData, 'worker', '.env'),
						stateDir: path.join(userData, 'worker'),
						dataDir: identity.preview ? path.join(userData, 'data') : stableDataDir(process.platform, process.env, app.getPath('home')),
						...(identity.preview ? { workspaceDir: path.join(userData, 'workspace'), profileDir: path.join(userData, 'profile') } : {}),
						port: identity.port,
						protectedPort: identity.protectedPort,
						isolated: !!isolation,
						allowAttach: applications ? false : identity.allowAttach,
						// An update's first start may also migrate the database: give it longer than the usual 3 minutes.
						...(firstStart ? { readyTimeoutMs: FIRST_START_READY_MS } : {}),
						postgres: () => postgres?.connection() ?? null
					});
		observeWorker();
	}
	// Development: point the window at a frontend dev server instead of the worker UI.
	const devUrl = !app.isPackaged ? process.env.SHUFFLE_DESKTOP_DEV_URL ?? null : null;

	const ses = session.fromPartition(PARTITION);
	ses.setUserAgent(`${ses.getUserAgent()} AIShuffleDesktop/${app.getVersion()}`);
	// The camera in a call: a native prompt each time, for the main window's page only.
	installPermissionPolicy(() => window.currentWorkerUrl, new CapturePolicy({ window: () => window.browserWindow, origin: () => window.currentWorkerUrl }));
	// Requests to the worker from its own UI (and top-level loads of it) carry the listener token.
	const listenerTarget = (): ListenerTarget | null => {
		const token = supervisor?.listenerToken;
		if (!supervisor || !token) return null;
		// pageOrigin: a development run's frontend dev server; the worker's own origin otherwise.
		try { return { origin: new URL(supervisor.state.url).origin, token, pageOrigin: window.currentWorkerUrl }; } catch { return null; }
	};
	installListenerHeader(ses, listenerTarget);
	// A service worker an earlier version let a pop-up register would own the
	// window's requests; the app never uses one, so none survives a launch.
	await forgetServiceWorkers(ses);

	const failedState = (error: string): WorkerState => ({
		phase: 'failed',
		port: identity.port,
		url: `http://127.0.0.1:${identity.port}`,
		pid: null,
		external: false,
		error,
		exitCode: null,
		startedAt: null,
		logPath: path.join(logDir, 'worker.log')
	});

	const postgresStatus = (): PostgresStatus => {
		if (!postgres) return { managed: true, phase: 'failed', host: null, port: null, error: postgresError, logPath: null };
		const state = postgres.state;
		return { managed: true, phase: state.phase, host: '127.0.0.1', port: state.port, error: state.error, logPath: state.logPath };
	};

	const desktopState = (): DesktopState => ({
		...(heldPoint ? failedState(HELD_POINT_MESSAGE) : restorePointFailure ? { ...failedState(restorePointFailure), startupStep: 'restore-point' as const }
			: supervisor?.state ?? { ...failedState(runtimeError ?? 'The worker runtime is missing.'), ...(!initialized ? { phase: 'starting' as const, error: null } : {}) }),
		...(preparingRestorePoint ? { startupStep: 'restore-point' as const } : {}),
		postgres: postgresStatus()
	});

	/** Bundled PostgreSQL first when it is wanted, then the worker. */
	const startStack = async (): Promise<void> => {
		if (quitting || applicationFailed || initializing || !accepted) return;
		if (!initialized) {
			initializing = true;
			try { initialization = initializeRuntime(); await initialization; }
			catch (error) { runtimeError = String(error); }
			finally { initializing = false; initialized = true; }
			window.send('desktop:worker-state', desktopState());
		}
		if (quitting || !supervisor) return;
		if (!postgres) {
			window.send('desktop:worker-state', desktopState());
			return;
		}
		// A copy of the database is ready for an update that has not started yet (its restart
		// failed, or a quit was cancelled). Opening the database now would let the launcher
		// later restore that copy over whatever this version wrote: every start goes through here.
		heldPoint = !!applications && !!updateRoot && await pointHeldFor(updateRoot, applications.version);
		if (heldPoint) {
			window.send('desktop:worker-state', desktopState());
			return;
		}
		stackStarted = true;
		// From here a first boot may migrate the database, so a crash must block it.
		// Unrecorded, a crash would look harmless to the launcher: do not start.
		// A launcher from before restore points made none: this build makes it here (desktop/LAUNCHER.md).
		// As the launcher does: reap a verified leftover worker before the cluster is stopped and copied.
		const restorePoint = { database: async () => postgres.updateRestorePoint(() => quiesceRecordedWorker(path.join(userData, 'worker'))), preparing: () => { preparingRestorePoint = true; window.send('desktop:worker-state', desktopState()); } };
		// Only an explicitly audited launcher already hashed this copy before selection.
		// No installed handoff, an old/unknown launcher, or recovery: hash it here.
		const launcherChecked = launcherValidatedRestorePoint(process.platform, launcherVersion(process.env[LAUNCHER_VERSION_ENV]), !!managed?.host && !!managed.application, applications?.hasMigrationRisk !== false);
		const existing = launcherChecked ? { validate: () => checkRestorePointStructure(path.join(userData, 'postgres')) } : postgres.updateRestorePoint();
		try { await timedPhase('start: database restore point check', async () => { await applications?.requireRestorePoint(existing, restorePoint); await applications?.databaseStarting(); }); }
		catch (error) {
			preparingRestorePoint = false;
			// Keep the supervisor: Try again repeats the copy here. A relaunch would go
			// through an old launcher, which runs the previous version instead.
			if (error instanceof RestorePointError) restorePointFailure = error.message;
			else {
				runtimeError = `Could not record the application start: ${error instanceof Error ? error.message : String(error)}`;
				supervisor = null;
			}
			window.send('desktop:worker-state', desktopState());
			return;
		}
		finally { preparingRestorePoint = false; }
		const state = await timedPhase('start: database', () => postgres!.start());
		if (quitting || state.phase !== 'ready') return;
		await timedPhase('start: worker', () => supervisor!.start());
	};

	const worker: WorkerControl = {
		state: desktopState,
		tail: () => [...(postgres?.tail().map((line) => `[postgres] ${line}`) ?? []), ...(supervisor?.tail() ?? [])],
		restart: async () => {
			if (restorePointFailure) { restorePointFailure = null; window.send('desktop:worker-state', desktopState()); await startStack(); return; }
			if (!supervisor) {
				// A direct source relaunch does not pass through the launcher again.
				delete process.env[LAUNCHER_VERSION_ENV];
				app.relaunch(); app.quit(); return;
			}
			if (window.currentPage !== 'status') await window.showPage('status');
			try {
				await supervisor.stop();
			} catch (error) {
				// Sessions could not be stopped, so the worker is still running: go back to its UI.
				const state = supervisor.state;
				if (state.phase === 'ready' && window.currentPage === 'status') {
					loadRetries = 0;
					void window.loadWorker(state.url);
				}
				throw error;
			}
			await startStack();
		},
		// "Worker Status…" can show the status page while the worker runs; its
		// ready state never changes then, so the page asks to go back itself.
		openUi: async () => {
			const state = supervisor?.state;
			if (state?.phase !== 'ready' || window.currentPage !== 'status') return;
			loadRetries = 0;
			await window.loadWorker(state.url);
		}
	};

	updater.setPolicy(() => supervisor?.updatesAllowed() ?? Promise.resolve(false));
	updater.setBridge(state => supervisor?.exchangeUpdateState(state) ?? Promise.resolve({}),
		async () => !!supervisor && await supervisor.activeSessionCount() === 0,
		wake => supervisor?.watchUpdateRequests(wake) ?? (() => {}));
	// macOS and legacy unstamped Linux installs keep signed installer offers
	// (D22: checked on launch and daily). Stamped Linux uses source updates.
	const platform = installerPlatform();
	if (!applications && platform && app.isPackaged && !isolation) {
		try {
			const publicKey = readFileSync(path.join(app.getAppPath(), 'build/application-update-key.pem'), 'utf8');
			updater.useInstallers(new InstallerUpdates({ platform, arch: process.arch, currentVersion: app.getVersion(), publicKey, directory: app.getPath('downloads') }),
				file => shell.showItemInFolder(file));
			// No native offer: the sidebar update button offers the release and starts
			// the download, and the bell says where the verified installer was saved.
		} catch (error) {
			console.error('Installer update checks are unavailable', error);
		}
	}
	// The voice call's always-on-top controls; the main window keeps the call.
	const callPopout = new CallPopout(userData, window);
	callPopout.register();
	const loginItem = loginItemControl(app, {
		platform: process.platform, packaged: app.isPackaged, preview: identity.preview,
		installedExecutable, localAppData: process.env.LOCALAPPDATA, appPath: app.getAppPath(),
		systemVersion: process.platform === 'darwin' ? (process.getSystemVersion?.() ?? '') : '',
		appId: identity.appId
	});
	registerIpc({ window, updater, worker, callPopout, loginItem });
	updater.subscribe((state) => window.send('desktop:update-state', state));

	/** An older installed launcher than this release needs is replaced from this verified source (desktop/LAUNCHER.md). */
	function replaceLauncher(): void {
		const host = managed?.host;
		if (!managed || !host || managed.profile || process.platform !== 'win32') return;
		void replaceInstalledLauncher({ ...managed, host }, launcherVersion(process.env[LAUNCHER_VERSION_ENV]))
			.then(result => { if (result !== 'current') console.log(`Launcher swap: ${result}`); })
			.catch(error => console.error('Could not replace the installed launcher', error));
	}
	let quitting = false;
	let applicationFailed = false;
	/** Set once the agent-access disclosure is accepted; no database or worker before that. */
	let accepted = false;
	// A worker that has just answered /health/ready can still refuse its first
	// page load for a moment; retry briefly before showing the failure.
	let loadRetries = 0;
	function observeWorker(): void {
	supervisor?.on('state', (state: WorkerState) => {
		if (quitting) return;
		// A missing Claude Code CLI is only logged (worker.ts): it matters only to
		// someone who uses a Claude subscription, and Settings > Providers > Claude
		// says so there. No launch dialog for everyone.
		if (applications && state.phase === 'ready' && !state.external) {
			// The initial timer may have fired while this revision was still booting.
			void applications.healthy().then(async () => {
				if (postgres) await applications.finishRollback(async () => new IncrementalClusterCopy(path.join(userData, 'postgres'), async () => { throw new Error('Healthy cleanup must not stop or restore the database'); }));
				// Never throws; keeps everything when anything it needs cannot be read.
				if (updateRoot) await pruneDependencies(updateRoot, managed?.application?.revision ?? applications.version);
				replaceLauncher(); return updater.check();
			}).catch(error => console.error('Could not record healthy application', error));
		}
		if (applications && state.phase === 'failed' && !applicationFailed) {
			applicationFailed = true;
			void (async () => {
				await applications.failed();
				// Stop/reap before the next launcher is allowed to replace any cluster files.
				await supervisor?.stop({ force: true });
				await postgres?.quiesce();
				if (installedExecutable && await applications.rollbackVersion()) {
					app.relaunch({ execPath: installedExecutable, args: installedLaunchArgs(process.argv.slice(1), app.commandLine.getSwitchValue('remote-debugging-port')) });
					app.quit();
				}
			})().catch(error => console.error('Could not recover failed application', error));
		}
		window.send('desktop:worker-state', desktopState());
		// The status page hands over to the worker UI as soon as it answers;
		// a worker that dies while its UI is showing brings the status page back.
		if (state.phase === 'ready' && window.currentPage === 'status') {
			loadRetries = 0;
			void window.loadWorker(state.url);
		}
		if ((state.phase === 'failed' || state.phase === 'stopped') && window.currentPage === null) void window.showPage('status');
	});
	supervisor?.on('log', (line: string) => {
		if (window.currentPage === 'status') window.send('desktop:worker-log', line);
	});
	}
	postgres?.on('state', () => {
		if (quitting) return;
		window.send('desktop:worker-state', desktopState());
	});
	postgres?.on('log', (line: string) => {
		if (window.currentPage === 'status') window.send('desktop:worker-log', `[postgres] ${line}`);
	});
	window.onLoadFailed((message) => {
		const state = worker.state();
		if (state.phase === 'ready' && loadRetries < 6) {
			loadRetries++;
			setTimeout(() => void window.loadWorker(state.url), 1500);
			return;
		}
		loadRetries = 0;
		void window.showPage('status', { error: message });
	});

	const actions = {
		command: (name: string) => window.send('desktop:command', name),
		restartWorker: () => void worker.restart().catch((error) => dialog.showErrorBox('Restart Worker', error instanceof Error ? error.message : String(error))),
		openWorkerStatus: () => void window.showPage('status'),
		updatesEnabled: identity.updates,
		showLogs: () => void shell.showItemInFolder(worker.state().logPath),
		showPostgresLogs: () => {
			const logPath = postgres?.state.logPath ?? path.join(logDir, 'postgres.log');
			if (existsSync(logPath)) void shell.showItemInFolder(logPath);
			else void shell.openPath(logDir);
		},
		openInBrowser: () => {
			const state = worker.state();
			if (state.phase !== 'ready') return;
			// The worker refuses requests without the listener token, which only
			// this app's window sends: hand the browser a one-time session URL.
			void (supervisor ? supervisor.browserHandoffUrl() : Promise.resolve(null)).then(
				(url) => window.openExternal(url ?? state.url),
				(error) => dialog.showErrorBox('Open in Browser', error instanceof Error ? error.message : String(error))
			);
		},
		// Updates are checked in the web UI's Settings > System > Updates, never by a native dialog.
		openUpdates: () => {
			window.focus();
			window.send('desktop:command', 'open-updates');
		},
		reload: () => window.browserWindow?.webContents.reload(),
		showAgentAccess: () => void showAgentAccess(false),
		openDocs: () => {
			if (window.currentWorkerUrl) window.send('desktop:command', 'open-docs');
			else window.openExternal('https://github.com/HobbyCoders/ai-shuffle#readme');
		},
		show: () => {
			window.focus();
			void open();
		},
		// The tray's Quit: the graceful stop first, then a kill if the worker is wedged.
		forceQuit: () => void quitGuard.request({ force: true })
	};
	installMenu(actions);
	if (!isolation) installTray(actions, identity.name);

	// The restart's restore point: made here, with the window saying so, rather than by the launcher
	// with no window open (update-restore-point.ts). Source handoffs need an audited
	// launcher; the bundled app uses this build's own audited installed-entry factory.
	const launcherKeepsPoint = !!applications && !!postgres && !isolation && process.platform === 'win32' &&
		(managed ? !!managed.host && !managed.profile && RESTORE_POINT_VALIDATING_LAUNCHERS.has(launcherVersion(process.env[LAUNCHER_VERSION_ENV])) : !!installation);
	// An update at the same database level needs no copy, but only a launcher that knows
	// that (12 and newer) accepts it. The bundled app's launcher is this build's own code.
	const launcherSkipsCopy = managed ? COMPATIBLE_POINT_LAUNCHERS.has(launcherVersion(process.env[LAUNCHER_VERSION_ENV])) : !!installation;
	if (launcherKeepsPoint) {
		const restorePoint = async () => new IncrementalClusterCopy(path.join(userData, 'postgres'), async (snapshot) => {
			await quiesceRecordedWorker(path.join(userData, 'worker'));
			await postgres!.quiesce(snapshot);
		});
		updater.onInstallPrepared(async () => {
			const revision = applications!.pendingVersion;
			preparingRestorePoint = true;
			try {
				await window.showPage('status');
				window.send('desktop:worker-state', desktopState());
				await applications!.prepareRollback(restorePoint, launcherSkipsCopy);
			} finally {
				preparingRestorePoint = false;
				window.send('desktop:worker-state', desktopState());
			}
			// A ready point: the launcher only checks it. Still pending without one (a fenced
			// recovery, or cleanup still pending): the launcher does as before.
			if (await applications!.rollbackVersion() || applications!.pendingVersion) return;
			// The copy failed. prepareRollback ended the install as the launcher would have and
			// marked the update failed, but it never started: offer it again without using up a
			// retry, and say here what happened instead of in a launcher notice at the next start.
			const notice = await applications!.rollbackNotice();
			await fsPromises.rm(path.join(updateRoot!, 'rollback-notice.json'), { force: true });
			if (revision) { await releaseStarts(updateRoot!, [revision], false); await applications!.load(); }
			const reason = notice?.replace(/^.*?database restore point failed:\s*/, '').replace(/\.\s*$/, '');
			throw new RestorePointCopyError(`The update was not installed: AI Shuffle could not save a copy of your database first${reason ? ` (${reason})` : ''}. Your data is unchanged and this version keeps running. Free some disk space, or close programs that may be using the AI Shuffle data folder, then check for updates and try again.`);
		}, async () => {
			try { await applications!.cancelPreparedRollback(restorePoint); }
			catch (error) {
				// The update stays pending with its copy (updater.ts): the status page, still
				// showing the stopped stack, says at once to quit and open the app again.
				heldPoint = true;
				window.send('desktop:worker-state', desktopState());
				throw error;
			}
		});
	}
	updater.onBeforeInstall(async () => {
		await initialization;
		if (supervisor && !supervisor.state.external) {
			await supervisor.stop();
			await supervisor.clearConnectionFile();
		}
		await postgres?.stop();
	});
	// Restarting into an update stops the worker's sessions, so it waits until none
	// run, as the worker's own install rule does. The web UI shows the refusal.
	updater.onInstallGuard(async () => {
		let active: number;
		try { active = supervisor ? await supervisor.activeSessionCount() : 0; }
		catch { return 'Could not check for active sessions; nothing was restarted. Try again.'; }
		return active === 0 ? null : 'Busy with active sessions; retry when finished.';
	});
	updater.onRestartCancelled(() => { closeUpdateSplash?.(); closeUpdateSplash = null; });
	// An install that failed after the step above leaves the stack down: start it again.
	updater.onInstallFailed(async (error) => {
		const reason = error instanceof Error ? error.message : String(error);
		try {
			await startStack();
		} catch (failure) {
			dialog.showErrorBox('AI Shuffle could not restart', `The update could not be installed: ${reason}\n\nStarting AI Shuffle again also failed: ${failure instanceof Error ? failure.message : String(failure)}`);
			return;
		}
		// Back on the worker UI, the update button and the bell show the failure
		// (the updater keeps it on the staged update). Without that UI there is
		// nowhere else to say why the update did not install.
		if (supervisor?.state.phase !== 'ready') dialog.showErrorBox('Update could not be installed', reason);
	});

	// Set once a quit kills the worker; a graceful stop still settling in the
	// background must not reopen the app's state after that.
	let forcedQuit = false;
	// A first boot that never reached the database is retried on the next launch, not marked failed.
	const deferBoot = async (): Promise<void> => {
		if (stackStarted || !applications) return;
		await applications.deferBoot().catch(error => console.error('Could not record the unstarted application', error));
	};
	const quitGuard = new QuitGuard({
		activeSessionCount: () => supervisor?.activeSessionCount() ?? Promise.resolve(0),
		confirm: (activeCount) => showCloseDialog(window.browserWindow, activeCount, false, false, supervisor?.remoteWorkers ?? []),
		stop: async () => {
			quitting = true;
			try {
				await initialization?.catch(() => {});
				// Do not stop the database if session cleanup failed. Keep the app
				// open so the user can retry rather than stranding another session.
				if (supervisor && !supervisor.state.external) await supervisor.stop();
				if (postgres) await postgres.stop();
				if (supervisor && !supervisor.state.external) await supervisor.clearConnectionFile();
				updater.stop();
				await deferBoot();
			} catch (error) {
				if (!forcedQuit) quitting = false;
				throw error;
			}
		},
		forceStop: async () => {
			quitting = true;
			forcedQuit = true;
			updater.stop();
			// The worker never confirmed its sessions stopped: end it without asking again.
			if (supervisor && !supervisor.state.external) await supervisor.stop({ force: true });
			if (postgres) await postgres.stop();
			if (supervisor && !supervisor.state.external) await supervisor.clearConnectionFile();
			await deferBoot();
		},
		quit: () => app.quit(),
		failed: (_error, offerForce) =>
			// A failed renderer must never turn an error into permission to quit.
			showCloseDialog(window.browserWindow, null, true, offerForce).catch(() => false)
	});
	// Windows/Linux window close must be intercepted BEFORE its renderer dies.
	// On macOS closing the window leaves the app running; Cmd+Q uses before-quit.
	window.onClose = (event) => {
		if (process.platform === 'darwin' || quitGuard.canQuit) return;
		event.preventDefault();
		void quitGuard.request();
	};
	app.on('before-quit', (event) => {
		if (quitGuard.canQuit) return;
		event.preventDefault();
		void quitGuard.request();
	});
	app.on('activate', () => void open());

	// "Agents run as you": once, before the first worker ever starts.
	// Until it is accepted, a dock click or the tray's Open must not start the worker.
	// Isolated test profiles are driven by scripts, not people.
	if (!isolation && !(await ensureAgentAccessAcknowledged(DisclosureStore.forProfile(userData), () => showAgentAccess(true)))) {
		app.quit();
		return;
	}

	accepted = true;
	await open();
	updater.start();
	installScreenshotHook(window);

	async function showAgentAccess(firstRun: boolean): Promise<'continue' | 'quit'> {
		const options = {
			type: 'warning' as const,
			title: AGENT_ACCESS.title,
			message: AGENT_ACCESS.message,
			detail: agentAccessDetail(),
			buttons: firstRun ? ['I understand, continue', 'Quit'] : ['OK'],
			defaultId: 0,
			cancelId: firstRun ? 1 : 0,
			noLink: true
		};
		if (firstRun) {
			// Older installed launchers start this process with SW_HIDE, which Windows
			// applies to the first window shown. A parentless dialog would be that
			// window and stay invisible, so show the main window (which retries a
			// suppressed show) first and let it own the dialog. Nothing starts yet.
			await window.showPage('status');
			window.focus();
		}
		const parent = window.browserWindow;
		const { response } = parent ? await dialog.showMessageBox(parent, options) : await dialog.showMessageBox(options);
		return response === 0 ? 'continue' : 'quit';
	}

	async function open(): Promise<void> {
		if (!accepted) return;
		if (window.browserWindow) {
			window.focus();
			// The first-run disclosure showed this window before anything started.
			if (!initialized) void startStack();
			return;
		}
		if (devUrl) {
			await window.loadWorker(devUrl);
			return;
		}
		// macOS keeps the app and its worker running after the window closes;
		// a new window goes straight back to the running worker.
		const state = supervisor?.state;
		if (state?.phase === 'ready') {
			loadRetries = 0;
			await window.loadWorker(state.url);
			return;
		}
		await window.showPage('status');
		void startStack();
	}
}

/** Remove this build's own aishuffle:// registration from an earlier version, if it is still there. */
function forgetProtocolHandler(protocol: string, installedExecutable: string | undefined, managed: ReturnType<typeof managedContext>): void {
	const handler: [string?, string[]?] | null = installedExecutable ? [installedExecutable]
		: managed ? [managed.application.node, [path.join(managed.application.desktopDir, 'scripts/bootstrap.mjs'), '--root', managed.root]]
			: app.isPackaged ? [] : null;
	if (!handler) return;
	try {
		if (app.isDefaultProtocolClient(protocol, ...handler)) app.removeAsDefaultProtocolClient(protocol, ...handler);
	} catch (error) {
		console.error('Could not remove the old aishuffle:// handler', error);
	}
}

function safeStorageCipher(): Cipher {
	try {
		if (!safeStorage.isEncryptionAvailable()) return plainCipher;
	} catch {
		return plainCipher;
	}
	return {
		available: () => true,
		encrypt: (text) => safeStorage.encryptString(text),
		decrypt: (data) => safeStorage.decryptString(data)
	};
}

/**
 * `SHUFFLE_DESKTOP_SHOT=/path/out.png` captures the window a few seconds after
 * load and quits. `SHUFFLE_DESKTOP_SHOT_JS` runs a snippet in the page first
 * (for example to open a feature page) and waits a moment for it to settle.
 */
function installScreenshotHook(window: MainWindow): void {
	const target = process.env.SHUFFLE_DESKTOP_SHOT;
	if (app.isPackaged || !target) return;
	const delay = Number(process.env.SHUFFLE_DESKTOP_SHOT_DELAY ?? 4000);
	const script = process.env.SHUFFLE_DESKTOP_SHOT_JS;
	setTimeout(async () => {
		try {
			const win = window.browserWindow;
			if (!win) return;
			if (script) {
				await win.webContents.executeJavaScript(script, true);
				await new Promise((resolve) => setTimeout(resolve, 2000));
			}
			const fs = await import('node:fs/promises');
			try {
				const image = await win.webContents.capturePage();
				await fs.writeFile(target, image.toPNG());
				console.log(`screenshot written to ${target}`);
			} catch (error) {
				// Headless CI (xvfb, no GPU) sometimes cannot composite a capture.
				// Record what loaded instead so the smoke run still proves the
				// shell booted and rendered the page.
				const title = await win.webContents.executeJavaScript('document.title', true).catch(() => '');
				const report = [`capture failed: ${String(error)}`, `url: ${win.webContents.getURL()}`, `title: ${title}`, ''];
				await fs.writeFile(`${target}.txt`, report.join('\n'));
				console.log(`screenshot unavailable, wrote ${target}.txt`);
			}
		} catch (error) {
			console.error('screenshot hook failed', error);
		} finally {
			app.quit();
		}
	}, delay);
}
