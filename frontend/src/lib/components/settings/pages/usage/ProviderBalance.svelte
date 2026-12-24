<script module lang="ts">
	/**
	 * The last key change by provider, until its outcome has been shown: the page
	 * can be left before the answer and reopened before or after it. Holds only
	 * why the change was refused ('' when it was not), never the key.
	 */
	const changes = new Map<string, Promise<string>>();
	const forget = (id: string, change: Promise<string>) => { if (changes.get(id) === change) changes.delete(id); };
</script>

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
	/** Why the balance could not be read; the next reading clears it. */
	let error = $state('');
	/** Why the last key change was refused; only a new change clears it. */
	let changeError = $state('');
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
	/** The newest read or key change; an older read's answer is dropped. */
	let latest = 0;
	let reread: ReturnType<typeof setTimeout> | undefined;

	async function refresh() {
		const mine = ++latest;
		lastRead = Date.now();
		let value: ProviderBalance;
		try {
			value = await getProviderBalance(providerId);
		} catch (e) {
			if (!disposed && mine === latest) error = getErrorMessage(e);
			return;
		}
		if (disposed || mine !== latest) return;
		now = Date.now();
		status = value;
		error = '';
		clearTimeout(reread);
		if (value.refreshing) reread = setTimeout(refresh, 1000);
	}

	function tick() {
		now = Date.now();
		if (status?.configured && !reading && !refused && !busy && !document.hidden && now - lastRead >= REREAD_MS) void refresh();
	}

	onMount(() => {
		void refresh();
		const pending = changes.get(providerId);
		if (pending) void follow(pending);
		const clock = setInterval(tick, 10_000);
		return () => { disposed = true; clearInterval(clock); clearTimeout(reread); };
	});

	async function change(request: () => Promise<ProviderBalance>) {
		if (busy || access.readOnly) return;
		busy = true;
		error = changeError = '';
		latest++; // A read already on its way describes the previous key.
		clearTimeout(reread);
		const id = providerId;
		const sent = request();
		const outcome = sent.then(() => '', (e) => getErrorMessage(e));
		changes.set(id, outcome);
		try {
			status = await sent;
			await refresh();
		} catch (e) {
			if (disposed) return; // Nobody sees it: it waits for the page to come back.
			changeError = getErrorMessage(e);
			await refresh(); // The change can be saved although its answer is an error.
		} finally {
			busy = false;
		}
		forget(id, outcome);
	}

	/** Shows the outcome of a change sent before this page was last left. */
	async function follow(outcome: Promise<string>) {
		const refusal = await outcome;
		if (disposed) return;
		if (refusal && changes.get(providerId) === outcome) { // Else a newer change took its place.
			changeError = refusal;
			forget(providerId, outcome);
		}
		await refresh();
	}

	/** Answers at once, so the row clears the write-only key on dispatch, even if the save then fails. */
	async function save(key: string) {
		void change(() => saveProviderBalance(providerId, key));
		return true;
	}
</script>

<RowGroup title="Balance">
	{#snippet actions()}
		<button type="button" class="st-btn icon ghost sm" aria-label="Refresh balance" title="Refresh balance" disabled={busy} onclick={refresh}>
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
{#if changeError}<p class="pv-msg err" role="alert">{changeError}</p>{/if}
{#if error}<p class="pv-msg err" role="alert">{error}</p>{/if}
