// Real Electron entry for capture-electron.test.mjs: the compiled permission
// policy, camera prompt and preload, running in headless Electron with
// Chromium's fake camera. The native dialog is a scripted stand-in (a person
// clicking), so no real screen, camera or approval is involved.
// Writes a JSON report to the path in SHUFFLE_CAPTURE_REPORT.
const { app, BrowserWindow, desktopCapturer, dialog, ipcMain } = require('electron');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

const dist = process.env.SHUFFLE_CAPTURE_DIST;
const report = process.env.SHUFFLE_CAPTURE_REPORT;
app.commandLine.appendSwitch('use-fake-device-for-media-stream');
app.setPath('userData', process.env.SHUFFLE_CAPTURE_PROFILE);

const { installPermissionPolicy } = require(path.join(dist, 'main/navigation.js'));
const { CapturePolicy } = require(path.join(dist, 'main/capture.js'));
const { PARTITION } = require(path.join(dist, 'main/window.js'));

// What the scripted person answers (0 = "Turn on camera"); a function is something that happens while the dialog is open, then a yes.
const script = [];
const seen = { dialogs: [], sources: 0 };
dialog.showMessageBox = async (_win, options) => {
	seen.dialogs.push({ message: options.message, buttons: options.buttons, defaultId: options.defaultId, cancelId: options.cancelId });
	let answer = script.length ? script.shift() : options.cancelId;
	if (typeof answer === 'function') {
		answer();
		await new Promise((resolve) => setTimeout(resolve, 500));
		answer = 0;
	}
	return { response: answer, checkboxChecked: false };
};
// Nothing may even list the screens.
desktopCapturer.getSources = async () => { seen.sources += 1; return []; };
ipcMain.on('desktop:info', (event) => { event.returnValue = { platform: process.platform, version: 'test' }; });

const page = `<!doctype html><title>worker</title><body><iframe id="frame" src="/frame"></iframe></body>`;

app.whenReady().then(async () => {
	const server = http.createServer((request, response) => {
		response.setHeader('content-type', 'text/html');
		response.end(request.url === '/frame' ? '<!doctype html><title>frame</title>' : page);
	}).listen(0, '127.0.0.1');
	await new Promise((resolve) => server.once('listening', resolve));
	const origin = `http://127.0.0.1:${server.address().port}`;

	let main = null;
	const capture = new CapturePolicy({ window: () => main, origin: () => origin });
	// Record what the camera prompt decided.
	const decisions = [];
	const camera = capture.camera.bind(capture);
	capture.camera = (contents, details, callback) => camera(contents, details, (granted) => { decisions.push(granted); callback(granted); });
	installPermissionPolicy(() => origin, capture);

	const webPreferences = { partition: PARTITION, sandbox: true, contextIsolation: true, preload: path.join(dist, 'preload/index.js') };
	main = new BrowserWindow({ show: true, webPreferences });
	let crashes = 0;
	const gone = new Promise((resolve) => main.webContents.on('render-process-gone', () => { crashes += 1; resolve('renderer gone'); }));
	await main.loadURL(`${origin}/`);
	main.focus();

	const results = {};
	const inPage = async (label, code, frame = null) => {
		console.log(`[capture] ${label}`);
		try {
			const target = frame ?? main.webContents;
			// A stopped renderer never answers.
			const late = new Promise((resolve) => setTimeout(() => resolve('no answer'), 10000));
			results[label] = await Promise.race([target.executeJavaScript(code, true), gone, late]);
		} catch (error) {
			results[label] = `threw ${error.message}`;
		}
	};
	const media = (call) => `${call}.then(s => { const kinds = s.getTracks().map(t => t.kind).join(','); s.getTracks().forEach(t => t.stop()); return 'ok ' + kinds; }, e => 'err ' + e.name)`;
	const snapshot = (label) => {
		results[`${label}:seen`] = { dialogs: seen.dialogs.map((d) => ({ ...d })), sources: seen.sources, decisions: [...decisions] };
		seen.dialogs = [];
		seen.sources = 0;
		decisions.length = 0;
	};

	results.focused = main.isFocused();
	await inPage('callVideo', 'JSON.stringify(window.shuffleDesktop.callVideo)');
	// The microphone is unchanged: granted with no prompt.
	await inPage('mic', media('navigator.mediaDevices.getUserMedia({ audio: true })'));
	snapshot('mic');
	// The camera: asked every time.
	script.push(0);
	await inPage('camera', media('navigator.mediaDevices.getUserMedia({ video: true })'));
	snapshot('camera');
	script.push(0);
	await inPage('cameraAgain', media('navigator.mediaDevices.getUserMedia({ video: true })'));
	snapshot('cameraAgain');
	script.push(1);
	await inPage('cameraDeclined', media('navigator.mediaDevices.getUserMedia({ video: true })'));
	snapshot('cameraDeclined');
	await inPage('cameraWithMic', media('navigator.mediaDevices.getUserMedia({ audio: true, video: true })'));
	snapshot('cameraWithMic');
	// Screen capture in any form: refused before any grant, with no prompt and no screen list.
	await inPage('screen', media('navigator.mediaDevices.getDisplayMedia({ video: true, audio: false })'));
	await inPage('screenWithAudio', media('navigator.mediaDevices.getDisplayMedia({ video: true, audio: true })'));
	await inPage('legacyDesktop', media("navigator.mediaDevices.getUserMedia({ video: { mandatory: { chromeMediaSource: 'desktop' } } })"));
	await inPage('legacyTab', media("navigator.mediaDevices.getUserMedia({ video: { mandatory: { chromeMediaSource: 'tab' } } })"));
	results.screenRendererAlive = crashes === 0 && !main.webContents.isCrashed();
	snapshot('screen');
	// An iframe on the worker's own origin gets no prompt.
	const frame = main.webContents.mainFrame.frames[0];
	await inPage('iframeCamera', media('navigator.mediaDevices.getUserMedia({ video: true })'), frame);
	snapshot('iframe');
	// A window that is not in front is refused without a prompt.
	main.blur();
	results.backgroundApplied = !main.isFocused();
	await inPage('background', media('navigator.mediaDevices.getUserMedia({ video: true })'));
	snapshot('background');
	main.focus();
	// Another window in the app's session, on the worker's own origin (a pop-up, a stale window): no prompt.
	const other = new BrowserWindow({ show: true, webPreferences });
	await other.loadURL(`${origin}/`);
	other.focus();
	results.otherWindow = await other.webContents.executeJavaScript(media('navigator.mediaDevices.getUserMedia({ video: true })'), true);
	other.destroy();
	snapshot('otherWindow');
	main.focus();
	// The main window showing a worker API response instead of the app: no prompt.
	await main.loadURL(`${origin}/api/v1/page`);
	await inPage('endpoint', media('navigator.mediaDevices.getUserMedia({ video: true })'));
	snapshot('endpoint');
	await main.loadURL(`${origin}/`);
	main.focus();
	// The page reloads while the prompt is open: the late yes does not count.
	script.push(() => main.webContents.reload());
	void main.webContents.executeJavaScript(media('navigator.mediaDevices.getUserMedia({ video: true })'), true).catch(() => {});
	await new Promise((resolve) => setTimeout(resolve, 1500));
	snapshot('reloaded');
	results.crashes = crashes;

	fs.writeFileSync(report, JSON.stringify(results, null, 2));
	server.close();
	app.quit();
}).catch((error) => {
	console.error(error);
	app.exit(1);
});
