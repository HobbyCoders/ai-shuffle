<script lang="ts">
	import { detailLine } from './credential-display';
	/**
	 * A ChatGPT or SuperGrok subscription (device-code sign-in). Overview has
	 * the sign-in state and Reconnect; Models the curation. The allowance and
	 * the banked resets live on Settings > Usage; the header line sums them up.
	 */
	import { onMount, untrack } from 'svelte';
	import { RefreshCw } from 'lucide-svelte';
	import { getErrorMessage } from '$lib/api/client';
	import { providers } from '$lib/stores/providers.svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { flashSaved } from '$lib/settings/save-status.svelte';
	import { NATIVE_IMAGE_HELP } from '$lib/settings/entries/providers';
	import DetailPane from '../shell/DetailPane.svelte';
	import type { DangerAction } from '../shell/DangerZone.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import ValueText from '../rows/ValueText.svelte';
	import TextField from '../rows/TextField.svelte';
	import ProviderTile from './ProviderTile.svelte';
	import ModelCuration from './ModelCuration.svelte';
	import DeviceCodeSetup from './setup/DeviceCodeSetup.svelte';
	import { BankedResets, isGrokSubscription } from './banked-resets.svelte';
	import { planLabel, supportsNativeImages, type CredentialView, type ProviderView } from './providers-model';
	import CredentialControl from './CredentialControl.svelte';
	import LinkValue from '../rows/LinkValue.svelte';
	import { usageTarget } from '../pages/usage/usage-target';

	interface Props {
		credential: CredentialView;
		provider: ProviderView;
	}

	let { credential, provider }: Props = $props();

	const row = $derived(credential.row!);
	const grok = $derived(isGrokSubscription(row));
	const signedIn = $derived(!!row.codex_access_token_set && !row.needs_reauth);
	const banked = untrack(() => new BankedResets(() => credential.row!));
	let reconnecting = $state(false);
	let saving = $state(false);
	let error = $state('');

	async function rename(name: string) {
		if (saving || !name.trim() || name.trim() === row.name) return;
		saving = true;
		error = '';
		try {
			await providers.saveProvider({ name: name.trim(), provider_type: row.provider_type, base_url: row.base_url }, row.id);
			flashSaved();
		} catch (e) { error = getErrorMessage(e, 'Could not rename this account'); }
		finally { saving = false; }
	}

	const usageEntry = $derived(providers.current.usage?.providers?.find((p) => p.provider_id === row.id) ?? null);
	const weekly = $derived(usageEntry?.windows?.find((w) => w.type === 'seven_day') ?? null);

	const position = $derived(
		!row.enabled
			? 'Not in the model picker'
			: signedIn
				? `${row.models.length} models in picker`
				: 'Sign in again to use it'
	);

	const line = $derived(detailLine(
		position,
		planLabel(usageEntry?.plan_type) ?? planLabel(row.account_plan),
		weekly ? `${Math.round(weekly.utilization)}% of the week used` : null,
		banked.hasLoaded && banked.availableCount ? `${banked.availableCount} banked resets` : null
	));

	const tabs = [{ id: 'Overview' }, { id: 'Models' }];

	const danger = $derived<DangerAction[]>([
		{
			label: 'Remove this credential',
			hint: 'Signs out this account',
			button: 'Remove',
			question: `Remove ${credential.name}?`,
			onConfirm: async () => {
				// Deleting closes this detail; capture its props first (#1651).
				const back = provider.item;
				await providers.deleteProvider(row.id);
				settingsNav.selectItem(back, 'providers');
			}
		}
	]);

	function reconnect() {
		settingsNav.setTab('providers', credential.item, 'Overview');
		reconnecting = true;
	}

	onMount(() => {
		if (signedIn) void banked.refresh();
		void providers.loadUsage();
	});
</script>

<DetailPane
	name={credential.name}
	status={credential.attention ? credential.status : undefined}
	statusText={credential.attention ? credential.statusText : undefined}
	subtitle={line}
	{tabs}
	{danger}
	item={credential.item}
>
	{#snippet tile()}<ProviderTile {provider} size="lg" />{/snippet}
	{#snippet primary()}
		{#if !signedIn && !reconnecting}
			<button type="button" class="st-btn warn" onclick={reconnect}><RefreshCw />Reconnect</button>
		{/if}
		<CredentialControl {credential} showState />
	{/snippet}
	{#snippet children(tab: string | null)}
		{#if tab === 'Models'}
			{#key row.id}<ModelCuration {row} />{/key}
		{:else if reconnecting}
			<RowGroup title="Reconnect" bare>
				<DeviceCodeSetup
					kind={grok ? 'xai' : 'codex'}
					existingProviderId={row.id}
					onDone={() => {
						reconnecting = false;
						flashSaved();
						void banked.refresh();
					}}
					onCancel={() => (reconnecting = false)}
				/>
			</RowGroup>
		{:else}
			{#if error}<p class="pv-msg err" role="alert">{error}</p>{/if}
			<RowGroup title="Account">
				<SettingRow label="Name"><TextField value={row.name} width={220} maxlength={120} disabled={saving} onchange={rename} /></SettingRow>
				<SettingRow label="Sign-in">
					<ValueText
						status={signedIn ? 'ok' : 'warn'}
						value={row.needs_reauth ? 'Reconnect needed' : signedIn ? 'Valid, refreshes itself' : 'Not signed in'}
					/>
				</SettingRow>
				<SettingRow label="Endpoint">
					<ValueText mono value={row.base_url.replace(/^https?:\/\//, '')} />
				</SettingRow>
				<SettingRow label="Allowance and resets">
					<LinkValue label="Usage" ariaLabel={`See ${credential.name} in Usage`} target={usageTarget(credential.item)} />
				</SettingRow>
			</RowGroup>
			{#if supportsNativeImages(row)}
				<RowGroup title="Use">
					<SettingRow label="Native image generation" help={NATIVE_IMAGE_HELP}>
						<ValueText status="ok" value="Supported" />
					</SettingRow>
				</RowGroup>
			{/if}
		{/if}
	{/snippet}
</DetailPane>
