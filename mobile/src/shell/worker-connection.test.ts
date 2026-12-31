import { describe, expect, it } from 'vitest';
import type { Install } from '$lib/api/installs';
import type { Session } from '$lib/api/sessions';
import type { NativeWorker } from '$lib/api/native-shell';
import { connectionWorkers, mergeWorkers, switchRoute, workerKey, workerState, type ConnectionWorker } from './worker-connection';

const install = (id: string, extra: Partial<Install> = {}): Install => ({
	id, device_name: id === 'pc' ? 'DesktopWorker' : 'ServerWorker', base_url: `https://${id}.test`, platform: null,
	version: null, capabilities: {}, last_seen: null, online: true, ...extra
});
const session = (id: string, extra: Partial<Session>): Session => ({ id, parent_session_id: null, ...extra } as Session);

describe('the page\'s own directory', () => {
	it('lists the current worker first with running-chat counts', () => {
		const rows = connectionWorkers(
			[install('unraid'), install('pc', { is_self: true }), install('old', { online: false, device_name: 'Laptop' })],
			[
				session('a', { is_remote: false, work_started_at: '2026-10-04T10:00:00Z' }),
				session('b', { is_remote: false }),
				session('c', { is_remote: true, owner_device_id: 'unraid', remote_runtime_state: 'working' }),
				session('d', { is_remote: false, parent_session_id: 'a', work_started_at: 'x' })
			],
			new Set(['b'])
		);
		expect(rows.map((r) => [r.name, r.current, r.running, r.online])).toEqual([
			['DesktopWorker', true, 2, true],
			['ServerWorker', false, 1, true],
			['Laptop', false, 0, false]
		]);
	});

	it('counts a running chat once, for its owner, even when the local instance id is out of date', () => {
		const rows = connectionWorkers(
			[install('pc', { is_self: true }), install('b', { device_name: 'Office PC' }), install('c', { device_name: 'Laptop' })],
			[
				session('passed-on', { is_remote: true, owner_device_id: 'c', instance_id: 'b', remote_runtime_state: 'working' }),
				session('no-owner', { is_remote: true, instance_id: 'b', remote_runtime_state: 'parked' }),
				session('unknown-owner', { is_remote: true, owner_device_id: 'gone', instance_id: 'b', remote_runtime_state: 'working' })
			],
			new Set()
		);
		expect(Object.fromEntries(rows.map((r) => [r.name, r.running]))).toEqual({ DesktopWorker: 0, 'Office PC': 1, Laptop: 1 });
	});

	it('does not count a chat that only waits on its own wake-up', () => {
		const next_wake_at = '2030-01-01T00:00:00Z';
		const rows = connectionWorkers(
			[install('pc', { is_self: true }), install('b', { device_name: 'Office PC' })],
			[
				session('here', { has_running_tasks: true, next_wake_at }),
				session('there', { is_remote: true, owner_device_id: 'b', remote_runtime_state: 'parked', next_wake_at }),
				session('busy', { has_running_tasks: true, parked_task_kind: 'agent', next_wake_at })
			],
			new Set()
		);
		expect(Object.fromEntries(rows.map((r) => [r.name, r.running]))).toEqual({ DesktopWorker: 1, 'Office PC': 0 });
	});

	it('never names a worker by its container ID', () => {
		const rows = connectionWorkers(
			[install('pc', { is_self: true, device_name: '75c733a3514a' }), install('unraid', { device_name: '0123456789ab' })],
			[],
			new Set()
		);
		expect(rows.map((r) => r.name)).toEqual(['Local', 'Worker 0123']);
	});

	it('uses fresh connection evidence only for the current worker', () => {
		const installs = [install('pc', { is_self: true }), install('unraid')];
		expect(connectionWorkers(installs, [], new Set(), false).map((row) => row.online)).toEqual([false, true]);
		expect(connectionWorkers([install('pc', { is_self: true, online: false })], [], new Set(), true)[0].online).toBe(true);
	});

	it('leaves out revoked and unapproved workers', () => {
		const rows = connectionWorkers([install('pc', { is_self: true }), install('x', { approved: false }), install('y', { revoked_at: 'now' })], [], new Set());
		expect(rows).toHaveLength(1);
	});
});

