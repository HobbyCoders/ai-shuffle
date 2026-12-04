<script lang="ts">
	/**
	 * Skill sync: user skills (~/.fluid/skills) this worker is not syncing
	 * whole. A folder past a sync limit is held (a warning per skill, with the
	 * limit and the measured size); extras left out for size or encoding are
	 * listed per file. Renders nothing when every skill syncs whole.
	 */
	import type { ProseSkillSyncStatus } from '$lib/api/network';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import ValueText from '../rows/ValueText.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import { heldText, sinceText, skipText } from './skill-sync';

	interface Props {
		status: ProseSkillSyncStatus | null | undefined;
	}

	let { status }: Props = $props();

	const HELP =
		'Skills in your home .fluid/skills folder sync to your other workers. Each skill can have at most 32 text files, 64 KiB per file and 256 KiB in total, with files at most two folders below the skill. Files that are too large, too deep or are not text stay on this worker only.';
	const reports = $derived(status?.skills ?? []);
	const held = $derived(reports.filter((r) => r.held));
	const skipped = $derived(reports.filter((r) => r.skipped.length));
</script>

{#if status && reports.length}
	<RowGroup title="Skill sync" count={held.length || undefined} bare>
		{#each held as report (report.name)}
			<InlineBanner tone="warn">
				<strong>{report.name}</strong>: {heldText(report)}
				{#if report.held && sinceText(report.held.since)}<span class="since">{sinceText(report.held.since)}.</span>{/if}
			</InlineBanner>
		{/each}
		{#if skipped.length}
			<div class="st-list st-card">
				{#each skipped as report (report.name)}
					{#each report.skipped as skip (skip.path)}
						<SettingRow label="{report.name}/{skip.path}" hint={skipText(skip, status.limits.file_bytes, status.limits.depth)} help={HELP}>
							<ValueText value="This worker only" />
						</SettingRow>
					{/each}
					{#if report.skipped_total > report.skipped.length}
						<SettingRow label="{report.name}: {report.skipped_total - report.skipped.length} more files not synced" />
					{/if}
				{/each}
			</div>
		{/if}
	</RowGroup>
{/if}

<style>
	.since {
		color: var(--st-mfg);
	}
</style>
