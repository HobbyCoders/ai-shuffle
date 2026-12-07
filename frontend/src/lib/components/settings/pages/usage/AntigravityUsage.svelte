<script lang="ts">
	/**
	 * Settings > Usage, one Antigravity provider: the agent's own /usage
	 * reading, read on demand. Refresh forces a read and follows the pass (as
	 * the composer's usage popover does) until it lands.
	 */
	import { onMount } from 'svelte';
	import { ExternalLink, RefreshCw } from 'lucide-svelte';
	import { getErrorMessage } from '$lib/api/client';
	import { providers } from '$lib/stores/providers.svelte';
	import { remainingFromUsedPct, windowLabel, windowRolledOver } from '$lib/stores/rate-limit';
	import RowGroup from '../../rows/RowGroup.svelte';
	import SettingRow from '../../rows/SettingRow.svelte';
	import ValueText from '../../rows/ValueText.svelte';
	import { antigravity } from '../../providers/antigravity.svelte';

	let { rowId }: { rowId: string } = $props();

	let busy = $state(false);
	let error = $state('');
	let now = $state(Date.now());
	let destroyed = false;

	async function refresh() {
		busy = true;
		error = '';
		try {
			await providers.readUsage(true);
			const deadline = Date.now() + 30_000;
			while (!destroyed && providers.current.usage?.provider_refreshing && Date.now() < deadline) {
				await new Promise((r) => setTimeout(r, 1_000));
				await providers.readUsage();
			}
		} catch (e) {
			if (!destroyed) error = `Refresh failed: ${getErrorMessage(e)}`;
		} finally {
			busy = false;
		}
	}

	const entry = $derived(providers.current.usage?.providers?.find((p) => p.provider_id === rowId) ?? null);
	const windows = $derived(entry?.windows ?? []);
	const readState = $derived(
		entry?.last_error_kind === 'unavailable' || entry?.last_error_kind === 'timeout' || entry?.status === 'unavailable'
			? 'unavailable'
			: !entry?.last_success_at
				? 'never'
				: entry.status === 'stale'
					? 'stale'
					: 'fresh'
	);
	const dashboard = $derived(entry?.source_info?.dashboard_url || antigravity.meta?.dashboard_url || null);

	onMount(() => {
		void antigravity.load();
		const clock = setInterval(() => {
			now = Date.now();
		}, 1000);
		return () => {
			destroyed = true;
			clearInterval(clock);
		};
	});
</script>

<RowGroup title="Quota">
	{#each windows as w (w.type)}
		{@const hint = windowRolledOver(w, now) ? 'Reset · awaiting next report' : readState === 'fresh' ? undefined : 'Last reading'}
		<SettingRow label={windowLabel(w.type, w.label)} {hint}>
			<ValueText tone="fg" value={`${remainingFromUsedPct(w, now)}% left`} />
		</SettingRow>
	{/each}
	<SettingRow
		label="Reading"
		hint="From the agent's own /usage, only when you refresh"
		help="Google documents no usage API for Antigravity. AI Shuffle asks the agent on this worker when you refresh, at most every 30 seconds, and shows unavailable when its reply cannot be read."
	>
		<ValueText
			status={readState === 'fresh' ? 'ok' : readState === 'never' ? undefined : 'warn'}
			value={readState === 'unavailable' ? 'Unavailable' : readState === 'never' ? 'Not read yet' : readState === 'stale' ? 'Old reading' : 'Current'}
		/>
	</SettingRow>
</RowGroup>
<div class="pv-acts">
	{#if dashboard}
		<a class="st-btn ghost" href={dashboard} target="_blank" rel="noopener noreferrer"
			><ExternalLink />{entry?.source_info?.dashboard_label || 'Antigravity FAQ'}</a
		>
	{/if}
	<button type="button" class="st-btn" disabled={busy} onclick={refresh}><RefreshCw />{busy ? 'Reading' : 'Refresh'}</button>
</div>
{#if error}<p class="pv-msg err" role="alert">{error}</p>{/if}
