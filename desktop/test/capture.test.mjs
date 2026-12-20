import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import vm from 'node:vm';

const WORKER = 'http://127.0.0.1:8000';

/** dist/main/capture.js against a fake Electron whose prompts the test answers. */
function loadCapture({ status = 'granted' } = {}) {
	const calls = { dialogs: [], asked: 0 };
	const answers = { dialogs: [], ask: true };
	const electron = {
		dialog: {
			showMessageBox: (win, options) => {
				calls.dialogs.push({ win, options });
				const next = answers.dialogs.shift();
				return typeof next === 'function' ? next(options) : Promise.resolve({ response: next ?? options.cancelId });
			}
		},
		systemPreferences: {
			getMediaAccessStatus: () => status,
			askForMediaAccess: async () => { calls.asked += 1; return answers.ask; }
		}
	};
	const file = new URL('../dist/main/capture.js', import.meta.url);
	const module = { exports: {} };
	vm.runInNewContext(readFileSync(file, 'utf8'), {
		module, exports: module.exports, process, URL, console, setTimeout, AbortController,
		require: (id) => (id === 'electron' ? electron : createRequire(file)(id))
	});
	return { capture: module.exports, calls, answers };
}

/** The main window showing the worker app, in front. */
function fakeWindow(url = `${WORKER}/`) {
	const contents = new EventEmitter();
	contents.url = url;
	contents.getURL = () => contents.url;
	contents.destroyed = false;
	contents.isDestroyed = () => contents.destroyed;
	const win = { webContents: contents, visible: true, minimized: false, focused: true };
	win.isDestroyed = () => false;
	win.isVisible = () => win.visible;
	win.isMinimized = () => win.minimized;
	win.isFocused = () => win.focused;
	return win;
}

function policy(loaded, win, { origin = () => WORKER, platform = 'linux' } = {}) {
	return new loaded.capture.CapturePolicy({ window: () => win, origin }, platform);
}

