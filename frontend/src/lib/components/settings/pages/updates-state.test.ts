import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({
	api: transport,
	getErrorMessage: (e: { detail?: string }, fallback: string) => e?.detail ?? fallback
}));

import {
	IMAGE_HINT,
	INSTALLER_URL,
	UpdatesState,
	describeWorker,
	installerHint,
	normalizeUpdateRuntimeStatus,
	withProviders
} from './updates-state.svelte';

const self = (phase: string, extra: Record<string, unknown> = {}) => ({
	device_id: 'self',
	device_name: 'Current worker',
	online: true,
	supported: true,
	phase,
	...extra
});

let state: UpdatesState;
let snapshots: ReturnType<typeof self>[][];

beforeEach(() => {
	vi.useFakeTimers();
	vi.resetAllMocks();
	snapshots = [];
	transport.get.mockImplementation(async (path: string) => {
		if (path === '/settings/application-updates') return { allow_updates: true, update_all_workers: false };
		const workers = snapshots.length > 1 ? snapshots.shift()! : snapshots[0];
		return { allow_updates: true, update_all_workers: false, workers };
	});
	transport.post.mockResolvedValue({ results: [{ device_id: 'self', device_name: 'Current worker', accepted: true, reason: 'Request queued' }] });
	state = new UpdatesState();
});
afterEach(() => {
	state.destroy();
	vi.useRealTimers();
});

async function ready() {
	await state.refresh();
	expect(state.policy?.allow_updates).toBe(true);
}

describe('connected-worker runtime status', () => {
	it('normalizes malformed peer metadata without borrowing the connected worker identity', async () => {
		await ready();
		snapshots = [[self('idle', {
			updater: { revision: 'not-a-revision', capabilities: ['refresh-updater-v1'], refresh: 'available' },
			diagnostics: { revision: 'bogus', total_elapsed_ms: -50, stages: 'malformed' }, private_path: '/private/worker'
		})]];
		await state.check();
		expect(state.rows?.[0].runtime?.updater).toEqual({ revision: null, capabilities: [], refresh: 'unknown' });
		expect(state.rows?.[0].runtime?.diagnostics).toBeNull();
		expect(state.rows?.[0].runtime).not.toHaveProperty('private_path');
	});

	it('keeps the last read-only report stale after a failed read and recovers on a fresh read', async () => {
		const status = { allow_updates: true, update_all_workers: false, supported: true, phase: 'idle', running_version: 'a'.repeat(40) };
		transport.get.mockResolvedValueOnce(status);
		await state.refresh();
		transport.get.mockRejectedValueOnce(new Error('offline'));
		await state.refresh();
		expect(state.runtimeStale).toBe(true);
		expect(state.runtime?.running_version).toBe(status.running_version);
		transport.get.mockResolvedValueOnce(status);
		await state.refresh();
		expect(state.runtimeStale).toBe(false);
		expect(transport.post).not.toHaveBeenCalled();
	});
});

