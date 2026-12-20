// The camera policy in real Electron: the compiled navigation.js, capture.js
// and preload answering real getUserMedia/getDisplayMedia calls from a real
// page. Headless Linux only (no display, no real camera: Chromium's fake
// device; the native dialog is a scripted click; see
// helpers/capture-electron-entry.cjs).
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { promises as fs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { installedElectron, NO_ELECTRON } from './helpers/electron-binary.mjs';

const desktop = fileURLToPath(new URL('..', import.meta.url));
const electron = installedElectron();

test('camera: real Electron asks every time, only for the main window\'s page, and refuses screen capture before any grant', {
	skip: process.platform !== 'linux' ? 'headless Electron runs on Linux only' : electron ? false : NO_ELECTRON,
	timeout: 120000
}, async (t) => {
	const root = await fs.mkdtemp(path.join(os.tmpdir(), 'shuffle-capture-test-'));
	t.after(() => fs.rm(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 }));
	const report = path.join(root, 'report.json');
	const env = {
		...process.env,
		SHUFFLE_CAPTURE_DIST: path.join(desktop, 'dist'),
		SHUFFLE_CAPTURE_REPORT: report,
		SHUFFLE_CAPTURE_PROFILE: path.join(root, 'profile')
	};
	delete env.ELECTRON_RUN_AS_NODE;
	let output = '';
	await new Promise((resolve, reject) => {
		const child = spawn(electron, ['--no-sandbox', '--ozone-platform=headless', '--disable-gpu', path.join(desktop, 'test/helpers/capture-electron-entry.cjs')], {
			env,
			stdio: ['ignore', 'pipe', 'pipe'],
			timeout: 100000
		});
		child.stdout.on('data', (chunk) => { output += chunk; });
		child.stderr.on('data', (chunk) => { output += chunk; });
		child.once('error', reject);
		child.once('exit', (code) => (code === 0 ? resolve() : reject(new Error(`Electron exited ${code}:\n${output.slice(-4000)}`))));
	});
	const r = JSON.parse(await fs.readFile(report, 'utf8'));
	const seen = (label) => r[`${label}:seen`];
	assert.equal(r.focused, true, 'the headless window takes focus');

	// The web UI learns through the real preload what a call can use here.
	assert.equal(r.callVideo, '["camera"]');

	// The microphone is unchanged: granted with no prompt.
	assert.equal(r.mic, 'ok audio');
	assert.deepEqual(seen('mic').dialogs, []);

	// The camera: a native prompt every time, Cancel the default; a no is NotAllowedError.
	assert.equal(r.camera, 'ok video');
	assert.equal(r.cameraAgain, 'ok video', 'nothing is remembered: asked again');
	for (const label of ['camera', 'cameraAgain', 'cameraDeclined']) {
		assert.equal(seen(label).dialogs.length, 1, label);
		assert.deepEqual(seen(label).dialogs[0].buttons, ['Turn on camera', 'Cancel'], label);
		assert.equal(seen(label).dialogs[0].defaultId, 1, label);
		assert.equal(seen(label).dialogs[0].cancelId, 1, label);
	}
	assert.equal(r.cameraDeclined, 'err NotAllowedError');
	assert.equal(r.cameraWithMic, 'err NotAllowedError', 'the camera is asked for on its own');
	assert.deepEqual(seen('cameraWithMic').dialogs, []);

	// Screen capture, through getDisplayMedia or the legacy constraints: refused up front, nothing listed, the page left running.
	for (const label of ['screen', 'screenWithAudio', 'legacyDesktop']) assert.equal(r[label], 'err NotAllowedError', label);
	// Chromium ends the legacy tab source with its own error; it is never granted either way.
	assert.match(r.legacyTab, /^err /);
	assert.deepEqual(seen('screen').dialogs, []);
	assert.deepEqual(seen('screen').decisions, [], 'never even reached the camera prompt');
	assert.equal(seen('screen').sources, 0);
	assert.equal(r.screenRendererAlive, true);

	// An iframe on the worker's own origin, another window in the app's session, a background window and an API page: no prompt.
	assert.equal(r.iframeCamera, 'err NotAllowedError');
	assert.equal(r.otherWindow, 'err NotAllowedError');
	assert.equal(r.background, 'err NotAllowedError');
	assert.equal(r.backgroundApplied, true, 'the window really was in the background');
	assert.equal(r.endpoint, 'err NotAllowedError');
	for (const label of ['iframe', 'otherWindow', 'background', 'endpoint']) {
		assert.deepEqual(seen(label).dialogs, [], label);
		assert.deepEqual(seen(label).decisions, [false], label);
	}

	// A reload while the prompt is open: the late yes does not count.
	assert.equal(seen('reloaded').dialogs.length, 1);
	assert.deepEqual(seen('reloaded').decisions, [false]);
	assert.equal(r.crashes, 0, 'no application renderer is ever stopped');
});
