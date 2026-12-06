<script lang="ts">
	/**
	 * Settings > Usage, one API key: OpenRouter credits (read with the key) or
	 * the xAI management balance. Rendered only for a key that has one
	 * (provider-usage.ts).
	 */
	import { onMount } from 'svelte';
	import { ExternalLink } from 'lucide-svelte';
	import { getOpenRouterUsage, type OpenRouterUsageStatus } from '$lib/api/openrouter-billing';
	import RowGroup from '../../rows/RowGroup.svelte';
	import SettingRow from '../../rows/SettingRow.svelte';
	import ValueText from '../../rows/ValueText.svelte';
	import ProviderBalance from './ProviderBalance.svelte';
	import { balanceDisplay } from '../../providers/credential-display';

	interface Props {
		providerId: string;
		openRouter: boolean;
		xai?: boolean;
	}

	let { providerId, openRouter, xai = false }: Props = $props();
	let credits = $state<OpenRouterUsageStatus | null>(null);
	const balance = $derived(balanceDisplay(credits?.credits?.balance_remaining));

	onMount(() => {
		if (!openRouter) return;
		let disposed = false;
		getOpenRouterUsage(providerId)
			.then((value) => {
				if (!disposed) credits = value;
			})
			.catch(() => {});
		return () => {
			disposed = true;
		};
	});
</script>

{#if xai}
	<ProviderBalance {providerId} />
{/if}

{#if openRouter}
	<RowGroup title="Credits">
		<SettingRow
			label="Credit left"
			hint="Read with this key"
			help="Refreshes on demand, at most once every five minutes. If this key cannot read account credits, Usage shows its key limit or an unavailable balance, never spending as credit left."
		>
			<ValueText tone={balance?.danger ? 'danger' : 'fg'} value={balance?.text ?? 'Not reported yet'} />
		</SettingRow>
		{#if credits?.configured}
			<SettingRow label="Legacy management key" hint="Kept, not changed">
				<ValueText value="Configured" />
			</SettingRow>
		{/if}
		<SettingRow label="OpenRouter">
			<a class="pv-link" href="https://openrouter.ai/settings/credits" target="_blank" rel="noopener noreferrer"
				>Open OpenRouter<ExternalLink /></a
			>
		</SettingRow>
	</RowGroup>
{/if}