describe('bounded runtime metadata normalization', () => {
	const unknown = { revision: null, capabilities: [], refresh: 'unknown' };
	const resident = { revision: 'b'.repeat(40), capabilities: ['refresh-updater-v1'], refresh: 'available' };
	const stage = { stage: 'tools_cache', elapsed_ms: 0, outcome: 'hit' };
	const diagnostics = { revision: null, total_elapsed_ms: 1500, stages: [stage] };

	it.each([null, undefined, [], 'legacy', 17, {}])('defaults missing/legacy root %j to unknown metadata', (value) => {
		const safe = normalizeUpdateRuntimeStatus(value);
		expect(safe.updater).toEqual(unknown);
		expect(safe.diagnostics).toBeNull();
		expect(safe.supported).toBe(false);
	});

	it.each([
		{ revision: 'invalid' }, { revision: 'a'.repeat(40) + '\n' }, { revision: 12 }, { revision: {} },
		{ capabilities: 'refresh-updater-v1' }, { capabilities: [null] }, { capabilities: ['unknown-capability'] },
		{ capabilities: Array(17).fill('refresh-updater-v1') }, { refresh: 'restart-anywhere' }, { refresh: {} }
	])('rejects malformed resident metadata %j independently of valid diagnostics', (extra) => {
		const safe = normalizeUpdateRuntimeStatus({ updater: { ...resident, ...extra }, diagnostics });
		expect(safe.updater).toEqual(unknown);
		expect(safe.diagnostics).toEqual(diagnostics);
	});

	it.each(['available', 'current', 'container_restart_required'])('does not prove %s with a null resident identity', (refresh) => {
		expect(normalizeUpdateRuntimeStatus({ updater: { ...resident, revision: null, refresh } }).updater).toEqual(unknown);
	});

	it.each([
		{ stages: 'malformed' }, { stages: {} }, { stages: [null] }, { stages: Array(97).fill(stage) },
		{ stages: [{ ...stage, stage: 'constructor' }] }, { stages: [{ ...stage, outcome: 'raw-error' }] },
		{ stages: [{ ...stage, elapsed_ms: -1 }] }, { stages: [{ ...stage, elapsed_ms: Infinity }] },
		{ stages: [{ ...stage, elapsed_ms: NaN }] }, { stages: [{ ...stage, elapsed_ms: 2 ** 53 + 2 }] },
		{ stages: [{ ...stage, elapsed_ms: '30' }] }, { total_elapsed_ms: -50 }, { total_elapsed_ms: NaN },
		{ total_elapsed_ms: Infinity }, { total_elapsed_ms: 2 ** 53 + 2 }, { total_elapsed_ms: '50' },
		{ revision: 'bogus' }, { revision: {} }
	])('drops an entire malformed diagnostics report %j independently of valid resident data', (extra) => {
		const safe = normalizeUpdateRuntimeStatus({ updater: resident, diagnostics: { ...diagnostics, ...extra } });
		expect(safe.updater).toEqual(resident);
		expect(safe.diagnostics).toBeNull();
	});

	it('keeps bounded valid nested timings without summing them, strips extras and does not mutate input', () => {
		const raw = {
			updater: { ...resident, command: '/private/command' }, private_path: '/private/worker',
			diagnostics: { ...diagnostics, host: 'private-host', stages: [{ ...stage, elapsed_ms: 2 ** 53, command: '/private/command' }] }
		};
		const safe = normalizeUpdateRuntimeStatus(raw);
		expect(safe.updater).toEqual(resident);
		expect(safe.diagnostics).toEqual({ ...diagnostics, stages: [{ ...stage, elapsed_ms: 2 ** 53 }] });
		expect(safe).not.toHaveProperty('private_path');
		expect(raw.updater.command).toBe('/private/command');
		expect(normalizeUpdateRuntimeStatus(safe)).toEqual(safe);
		expect(normalizeUpdateRuntimeStatus({ diagnostics: { ...diagnostics, stages: Array(96).fill(stage) } }).diagnostics?.stages).toHaveLength(96);
	});

	it.each([
		[{ running_version: 'invalid' }, { running_version: null }],
		[{ supported: 'true' }, { supported: false }],
		[{ request_pending: 'false' }, { request_pending: true }],
		[{ install_pending: {} }, { install_pending: true }]
	])('fails closed on malformed read-only status fields %j', (extra, expected) => {
		expect(normalizeUpdateRuntimeStatus({ supported: true, phase: 'idle', running_version: 'a'.repeat(40), updater: resident, ...extra })).toMatchObject(expected);
		expect(transport.post).not.toHaveBeenCalled();
	});
});

it('retains only each checked worker’s own runtime metadata', async () => {
	await ready();
	snapshots = [[self('idle', { updater: { revision: 'b'.repeat(40), capabilities: [], refresh: 'current' }, diagnostics: null })]];
	await state.check();
	expect(state.rows?.[0].runtime?.updater?.revision).toBe('b'.repeat(40));
	expect(state.runtime?.updater).toEqual({ revision: null, capabilities: [], refresh: 'unknown' });
});

