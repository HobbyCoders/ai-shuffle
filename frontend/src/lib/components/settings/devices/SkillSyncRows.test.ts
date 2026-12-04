/**
 * Skill sync rows: a user skill held past a sync limit says which limit, the
 * measured size and that this worker sends peers neither edits nor a
 * deletion meanwhile; extras left out for size, encoding or depth are listed.
 */
import { afterEach, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';
import type { ProseSkillSyncStatus } from '$lib/api/network';
import SkillSyncRows from './SkillSyncRows.svelte';
import { formatKiB, heldText, skipText } from './skill-sync';

const LIMITS = { file_bytes: 65536, folder_bytes: 262144, files: 32, depth: 3 };

afterEach(cleanup);

it('rounds sizes up so a size just past a limit never reads as equal', () => {
	expect(formatKiB(262144)).toBe('256 KiB');
	expect(formatKiB(262145)).toBe('256.1 KiB');
	expect(formatKiB(271 * 1024)).toBe('271 KiB');
});

it('names the broken limit and what other workers have', () => {
	const report = {
		name: 'audit',
		held: { problems: [{ limit: 'folder_bytes' as const, measured: 271 * 1024, max: 262144 }], since: '2026-12-03T21:14:00+00:00', synced_before: true },
		skipped: [],
		skipped_total: 0
	};
	expect(heldText(report)).toBe(
		'Not syncing because the folder is 271 KiB and the limit is 256 KiB. It syncs again once it is back within the limits. Until then other workers get neither its edits nor a deletion from this worker, so they keep what they last synced.'
	);
	expect(heldText({ ...report, held: { ...report.held, synced_before: false } })).toContain(
		'It has not synced to other workers yet.'
	);
	expect(
		heldText({ ...report, held: { ...report.held, problems: [{ limit: 'files', measured: 40, max: 32 }, { limit: 'folder_bytes', measured: 300000, max: 262144 }] } })
	).toContain('the folder has 40 files and the limit is 32, and the folder is 293 KiB and the limit is 256 KiB');
	expect(skipText({ path: 'big.md', reason: 'size', bytes: 80 * 1024 }, 65536)).toBe(
		'Not synced: 80 KiB, over the 64 KiB per-file limit'
	);
	expect(skipText({ path: 'logo.png', reason: 'encoding', bytes: 10 }, 65536)).toBe('Not synced: not UTF-8 text');
	expect(skipText({ path: 'references/a/b/', reason: 'depth', bytes: 0 }, 65536, 3)).toBe(
		'Not synced: more than 3 folder levels deep'
	);
});

it('shows a held skill as a warning and skipped files as rows', () => {
	const status: ProseSkillSyncStatus = {
		limits: LIMITS,
		skills: [
			{
				name: 'audit',
				held: { problems: [{ limit: 'folder_bytes', measured: 271 * 1024, max: 262144 }], since: '2026-12-03T21:14:00+00:00', synced_before: true },
				skipped: [],
				skipped_total: 0
			},
			{
				name: 'tools',
				held: null,
				skipped: [{ path: 'assets/logo.png', reason: 'encoding', bytes: 10 }],
				skipped_total: 3
			}
		]
	};
	render(SkillSyncRows, { status });
	expect(screen.getByText('Skill sync')).toBeTruthy();
	const banner = screen.getByRole('status');
	expect(banner.textContent).toContain('audit');
	expect(banner.textContent).toContain('the folder is 271 KiB and the limit is 256 KiB');
	expect(banner.textContent).toContain('Since ');
	expect(screen.getByText('tools/assets/logo.png')).toBeTruthy();
	expect(screen.getByText('Not synced: not UTF-8 text')).toBeTruthy();
	expect(screen.getByText('tools: 2 more files not synced')).toBeTruthy();
});

it('renders nothing when every skill syncs whole or the field is missing', () => {
	const { container } = render(SkillSyncRows, { status: { limits: LIMITS, skills: [] } });
	expect(container.textContent?.trim()).toBe('');
	cleanup();
	const missing = render(SkillSyncRows, { status: undefined });
	expect(missing.container.textContent?.trim()).toBe('');
});
