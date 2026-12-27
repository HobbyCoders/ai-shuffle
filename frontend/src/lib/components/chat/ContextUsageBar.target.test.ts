/**
 * ContextUsageBar — the plan-usage-limits section follows the RESOLVED install.
 *
 * The 5-hour window is per account, and each install runs a different account.
 * The limits section must track the bucket of the install that owns the viewed
 * session — an offloaded (remote) session shows the worker's usage, and a remote
 * target with no account snapshot hides Claude (never showing the local
 * account's numbers). Here we mock `usage-target` to drive the resolved install
 * directly.
 */
import { render, cleanup } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// Controllable target store standing in for the real derived one.
let _target: string | null = null;
const _subs = new Set<(v: string | null) => void>();
function setTarget(v: string | null) {
	_target = v;
	for (const fn of _subs) fn(v);
}
let _deviceName: string | null = null;
vi.mock('$lib/stores/usage-target', () => ({
	UNLISTED_OWNER: '__unlisted_owner__',
	usageTargetInstance: {
		get current() {
			return _target;
		},
		subscribe(fn: (v: string | null) => void) {
			_subs.add(fn);
			fn(_target);
			return () => _subs.delete(fn);
		},
	},
	usageTargetDeviceName: {
		get current() {
			return _deviceName;
		},
		subscribe(fn: (v: string | null) => void) {
			fn(_deviceName);
			return () => {};
		},
	},
}));

import ContextUsageBar from './ContextUsageBar.svelte';
import { activeSession } from '$lib/stores/active-session';
import { rateLimit } from '$lib/stores/rate-limit';
import { allAccounts, hero, limits, metaLine, openAccount, panel, pressRing, text } from '$lib/test-stubs/usage-panel';

const future = () => new Date(Date.now() + 3_600_000).toISOString();

function openPopover() {
	render(ContextUsageBar);
	return pressRing();
}

function twoInstallSnapshot() {
	rateLimit.applySnapshot({
		available: true,
		windows: [],
		self_instance_id: 'primary',
		snapshots: [
			{
				instance_id: 'primary',
				device_name: 'Studio',
				available: true,
				windows: [{ type: 'five_hour', utilization: 12, resets_at: future(), observed_at: Date.now() }],
			},
			{
				instance_id: 'worker',
				device_name: 'Worker',
				available: true,
				windows: [{ type: 'five_hour', utilization: 88, resets_at: future(), observed_at: Date.now() }],
			},
		],
	});
}

beforeEach(() => {
	setTarget(null);
	// Another worker's default model is not known here, so the chat names its own.
	activeSession.setModelOverride('opus');
	_deviceName = null;
	localStorage.clear();
	rateLimit.__resetForTests();
});

describe('ContextUsageBar — resolved target', () => {
	it('limits section follows the resolved bucket (self vs remote)', async () => {
		twoInstallSnapshot();

		setTarget('worker');
		await openPopover();
		expect(hero()).toContain('88% left');
		cleanup();

		setTarget(null); // self → primary
		await openPopover();
		expect(hero()).toContain('12% left');
	});

	it('shows ONLY the remote install for a remote target, named', async () => {
		twoInstallSnapshot();
		setTarget('worker');
		await openPopover();
		expect(hero()).toMatch(/^Claude Worker 88% left/);
		expect(await allAccounts()).toEqual(['Claude Worker In this chat 88% left']);
		await openAccount('Claude');
		// One reported window; the weekly one keeps its place.
		expect(limits()).toEqual([expect.stringMatching(/^5-hour limit: 88% left/), 'Weekly (all models): not reported yet']);
		expect(text(panel())).not.toMatch(/Studio|12%/);
	});

	it('keeps Claude visible, unreported, for a remote target with no account snapshot', async () => {
		// Only the self install is known; the viewed session runs on an install we
		// have no bucket for → the limits section must NOT fall back to self numbers,
		// and must not vanish either: it says that device has not reported.
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			self_instance_id: 'primary',
			snapshots: [
				{
					instance_id: 'primary',
					device_name: 'Studio',
					available: true,
					windows: [{ type: 'five_hour', utilization: 12, resets_at: future() }],
				},
			],
		});
		setTarget('ghost-worker');
		_deviceName = 'ServerWorker';
		await openPopover();
		expect(hero()).toBe('Claude ServerWorker No reading yet Not reported from ServerWorker yet');
		const details = await openAccount('Claude');
		expect(metaLine()).toBe('Not reported from ServerWorker yet');
		// Same rows as a reported account, with no figures, and never the self install's.
		expect(limits()).toHaveLength(2);
		expect(details).not.toMatch(/%|Studio/);
	});

	it('hides the Claude section for a remote install whose CLI has reported no usage', async () => {
		// Snapshots carry no account identity, so an empty remote bucket is not
		// proof that the worker is signed in to Claude.
		rateLimit.applySnapshot({ available: false, windows: [], self_instance_id: 'primary', snapshots: [
			{ instance_id: 'worker', available: false, windows: [] },
		] });
		setTarget('worker');
		await openPopover();
		expect(panel().querySelector('[aria-label="Plan usage"]')).toBeNull();
	});
});

describe('ContextUsageBar — installs sharing one Claude account (#1980)', () => {
	function sharedAccount() {
		const now = Date.now();
		const fresh = { type: 'five_hour', utilization: 35, resets_at: future(), observed_at: now - 120_000 };
		rateLimit.applySnapshot({
			available: true,
			windows: [],
			self_instance_id: 'primary',
			snapshots: [
				{ instance_id: 'primary', device_name: 'Studio', available: true, account_key: 'acct',
					windows: [{ type: 'five_hour', utilization: 90, resets_at: future(), observed_at: now - 4 * 3_600_000 }] },
				{ instance_id: 'worker', device_name: 'Worker', available: true, account_key: 'acct', windows: [fresh] },
			],
			accounts: [{ account_key: 'acct', instance_ids: ['primary', 'worker'], available: true, fetched_at: now,
				windows: [{ ...fresh, instance_id: 'worker', device_name: 'Worker' }] }],
		});
	}

	it('a new chat shows the fresher reading and names the install it came from', async () => {
		sharedAccount();
		setTarget(null);
		await openPopover();
		expect(hero()).toContain('35% left');
		await openAccount('Claude');
		expect(metaLine()).toBe('Checked 2m ago, from Worker');
		expect(panel().querySelector('.meta-text')?.getAttribute('title')).toContain('5-hour limit: reported from Worker 2m ago');
	});
});