describe('check for updates', () => {
	// #519: the sidebar's rule. A worker already checking refuses a second
	// check, but its own check answers this one: wait for it, then show it.
	describe('a worker that refused because its own check was running', () => {
		const peer = (phase: string, extra: Record<string, unknown> = {}) => ({
			...self(phase, extra),
			device_id: 'peer',
			device_name: 'ServerWorker'
		});
		const refusedBy = (reason: string) => ({
			results: [
				{ device_id: 'peer', device_name: 'ServerWorker', accepted: false, reason },
				{ device_id: 'self', device_name: 'Current worker', accepted: true, reason: 'Request queued' }
			]
		});
		const found = { version: 'cccccccccccc', running_version: 'a'.repeat(40) };

		it('still names any other refusal at once', async () => {
			await ready();
			transport.post.mockResolvedValueOnce(refusedBy('Updates disabled'));
			snapshots = [[peer('idle'), self('available', found)]];
			await state.check();
			expect(state.checking).toBe(false);
			expect(state.rows?.[0]).toMatchObject({ name: 'ServerWorker', tone: 'off', text: 'Updates disabled' });
		});
	});

	it('waits for the vendors before it calls a worker up to date', async () => {
		await ready();
		const claude = { provider: 'claude', name: 'Claude Code', installed_version: '2.1.3', latest_version: '2.1.9', state: 'available', message: null };
		snapshots = [[self('checking')], [self('idle', { checked_at: 5, providers: [], providers_checking: true })],
			[self('idle', { checked_at: 5, providers: [claude], providers_checking: false })]];
		await state.check();
		await vi.advanceTimersByTimeAsync(0);
		expect(state.checking).toBe(true);
		await vi.advanceTimersByTimeAsync(20_000);
		expect(state.checking).toBe(false);
		expect(state.rows?.[0].text).toContain('Claude Code');
	});

	it('keeps a refusal while only the vendors are being asked', async () => {
		await ready();
		transport.post.mockResolvedValueOnce({ results: [{ device_id: 'self', device_name: 'Current worker', accepted: false, reason: 'Updates disabled' }] });
		snapshots = [[self('idle', { checked_at: 5, providers_checking: true })], [self('idle', { checked_at: 5, providers_checking: false })]];
		await state.check();
		await vi.advanceTimersByTimeAsync(20_000);
		expect(state.checking).toBe(false);
		expect(state.rows?.[0]).toMatchObject({ tone: 'off', text: 'Updates disabled' });
	});

	it('reports a refused request and does not poll', async () => {
		await ready();
		snapshots = [[self('idle')]];
		transport.post.mockRejectedValueOnce({ detail: 'Application updates are disabled in Account settings' });
		await state.check();
		expect(state.checkError).toBe('Application updates are disabled in Account settings');
		expect(state.rows).toBeNull();
		await vi.advanceTimersByTimeAsync(20_000);
		// Only the reading from before it was sent.
		expect(transport.get.mock.calls.filter(([path]) => path === '/settings/application-updates/workers')).toHaveLength(1);
	});

	it('does nothing while updates are off', async () => {
		transport.get.mockResolvedValueOnce({ allow_updates: false, update_all_workers: false });
		await state.refresh();
		await state.check();
		expect(transport.post).not.toHaveBeenCalled();
	});
});