/** Runs a camera request and resolves with its answer. */
function ask(p, contents, details = { requestingUrl: `${WORKER}/`, isMainFrame: true }) {
	return new Promise((resolve) => p.camera(contents, details, resolve));
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

test('camera: only the main window\'s top frame on the worker app, in front, reaches the prompt', async () => {
	const loaded = loadCapture();
	const win = fakeWindow();
	const p = policy(loaded, win);
	const refused = async (contents, details, why) => {
		assert.equal(await ask(p, contents, details), false, why);
	};
	await refused(win.webContents, { requestingUrl: `${WORKER}/`, isMainFrame: false }, 'an iframe');
	await refused(win.webContents, { requestingUrl: 'https://cdn.example.com/', isMainFrame: true }, 'another origin');
	await refused(fakeWindow().webContents, undefined, 'another window, even on the worker origin');
	await refused(null, undefined, 'no contents');
	win.focused = false;
	await refused(win.webContents, undefined, 'in the background');
	win.focused = true;
	win.minimized = true;
	await refused(win.webContents, undefined, 'minimised');
	win.minimized = false;
	win.visible = false;
	await refused(win.webContents, undefined, 'hidden');
	win.visible = true;
	for (const url of [`${WORKER}/api/v1/files/x`, `${WORKER}/ws/chat`, 'file:///opt/app/src/pages/worker.html', 'http://127.0.0.1:8001/']) {
		win.webContents.url = url;
		await refused(win.webContents, { requestingUrl: url, isMainFrame: true }, url);
	}
	win.webContents.url = `${WORKER}/`;
	const none = policy(loaded, win, { origin: () => null });
	assert.equal(await ask(none, win.webContents), false, 'the status page');
	assert.equal(loaded.calls.dialogs.length, 0, 'none of them saw a prompt');

	loaded.answers.dialogs.push(0);
	assert.equal(await ask(p, win.webContents), true);
	loaded.answers.dialogs.push(0);
	assert.equal(await ask(p, win.webContents), true, 'asked again: nothing is remembered');
	loaded.answers.dialogs.push(1);
	assert.equal(await ask(p, win.webContents), false, 'Cancel');
	assert.equal(await ask(p, win.webContents), false, 'closing the dialog is Cancel');
	assert.equal(loaded.calls.dialogs.length, 4);
	const [{ win: parent, options }] = loaded.calls.dialogs;
	assert.equal(parent, win, 'the dialog belongs to the main window');
	assert.equal(options.defaultId, options.cancelId, 'Cancel is the default');
	assert.equal(options.buttons[options.cancelId], 'Cancel');
	assert.equal(options.buttons[0], 'Turn on camera');
});

test('camera: one prompt at a time, and a change while it is open refuses the late yes', async () => {
	const loaded = loadCapture();
	const win = fakeWindow();
	const p = policy(loaded, win);
	let release;
	loaded.answers.dialogs.push(() => new Promise((resolve) => { release = resolve; }));
	const first = ask(p, win.webContents);
	await flush();
	assert.equal(await ask(p, win.webContents), false, 'a second request while the first prompt is open');
	release({ response: 0 });
	assert.equal(await first, true);

	// Navigation closes the open prompt (its signal) and refuses it.
	let signal;
	loaded.answers.dialogs.push((options) => { signal = options.signal; return new Promise((resolve) => { release = resolve; }); });
	const navigated = ask(p, win.webContents);
	await flush();
	win.webContents.emit('did-start-navigation', {}, `${WORKER}/`, true, true);
	assert.equal(signal.aborted, false, 'an in-page navigation keeps the document');
	win.webContents.emit('did-start-navigation', {}, `${WORKER}/`, false, false);
	assert.equal(signal.aborted, false, 'a subframe navigation keeps it too');
	win.webContents.emit('did-start-navigation', {}, `${WORKER}/`, false, true);
	assert.equal(signal.aborted, true);
	release({ response: 0 });
	assert.equal(await navigated, false);

	for (const change of [
		() => { win.minimized = true; },
		() => { win.visible = false; },
		() => win.webContents.emit('render-process-gone'),
		() => win.webContents.emit('destroyed'),
		() => { win.webContents.url = `${WORKER}/api/v1/x`; }
	]) {
		win.minimized = false;
		win.visible = true;
		win.webContents.url = `${WORKER}/`;
		loaded.answers.dialogs.push(() => { change(); return Promise.resolve({ response: 0 }); });
		assert.equal(await ask(p, win.webContents), false, String(change));
	}
	win.minimized = false;
	win.visible = true;
	win.webContents.url = `${WORKER}/`;

	// The worker the window shows changes while the prompt is open.
	let origin = WORKER;
	const moving = policy(loaded, win, { origin: () => origin });
	loaded.answers.dialogs.push(() => { origin = 'http://127.0.0.1:8002'; return Promise.resolve({ response: 0 }); });
	assert.equal(await ask(moving, win.webContents), false);

	// A failing prompt is a no, and frees the next request.
	loaded.answers.dialogs.push(() => Promise.reject(new Error('gone')));
	const warn = console.warn;
	console.warn = () => {};
	try {
		assert.equal(await ask(p, win.webContents), false);
	} finally {
		console.warn = warn;
	}
	loaded.answers.dialogs.push(0);
	assert.equal(await ask(p, win.webContents), true);
});

test('camera: the operating system\'s own camera setting is respected', async () => {
	for (const platform of ['win32', 'darwin']) {
		for (const status of ['denied', 'restricted']) {
			const loaded = loadCapture({ status });
			const win = fakeWindow();
			assert.equal(await ask(policy(loaded, win, { platform }), win.webContents), false, `${platform} ${status}`);
			assert.equal(loaded.calls.dialogs.length, 0, 'refused without asking');
		}
	}
	// macOS asks its own question the first time, after ours.
	const loaded = loadCapture({ status: 'not-determined' });
	const win = fakeWindow();
	const mac = policy(loaded, win, { platform: 'darwin' });
	loaded.answers.dialogs.push(0);
	loaded.answers.ask = false;
	assert.equal(await ask(mac, win.webContents), false, 'the OS said no');
	loaded.answers.dialogs.push(0);
	loaded.answers.ask = true;
	assert.equal(await ask(mac, win.webContents), true);
	assert.equal(loaded.calls.asked, 2);
	loaded.answers.dialogs.push(1);
	assert.equal(await ask(mac, win.webContents), false);
	assert.equal(loaded.calls.asked, 2, 'our Cancel never reaches the OS question');
	// Linux has no OS setting to read: the prompt decides.
	const linux = loadCapture({ status: 'denied' });
	const linuxWindow = fakeWindow();
	linux.answers.dialogs.push(0);
	assert.equal(await ask(policy(linux, linuxWindow), linuxWindow.webContents), true);
	assert.equal(linux.calls.dialogs.length, 1);
});

test('camera: the preload advertises exactly the sources the policy supports, and no screen', () => {
	const { capture } = loadCapture();
	const exposed = {};
	vm.runInNewContext(readFileSync(new URL('../dist/preload/index.js', import.meta.url), 'utf8'), {
		exports: {}, process, window: { location: { protocol: 'http:' } },
		require: () => ({ contextBridge: { exposeInMainWorld: (name, value) => { exposed[name] = value; } }, ipcRenderer: { sendSync: () => null } })
	});
	assert.deepEqual([...exposed.shuffleDesktop.callVideo], [...capture.CALL_VIDEO_SOURCES]);
	assert.deepEqual([...exposed.shuffleDesktop.callVideo], ['camera']);
	assert.equal(exposed.shuffleDesktop.callVideo.every((source) => typeof source === 'string'), true);
});

test('camera: only app pages of the worker origin count', () => {
	const { capture } = loadCapture();
	assert.equal(capture.workerAppPage(`${WORKER}/chat`, WORKER), true);
	assert.equal(capture.workerAppPage(`${WORKER}/apis`, WORKER), true);
	assert.equal(capture.workerAppPage(`${WORKER}/api/x`, WORKER), false);
	assert.equal(capture.workerAppPage(`${WORKER}/ws`, WORKER), false);
	assert.equal(capture.workerAppPage('http://localhost:8000/', WORKER), false);
	assert.equal(capture.workerAppPage(`${WORKER}/`, null), false);
});
