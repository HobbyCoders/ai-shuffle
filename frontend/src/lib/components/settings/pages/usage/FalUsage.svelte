<script lang="ts">
	/**
	 * Settings > Usage, the fal.ai media key: the account balance, read with
	 * the key itself, written as the chat's usage popover writes it (`-$2.50`,
	 * sign first) and in the warning colour at zero or below (#1583).
	 */
	import { providers } from '$lib/stores/providers.svelte';
	import { formatAsOf } from '$lib/stores/rate-limit';
	import RowGroup from '../../rows/RowGroup.svelte';
	import SettingRow from '../../rows/SettingRow.svelte';
	import ValueText from '../../rows/ValueText.svelte';
	import { balanceDisplay } from '../../providers/credential-display';

	const FAL_BALANCE_HELP = 'Read with the media key itself, at most once every five minutes.';

	const entry = $derived(providers.current.usage?.providers?.find((p) => p.provider_id === 'fal-ai') ?? null);
	const balance = $derived(balanceDisplay(entry?.credits?.balance_remaining));
	const checked = $derived(entry?.fetched_at ? `Read ${formatAsOf(entry.fetched_at, Date.now())}` : undefined);
</script>

<RowGroup title="Balance">
	<SettingRow label="Credit left" hint={checked ?? 'Read with this key'} help={FAL_BALANCE_HELP}>
		<ValueText tone={balance?.danger ? 'danger' : 'fg'} value={balance?.text ?? 'Not reported yet'} />
	</SettingRow>
</RowGroup>