describe('describeWorker', () => {
	it('names each phase', () => {
		expect(describeWorker(self('available', { version: '0.8.23' }))).toEqual({ tone: 'warn', text: 'Version 0.8.23 available' });
		expect(describeWorker(self('ready'))).toEqual({ tone: 'warn', text: 'Update downloaded, ready to install' });
		expect(describeWorker(self('image-required'))).toEqual({ tone: 'err', text: 'Needs a new Docker image' });
		expect(describeWorker(self('image-required', { message: 'Pull 0.9' }))).toEqual({ tone: 'err', text: 'Pull 0.9' });
		// The container updater names the running revision on this phase (#1901).
		expect(describeWorker(self('image-required', { version: '0.8.23', running_version: '0.8.23+abc' }))).toEqual({
			tone: 'err',
			text: 'Needs a new Docker image'
		});
		expect(describeWorker(self('available', { version: '0.8.23', running_version: '0.8.23+abc' }))).toEqual({ tone: 'ok', text: 'Up to date' });
		expect(describeWorker(self('idle', { request_pending: true }))).toEqual({ tone: 'busy', text: 'Checking' });
		expect(describeWorker(self('error', { error: 'Signature mismatch' }))).toEqual({ tone: 'err', text: 'Signature mismatch' });
		// A container names its running version after a failed download.
		expect(describeWorker(self('error', { error: 'Build failed', version: 'aaaa', running_version: 'aaaa' }))).toEqual({ tone: 'err', text: 'Build failed' });
		expect(describeWorker(self('downloading', { percent: 41.6 }))).toEqual({ tone: 'busy', text: 'Downloading, 42%' });
		expect(describeWorker({ ...self('idle'), online: false })).toEqual({ tone: 'off', text: 'Offline' });
		expect(describeWorker(self('idle'), { device_name: 'x', accepted: false, reason: 'Updates disabled' })).toEqual({
			tone: 'off',
			text: 'Updates disabled'
		});
	});
});

describe('a worker that gave no answer', () => {
	const peer = (phase: string, extra = {}) => ({ ...self(phase, extra), device_id: 'peer', device_name: 'ServerWorker' });
	const answers = (accepted: boolean | null, reason = 'Request queued') =>
		transport.post.mockResolvedValueOnce({ results: [{ device_id: 'peer', device_name: 'ServerWorker', accepted, reason }] });

	it('is not up to date', () => {
		expect(describeWorker(peer('unknown', { supported: false, reason: 'Worker unavailable' }))).toEqual({ tone: 'off', text: 'Status unavailable' });
		expect(describeWorker(peer('unknown', { supported: false, reading: true }))).toEqual({ tone: 'busy', text: 'Checking' });
	});
	it('is given time to come back before that is said', async () => {
		await ready();
		answers(true);
		snapshots = [[peer('unknown', { supported: false })]];
		await state.check();
		await vi.advanceTimersByTimeAsync(20_000);
		expect(state.checking).toBe(true);
		await vi.advanceTimersByTimeAsync(30_000);
		expect(state.checking).toBe(false);
		expect(state.rows?.[0]).toMatchObject({ tone: 'off', text: 'Status unavailable' });
	});
	it('is not up to date either when the check never reached it and it is back since', async () => {
		await ready();
		answers(null, 'Worker unavailable or does not support application updates');
		snapshots = [[peer('idle')]];
		await state.check();
		await vi.advanceTimersByTimeAsync(20_000);
		expect(state.rows?.[0].text).toContain('Worker unavailable');
	});
});

/** The same evidence as the update button and the phone (update-check.ts): a newer `checked_at`. */
describe('a check that never ran', () => {
	const old = { checked_at: 100 };
	it.each([
		['was queued and expired', [[self('idle', old)], [self('idle', { ...old, request_pending: true })], [self('idle', old)]]],
		['was never seen queued', [[self('idle', old)]]]
	])('is no answer when it %s', async (_, seen) => {
		await ready();
		snapshots = seen;
		await state.check();
		await vi.advanceTimersByTimeAsync(20_000);
		expect(state.rows?.[0]).toMatchObject({ tone: 'busy', text: 'Checking' });
		await vi.advanceTimersByTimeAsync(30_000);
		expect(state.checking).toBe(false);
		expect(state.rows?.[0]).toMatchObject({ tone: 'off', text: 'No answer' });
	});
	it('is told from one that did, also when that was too quick to be seen', async () => {
		await ready();
		snapshots = [[self('idle', old)], [self('idle', { checked_at: 200 })]];
		await state.check();
		expect(state.checking).toBe(false);
		expect(state.rows?.[0]).toMatchObject({ tone: 'ok', text: 'Up to date' });
	});
	it('takes a worker that reports no time at its word when it was seen checking', async () => {
		await ready();
		snapshots = [[self('idle')], [self('checking')], [self('idle')]];
		await state.check();
		await vi.advanceTimersByTimeAsync(5_000);
		expect(state.rows?.[0]).toMatchObject({ tone: 'ok', text: 'Up to date' });
	});
	it('says why a desktop that went back to idle could not check', async () => {
		await ready();
		snapshots = [[self('idle', old)], [self('checking', old)], [self('idle', { ...old, error: 'Feed unreachable' })]];
		await state.check();
		await vi.advanceTimersByTimeAsync(5_000);
		expect(state.rows?.[0]).toMatchObject({ tone: 'err', text: 'Feed unreachable' });
	});
});

