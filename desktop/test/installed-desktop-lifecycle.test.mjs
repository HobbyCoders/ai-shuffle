import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { closeInstalledDesktop, debuggerPorts } from '../scripts/installed-desktop-lifecycle.mjs';
const { QuitGuard } = createRequire(import.meta.url)('../dist/main/quit.js');
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
const tick = () => new Promise(resolve => setImmediate(resolve));
function debuggerClient() {
 const browser = new EventEmitter();
 let connected = true;
 browser.closes = 0;
 browser.isConnected = () => connected;
 browser.disconnect = () => { connected = false; browser.emit('disconnected'); };
 browser.close = async () => { browser.closes++; browser.disconnect(); };
 return browser;
}

test('worker stop does not finish close while QuitGuard is still shutting down PostgreSQL', async () => {
 const browser = debuggerClient(), workerStopped = deferred(), postgresStopped = deferred();
 let quitting;
 const guard = new QuitGuard({
  activeSessionCount: async () => 0, confirm: async () => true,
  stop: async () => { workerStopped.resolve(); await postgresStopped.promise; },
  quit: () => browser.disconnect(),
  failed: error => { throw error; }
 });
 const page = { isClosed: () => false, evaluate: async () => { quitting = guard.request(); } };
 let finished = false;
 const closing = closeInstalledDesktop(page, browser, () => workerStopped.promise).then(() => { finished = true; });
 await workerStopped.promise;
 await tick();
 assert.equal(guard.canQuit, false);
 assert.equal(finished, false, 'must not start the next launch against the old window/lock');
 assert.equal(browser.closes, 0, 'client-side disconnect is not proof that Electron exited');
 postgresStopped.resolve();
 await quitting;
 await closing;
 assert.equal(guard.canQuit, true);
 assert.equal(browser.closes, 1);
 assert.equal(browser.listenerCount('disconnected'), 0);
});

test('a worker that stopped without Electron exiting fails instead of detaching and relaunching', async () => {
 const browser = debuggerClient();
 const page = { isClosed: () => false, evaluate: async () => {} };
 await assert.rejects(closeInstalledDesktop(page, browser, async () => {}, 0), /Installed Electron did not exit/);
 assert.equal(browser.closes, 0);
 assert.equal(browser.listenerCount('disconnected'), 0);
});

test("the updated app's own debugger port wins over a DevToolsActivePort the launcher left behind", () => {
 // Run 38983878672: the app's write failed with a sharing violation, so the file kept the launcher's port 57484.
 const launch = '\r\nDevTools listening on ws://127.0.0.1:57520/devtools/browser/3e93bb74\r\n[2516:ERROR:devtools_http_handler.cc:305] Error writing DevTools active port to file\r\n';
 assert.deepEqual(debuggerPorts(launch, '57484\n/devtools/browser/56969aac'), ['57520', '57484']);
 assert.deepEqual(debuggerPorts('DevTools listening on ws://127.0.0.1:1111/a\nDevTools listening on ws://127.0.0.1:2222/b\n', null), ['2222', '1111']);
 // The older installer runs its app in the launcher itself: only the file names a port.
 assert.deepEqual(debuggerPorts('', '59010\n/devtools'), ['59010']);
 assert.deepEqual(debuggerPorts('', 'garbage'), []);
});
