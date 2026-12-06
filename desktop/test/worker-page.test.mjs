import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { test } from 'node:test';

const code = readFileSync(new URL('../src/pages/worker.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../src/pages/worker.html', import.meta.url), 'utf8');
const tick = () => new Promise((resolve) => setImmediate(resolve));

function page({ state = { phase: 'starting', postgres: { phase: 'starting' } }, getState, restart, openUi, updates, search = '' } = {}) {
 const elements = new Map([...html.matchAll(/<[^>]+\bid="([^"]+)"[^>]*>/g)].map(([tag, id]) => [id, {
  hidden: /\bhidden\b/.test(tag), disabled: false, open: false, textContent: '', dataset: {},
  scrollTop: 0, clientHeight: 100, scrollHeight: 100, listeners: {},
  addEventListener(name, listener) { this.listeners[name] = listener; }
 }]));
 const timers = new Map(); let nextTimer = 0; let onState; let onLog;
 const calls = { tail: 0, restart: 0, openLogs: 0, openUi: 0 };
 const bridge = {
  getState: getState || (() => Promise.resolve(state)),
  onState: (callback) => { onState = callback; }, onLog: (callback) => { onLog = callback; },
  tail: async () => { calls.tail++; return ['test diagnostic entry']; },
  restart: async () => { calls.restart++; if (restart) await restart(); },
  openLogs: () => { calls.openLogs++; },
  openUi: async () => { calls.openUi++; if (openUi) await openUi(); }
 };
 vm.runInNewContext(code, {
  window: { location: { search }, shuffleDesktop: { version: 'test', updates }, shuffleDesktopWorker: bridge },
  document: { getElementById: (id) => { assert.ok(elements.has(id), `unknown element ${id}`); return elements.get(id); } },
  URLSearchParams, Error,
  setTimeout(callback, delay) { const id = ++nextTimer; timers.set(id, { callback, delay }); return id; },
  clearTimeout: (id) => timers.delete(id)
 });
 return { el: (id) => elements.get(id), calls, timers, emit: (state) => onState(state), log: () => onLog(), bridge };
}

test('startup remains independent of the update service, including startup failures', async () => {
 const updates = new Proxy({}, { get() { assert.fail('splash must not access the update service'); } });
 const p = page({ updates }); await tick();
 assert.equal(p.el('status').dataset.mode, 'starting');
 p.emit({ phase: 'failed', error: 'Local startup failed' });
 assert.equal(p.el('status-error').textContent, 'Local startup failed');
 assert.equal(p.el('restart').hidden, false);
});

test('credential protection failure surfaces exact error and can retry without stale failure', async () => {
 const failed = { phase: 'idle', postgres: { phase: 'failed', error: 'Could not protect the local credential directory.' } };
 const p = page({ state: failed }); await tick();
 assert.equal(p.el('status').dataset.mode, 'failed');
 assert.equal(p.el('status-heading').textContent, 'Your local database could not start');
 assert.equal(p.el('status-error').textContent, failed.postgres.error);
 assert.equal(p.el('status-error').hidden, false); assert.equal(p.el('restart').hidden, false);
 assert.equal(p.timers.size, 0);
 p.bridge.getState = async () => ({ phase: 'starting', postgres: { phase: 'ready' } });
 await p.el('restart').listeners.click();
 assert.equal(p.calls.restart, 1); assert.equal(p.el('status-error').hidden, true);
 assert.equal(p.el('status').dataset.mode, 'starting'); assert.equal(p.el('restart').disabled, false);
 p.emit({ phase: 'ready', postgres: { phase: 'ready' } });
 assert.equal(p.el('status').dataset.mode, 'ready');
});

test('retry rejection provides actionable visible error and permits another attempt', async () => {
 const p = page({ state: { phase: 'stopped' }, restart: () => { throw new Error('Restart service unavailable'); } }); await tick();
 await p.el('restart').listeners.click();
 assert.equal(p.el('status').dataset.mode, 'failed');
 assert.equal(p.el('status-error').textContent, 'Restart service unavailable');
 assert.equal(p.el('restart').hidden, false); assert.equal(p.el('restart').disabled, false);
 await p.el('restart').listeners.click(); assert.equal(p.calls.restart, 2);
});

test('navigation failure persists through status events and is cleared only by retry', async () => {
 const p = page({ search: '?error=Failed%20to%20load%20app', state: { phase: 'ready' } }); await tick();
 assert.equal(p.el('status-error').textContent, 'Failed to load app');
 p.emit({ phase: 'ready' }); assert.equal(p.el('status').dataset.mode, 'failed');
 await p.el('restart').listeners.click(); assert.equal(p.el('status-error').hidden, true);
 assert.equal(p.el('status').dataset.mode, 'ready');
});

test('unavailable status bridge is a visible error rather than an endless splash', async () => {
 const p = page({ getState: () => Promise.reject(new Error('IPC unavailable')) }); await tick();
 assert.equal(p.el('status').dataset.mode, 'failed');
 assert.equal(p.el('status-error').textContent, 'IPC unavailable');
 assert.equal(p.el('restart').hidden, false);
});