describe('newer Docker image hint (#1821)', () => {
	it('shows the hint once under the results of a check', async () => {
		await ready();
		transport.post.mockResolvedValue({ results: [] });
		snapshots = [[self('image-required'), { ...self('image-required'), device_id: 'peer', device_name: 'ServerWorker' }]];
		await state.check();
		expect(state.checking).toBe(false);
		expect(state.rows?.map((row) => row.hint)).toEqual([IMAGE_HINT, IMAGE_HINT]);
		expect(state.rows?.[0]).toMatchObject({ tone: 'err', text: 'Needs a new Docker image' });
	});
});

describe('a desktop only the latest installer can update', () => {
	const failed = (extra: Record<string, unknown> = {}) =>
		self('error', { error: 'No healthy source build is available. Install the latest AI Shuffle installer to recover.', remedy: 'installer', ...extra });

	it('wins over the refusal the launcher state caused', () => {
		const refusal = { device_id: 'self', device_name: 'Current worker', accepted: false, reason: 'Updater unavailable; install a release with update support' };
		expect(describeWorker(self('unsupported', { supported: false, remedy: 'installer' }), refusal)).toEqual({ tone: 'err', text: 'Needs the latest installer' });
	});

	it('links the latest installer under the results of a check', async () => {
		await ready();
		snapshots = [[failed({ data_kept: true })]];
		await state.check();
		expect(state.checking).toBe(false);
		expect(state.rows?.[0]).toMatchObject({
			tone: 'err',
			text: 'Needs the latest installer',
			hint: installerHint(failed({ data_kept: true })),
			link: { label: 'Download the latest installer', href: INSTALLER_URL }
		});
		expect(INSTALLER_URL).toBe('https://hobbycoders.com/ai-shuffle/downloads');
	});
});

describe('a desktop whose launcher only the latest installer updates (installer_recommended)', () => {
	it('reads the flag from the connected worker\'s status, failing closed', () => {
		expect(normalizeUpdateRuntimeStatus({ phase: 'idle', installer_recommended: true }).installer_recommended).toBe(true);
		expect(normalizeUpdateRuntimeStatus({ phase: 'idle', installer_recommended: 'true' }).installer_recommended).toBe(false);
		expect(normalizeUpdateRuntimeStatus({ phase: 'idle' }).installer_recommended).toBe(false);
	});
});

describe('withProviders', () => {
	const claude = { provider: 'claude', name: 'Claude Code', installed_version: '2.1.3', latest_version: '2.1.9' };
	const worker = (state: string, message?: string) => ({ device_name: 'Studio', online: true, phase: 'idle', providers: [{ ...claude, state, message }] }) as never;
	it('adds what the update button would also install to an up-to-date worker', () => {
		const ok = { tone: 'ok' as const, text: 'Up to date' };
		expect(withProviders(ok, worker('available'))).toEqual({ tone: 'warn', text: 'Up to date. Claude Code update available' });
		expect(withProviders(ok, worker('failed', 'Claude Code update failed'))).toEqual({ tone: 'warn', text: 'Up to date. Claude Code update failed' });
		expect(withProviders(ok, worker('updated'))).toBe(ok);
	});
});