describe('the app\'s list with the directory\'s facts', () => {
	const known = (id: string, extra: Partial<NativeWorker> = {}): NativeWorker => ({ id, name: id, online: true, current: false, authorized: true, origin: null, ...extra });
	const directory = connectionWorkers(
		[install('pc', { is_self: true }), install('nas'), install('office', { device_name: 'Office PC' })],
		[
			session('a', { is_remote: true, owner_device_id: 'nas', updated_at: '2026-12-01' }),
			session('b', { is_remote: true, owner_device_id: 'nas', remote_runtime_state: 'working', updated_at: '2026-12-01' })
		],
		new Set(), true, new Set(['a'])
	);

	it('shows a worker both sides know once, by the app\'s name, with what its chats are doing', () => {
		const rows = mergeWorkers(directory, [
			known('w1', { current: true, name: 'Desk' }),
			known('w2', { name: 'Attic', origin: 'https://nas.test' })
		]);
		expect(rows.map((r) => [r.id, r.appId, r.name, r.current, r.needs, r.running])).toEqual([
			['w1', 'w1', 'Desk', true, 0, 0],
			['w2', 'w2', 'Attic', false, 1, 1]
		]);
	});

	it('puts the current one first, then who needs the owner, then last used, and offline ones last', () => {
		const rows = mergeWorkers(directory, [
			known('off', { online: false }), known('recent'), known('older'),
			known('needy', { origin: 'https://nas.test' }), known('here', { current: true })
		]);
		expect(rows.map((r) => r.appId)).toEqual(['here', 'needy', 'recent', 'older', 'off']);
	});

	it('keeps the worker this page is on when the app names none as current', () => {
		const rows = mergeWorkers(directory, [known('w1', { origin: 'https://pc.test' }), known('w2')]);
		expect(rows.map((r) => [r.id, r.current])).toEqual([['w1', true], ['w2', false]]);
		expect(mergeWorkers(directory, [known('w2')]).map((r) => [r.id, r.current])).toEqual([['pc', true], ['w2', false]]);
	});

	it('gives no facts where an address names two workers', () => {
		const twins = connectionWorkers(
			[install('pc', { is_self: true }), install('old', { base_url: 'https://nas.test' }), install('nas')],
			[session('a', { is_remote: true, owner_device_id: 'old', updated_at: '2026-12-01' })], new Set(), true, new Set(['a'])
		);
		expect(mergeWorkers(twins, [known('w2', { origin: 'https://nas.test' })])[1]).toMatchObject({ id: 'w2', needs: 0, known: false });
	});

	it('believes the page about itself when the app\'s address says otherwise', () => {
		const nas = { origin: 'https://nas.test' };
		// Flagged as this one, at another worker's address: it is that other one.
		expect(mergeWorkers(directory, [known('w2', { current: true, ...nas })]).map((r) => [r.id, r.current, r.needs])).toEqual([['pc', true, 0], ['w2', false, 1]]);
		expect(mergeWorkers(directory, [known('w2', { current: true, ...nas }), known('w1', { origin: 'https://pc.test' })]).map((r) => [r.id, r.current])).toEqual([['w1', true], ['w2', false]]);
		// No address says nothing: the direct pairing is this one, and its account entry is the same worker.
		expect(mergeWorkers(directory, [known('w1', { current: true }), known('acc', { origin: 'https://pc.test' })]).map((r) => [r.id, r.current])).toEqual([['w1', true]]);
	});

	it('keeps an app id apart from a directory id', () => {
		expect(new Set(mergeWorkers(directory, [known('pc')]).map(workerKey)).size).toBe(2);
	});

	it('is the directory alone without the app', () => {
		expect(mergeWorkers(directory, null)).toEqual(directory);
		expect(mergeWorkers(directory, [])).toEqual(directory);
	});

	it('says how each stands in at most a few words', () => {
		const base: ConnectionWorker = { id: 'x', name: 'X', online: true, current: false, running: 0, needs: 0, known: true, baseUrl: null };
		const said = (extra: Partial<ConnectionWorker>) => workerState({ ...base, ...extra });
		expect(said({ needs: 1, running: 2 })).toEqual({ line: 'needs', text: 'Needs you' });
		expect(said({ needs: 3 }).text).toBe('3 need you');
		expect(said({ running: 2 })).toEqual({ line: 'working', text: '2 working' });
		expect(said({})).toEqual({ line: 'done', text: 'Idle' });
		// The page cannot see its chats, so "Idle" would be a guess.
		expect(said({ known: false }).text).toBe('Online');
		expect(said({ online: false, needs: 1 })).toEqual({ line: null, text: 'Offline' });
		expect(said({ authorized: false }).text).toBe('Sign in');
		expect(said({ online: null }).text).toBe('');
	});
});

describe('switching the app\'s connection', () => {
	const unraid: ConnectionWorker = { id: 'unraid', name: 'ServerWorker', online: true, current: false, running: 1, needs: 0, known: true, baseUrl: 'https://unraid.test/' };
	const page = 'https://pc.test/mobile/chat?x=1';

	it('connects by the app\'s own id when it listed the worker, offline or not', () => {
		for (const online of [true, false, null]) {
			expect(switchRoute({ ...unraid, online, appId: 'w2' }, { inApp: true, canSwitch: true, pageUrl: page })).toEqual({ kind: 'native', id: 'w2' });
		}
	});

	it('asks an app without the list to reconnect when it offers the switch', () => {
		expect(switchRoute(unraid, { inApp: true, canSwitch: true, pageUrl: page }))
			.toEqual({ kind: 'app', url: 'https://pc.test/mobile/?connect=https%3A%2F%2Funraid.test' });
	});

	it('opens the worker\'s own phone UI in a plain browser', () => {
		expect(switchRoute(unraid, { inApp: false, canSwitch: false, pageUrl: page }))
			.toEqual({ kind: 'browser', url: 'https://unraid.test/mobile/' });
	});

	it('asks for an app update when an old app cannot switch', () => {
		expect(switchRoute(unraid, { inApp: true, canSwitch: false, pageUrl: page })).toEqual({
			kind: 'unavailable', reason: 'Update the app to switch workers here'
		});
	});

	it('does nothing for the current worker and refuses an offline one', () => {
		expect(switchRoute({ ...unraid, current: true }, { inApp: false, canSwitch: false, pageUrl: page })).toEqual({ kind: 'current' });
		expect(switchRoute({ ...unraid, online: false }, { inApp: false, canSwitch: false, pageUrl: page }))
			.toEqual({ kind: 'unavailable', reason: 'ServerWorker is offline' });
	});
});
