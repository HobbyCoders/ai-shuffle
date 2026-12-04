/**
 * Plain words for user skills this worker is not syncing whole (the
 * `prose_skills` field of /network/status): a folder held past a limit, and
 * extras left out of the synced copy.
 */
import type { ProseSkillProblem, ProseSkillReport, ProseSkillSkip } from '$lib/api/network';

/** Bytes as KiB, rounded up to a tenth so a size just past a limit never reads as equal. */
export function formatKiB(bytes: number): string {
	const tenths = Math.ceil((bytes * 10) / 1024);
	return `${(tenths / 10).toFixed(1).replace(/\.0$/, '')} KiB`;
}

export function problemText(problem: ProseSkillProblem): string {
	const { measured = 0, max = 0 } = problem;
	switch (problem.limit) {
		case 'folder_bytes':
			return `the folder is ${formatKiB(measured)} and the limit is ${formatKiB(max)}`;
		case 'files':
			return `the folder has ${measured} files and the limit is ${max}`;
		case 'skill_file_bytes':
			return `SKILL.md is ${formatKiB(measured)} and the limit per file is ${formatKiB(max)}`;
		case 'skill_file_encoding':
			return 'SKILL.md is not UTF-8 text';
		default:
			return 'this worker could not read the folder';
	}
}

/** "Not syncing because …; other workers are still using the last synced version." */
export function heldText(report: ProseSkillReport): string {
	const held = report.held;
	if (!held) return '';
	const why = held.problems.map(problemText).join(', and ');
	const elsewhere =
		held.synced_before === false
			? 'Other workers do not have this skill yet.'
			: 'Other workers are still using the last synced version.';
	return `Not syncing because ${why}. ${elsewhere} It syncs again once it is back within the limits.`;
}

export function sinceText(iso: string): string {
	const when = new Date(iso);
	if (Number.isNaN(when.getTime())) return '';
	return `Since ${when.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })}`;
}

export function skipText(skip: ProseSkillSkip, fileLimit: number): string {
	return skip.reason === 'size'
		? `Not synced: ${formatKiB(skip.bytes)}, over the ${formatKiB(fileLimit)} per-file limit`
		: 'Not synced: not UTF-8 text';
}

/** Skills whose folder is held, for a short summary ("1 skill not syncing"). */
export function heldCount(reports: ProseSkillReport[] | undefined): number {
	return (reports ?? []).filter((r) => r.held).length;
}
