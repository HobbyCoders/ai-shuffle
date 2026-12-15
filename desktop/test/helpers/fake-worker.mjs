// Stand-in for `python -m app.main` in supervisor tests: answers the health
// routes the desktop probes, reports the attach token hash like the real
// /health, refuses other routes without the listener token, records every
// spawn, and can crash or freeze shortly after becoming ready.
import http from 'node:http';
import { createHash } from 'node:crypto';
import { appendFileSync, readFileSync } from 'node:fs';

const port = Number(process.env.PORT);
const token = process.env.SHUFFLE_DESKTOP_ATTACH_TOKEN;
// Like the real worker's local gate: everything but health needs the listener token.
const listener = process.env.SHUFFLE_DESKTOP_LISTENER_TOKEN;
const exitAfterReady = Number(process.env.FAKE_WORKER_EXIT_AFTER_READY || 0);
// Answers /health but never /health/ready, like a worker stuck in its lifespan.
const neverReady = process.env.FAKE_WORKER_NEVER_READY === '1';
if (process.env.FAKE_WORKER_LOG) appendFileSync(process.env.FAKE_WORKER_LOG, `${process.pid} ${token ?? '-'} ${listener ?? '-'}\n`);
// Dies during start-up with a message on stderr, like a bad setting would.
if (process.env.FAKE_WORKER_EXIT_BEFORE_READY) {
	process.stderr.write('fatal: could not parse settings\n');
	process.exit(Number(process.env.FAKE_WORKER_EXIT_BEFORE_READY));
}
// The first spawn freezes once the supervisor has published it ready: it keeps
// its port and its process, answers nothing and ignores a polite stop, like a
// wedged interpreter. Later spawns stay healthy.
const freezeFirstSpawn = process.env.FAKE_WORKER_FREEZE_FIRST === '1'
	&& readFileSync(process.env.FAKE_WORKER_LOG, 'utf8').trim().split('\n').length === 1;
// A revision older than /health/live answers it with 404.
const noLiveRoute = process.env.FAKE_WORKER_NO_LIVE_ROUTE === '1';
let frozen = false;
let exiting = false;
let reportedReady = false;
const started = Date.now();
const timing = (event) => process.stdout.write(`fake-worker: ${event} at ${Date.now() - started}ms\n`);
// HTTP /health/ready precedes identity verification, persistence and startup
// sync. The test supervisor acknowledges its *published* ready state explicitly.
process.on('SIGUSR2', () => {
	if (freezeFirstSpawn && !frozen) {
		frozen = true;
		timing('frozen after supervisor ready');
	}
	if (exitAfterReady && !exiting) {
		exiting = true;
		timing('crash armed after supervisor ready');
		setTimeout(() => { timing('exiting (3)'); process.exit(3); }, exitAfterReady);
	}
});
const server = http.createServer((req, res) => {
	// A frozen worker accepts the connection and never answers it. The arrival
	// times let a test read the supervisor's check cadence.
	if (frozen) {
		if (req.url === '/health/live') timing('silent check');
		return;
	}
	res.setHeader('content-type', 'application/json');
	if (req.url === '/health/live') {
		if (noLiveRoute) res.statusCode = 404;
		return res.end(noLiveRoute ? '{}' : '{"status":"alive"}');
	}
	if (req.url === '/health') {
		res.end(JSON.stringify({ status: 'healthy', service: 'ai-shuffle', version: 'test', ...(token ? { attach: createHash('sha256').update(token).digest('hex') } : {}) }));
		return;
	}
	if (req.url === '/health/ready') {
		if (neverReady) {
			res.statusCode = 503;
			return res.end('{"status":"starting"}');
		}
		res.end('{"status":"ready"}');
		if (!reportedReady) { reportedReady = true; timing('HTTP ready'); }
		return;
	}
	if (listener && req.headers['x-shuffle-desktop-listener'] !== listener) {
		res.statusCode = 403;
		return res.end('{"detail":"Desktop listener token required"}');
	}
	if (req.url === '/api/v1/network/startup-sync' && req.method === 'POST') {
		// Deliberately stretch the gap between HTTP readiness and supervisor readiness.
		setTimeout(() => res.end('{"status":"synced","peers":0}'), Number(process.env.FAKE_WORKER_SYNC_DELAY_MS || 0));
		return;
	}
	if (req.url === '/api/v1/owner/handoff' && req.method === 'POST') return res.end('{"path":"/api/v1/owner/handoff?token=one-time","expires_in":60}');
	if (req.url === '/api/v1/internal/desktop/stop-sessions') return res.end('{"stopped":true}');
	if (req.url === '/api/v1/internal/desktop/active-sessions') return res.end('{"active_sessions":0}');
	res.statusCode = 404;
	res.end('{}');
});
server.listen(port, '127.0.0.1');
process.on('SIGTERM', () => { if (!frozen) process.exit(0); });
