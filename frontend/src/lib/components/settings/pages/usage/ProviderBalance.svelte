<script lang="ts">
	/**
	 * Settings > Usage, an xAI API key: the prepaid balance, this cycle's usage
	 * and the write-only management key that reads them. A reading counts for ten
	 * minutes (`fresh_until`); while the page stays open an expired or failed one
	 * is read again, so the amount does not vanish until the next visit.
	 */
	import { onMount } from 'svelte';
	import { ExternalLink, RefreshCw } from 'lucide-svelte';
	import { getErrorMessage } from '$lib/api/client';
	import { getProviderBalance, saveProviderBalance, removeProviderBalance, type ProviderBalance } from '$lib/api/provider-balances';
	import { getSettingsAccess } from '$lib/settings/access.svelte';
	import { formatAsOf } from '$lib/stores/rate-limit';
	import { formatUsd } from '$lib/components/chat/provider-credit';
	import { balanceDisplay } from '../../providers/credential-display';
	import SavedSecretRow from '../../providers/SavedSecretRow.svelte';
	import RowGroup from '../../rows/RowGroup.svelte';
	import SettingRow from '../../rows/SettingRow.svelte';
	import ValueText from '../../rows/ValueText.svelte';

	/** Least time between automatic re-reads of a balance that is not current. */
	const REREAD_MS = 60_000;

	let { providerId }: { providerId: string } = $props();
	const access = getSettingsAccess();
	let status = $state<ProviderBalance | null>(null);
	let now = $state(Date.now());
	let busy = $state(false);
	let error = $state('');
	const reading = $derived(!error && !status?.last_error_kind && !status?.needs_reauth && status?.status === 'fresh' && status.fetched_at && now <= (status.fresh_until ?? status.fetched_at) ? status.credits : null);
	// Sign first and in the warning colour at zero or below, as everywhere a balance shows.
	const balance = $derived(reading ? balanceDisplay(reading.balance_remaining) : null);
	const refused = $derived(!!status?.configured && status.needs_reauth);
	/** The key that was refused: xAI finds the team with the API key itself. */
	const refusedKey = $derived(status?.last_error_scope === 'inference' ? 'API key' : 'management key');
	const reads = $derived(status?.fetched_at ? formatAsOf(status.fetched_at, now) : '');
	const hint = $derived(
		!status?.configured
			? 'Needs a management key'
			: reads
				? `${reading ? 'Read' : 'Last read'} ${reads}`
				: status.last_error_kind
					? 'Could not read the balance'
					: 'Waiting for the first reading'
	);
	let disposed = false;
	let lastRead = 0;
	let reread: ReturnType<typeof setTimeout> | undefined;

	async function refresh() {
		lastRead = Date.now();
		const value = await getProviderBalance(providerId);
		if (disposed) return;
		now = Date.now();
		status = value;
		error = '';
		clearTimeout(reread);
		if (value.refreshing) reread = setTimeout(load, 1000);
	}

	function load() {
		refresh().catch((e) => { if (!disposed) error = getErrorMessage(e); });
	}

	function tick() {
		now = Date.now();
		if (status?.configured && !reading && !refused && !busy && !document.hidden && now - lastRead >= REREAD_MS) load();
	}

	onMount(() => {
		load();
		const clock = setInterval(tick, 10_000);
		return () => { disposed = true; clearInterval(clock); clearTimeout(reread); };
	});

	async function change(request: () => Promise<ProviderBalance>) {
		if (busy || access.readOnly) return;
		busy = true;
		error = '';
		try {
			status = await request();
			await refresh();
		} catch (e) {
			lastRead = Date.now(); // Leaves the message up before the next automatic read.
			error = getErrorMessage(e);
		} finally {
			busy = false;
		}
	}

	async function save(key: string) {
		await change(() => saveProviderBalance(providerId, key));
		return true; // Never keep the write-only key after dispatch, even on failure.
	}
</script>

<RowGroup title="Balance">
	{#snippet actions()}
		<button type="button" class="st-btn icon ghost sm" aria-label="Refresh balance" title="Refresh balance" disabled={busy} onclick={load}>
			<RefreshCw />
		</button>
	{/snippet}
	{#if !status}
		<SettingRow label={error ? 'Could not load the balance' : 'Loading balance'} />
	{:else}
		<SettingRow label="Credit left" {hint}>
			<ValueText tone={balance?.danger ? 'danger' : 'fg'} value={balance?.text ?? (status.configured ? 'Unavailable' : 'Not connected')} />
		</SettingRow>
		{#if reading?.spend_month !== undefined}<SettingRow label="Cycle usage"><ValueText value={formatUsd(reading.spend_month)} /></SettingRow>{/if}
		{#if reading?.spending_limit !== undefined}<SettingRow label="Postpaid spending limit"><ValueText value={formatUsd(reading.spending_limit)} /></SettingRow>{/if}
		<SavedSecretRow
			label="Management key"
			saved={status.configured}
			placeholder="xAI management key"
			hint="Write-only · synced encrypted"
			busy={busy || access.readOnly}
			onsave={save}
		>
			{#snippet actions()}
				<button type="button" class="st-btn ghost" aria-label="Disconnect balance" disabled={busy || access.readOnly} onclick={() => change(() => removeProviderBalance(providerId))}>Disconnect</button>
			{/snippet}
		</SavedSecretRow>
	{/if}
</RowGroup>
{#if refused}<p class="pv-msg err" role="status">xAI refused the {refusedKey}. Replace it to read the balance.</p>{/if}
{#if status && (!status.configured || (refused && refusedKey === 'management key'))}
	<p class="pv-msg">
		Create a management key with billing read access in the xAI console, under Settings → Management Keys.
		<a class="pv-link" href="https://console.x.ai/" target="_blank" rel="noopener noreferrer">Open xAI console<ExternalLink /></a>
	</p>
{/if}
{#if error}<p class="pv-msg err" role="alert">{error}</p>{/if}
