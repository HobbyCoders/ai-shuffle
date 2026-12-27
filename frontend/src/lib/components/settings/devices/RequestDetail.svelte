<script lang="ts">
	/**
	 * A browser or phone that signed in through the account and asks this worker
	 * to let it in. Allow it only after both show the same code. Phone apps from
	 * before the code show their device ID instead.
	 */
	import { RefreshCw, ShieldQuestion } from 'lucide-svelte';
	import type { WorkerDeviceConfirmation } from '$lib/api/worker-device-confirmations';
	import DetailPane from '../shell/DetailPane.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import SettingRow from '../rows/SettingRow.svelte';
	import ValueText from '../rows/ValueText.svelte';
	import InlineConfirm from '../rows/InlineConfirm.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import HelpTip from '../rows/HelpTip.svelte';
	import { isBrowserRequest, requestExpired, requestId, requestStatusText, type DeviceRequests } from './device-requests.svelte';

	interface Props {
		requests: DeviceRequests;
		device: WorkerDeviceConfirmation;
	}

	let { requests, device }: Props = $props();

	const PHONE_HELP =
		'Only allow a phone you are setting up yourself, right now, and only when both show the same code. An app that shows a device ID instead needs an update to show a code; without it, compare every character of the ID, and allow it only if the phone shows that ID for this same worker, right now. The phone gets full owner access, including the Vault. Its name comes from the phone and is not proof.';

	const BROWSER_HELP =
		'Only allow a browser you are signing in yourself, right now, and only when both show the same code. It gets full owner access, including the Vault. The name and address come from the browser and are not proof.';

	const browser = $derived(isBrowserRequest(device));
	const signIn = $derived(device.browser_sign_in);
	const time = (iso: string) => new Date(iso).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
	const name = $derived(device.device_name || 'Unnamed device');
	const expired = $derived(requestExpired(device));
	const open = $derived(!device.revoked_at && device.confirmation !== 'denied');
	const pending = $derived(open && device.confirmation === 'pending');
	const blocked = $derived(requests.saving || Boolean(requests.error));
	const tone = $derived(
		device.revoked_at
			? 'off'
			: device.confirmation === 'pending'
				? expired
					? 'off'
					: 'warn'
				: device.confirmation === 'approved'
					? 'ok'
					: 'err'
	);
	const expires = $derived(
		device.api_key_expires_at
			? new Date(device.api_key_expires_at).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) +
					(expired ? ', expired' : '')
			: null
	);
</script>

<DetailPane
	{name}
	icon={ShieldQuestion}
	status={tone}
	statusText={pending ? (expired ? 'Request ended' : 'Awaiting your approval') : requestStatusText(device)}
	badge="Access request"
	subtitle={pending ? 'Wants to sign in as the owner' : undefined}
	category="devices"
	item={requestId(device)}
	dangerRows={open && !pending ? denyRow : undefined}
	facts={signIn ? [
		{ label: browser ? 'Browser' : 'Phone', value: name },
		{ label: 'Internet address', value: signIn.client_ip, mono: true },
		{ label: 'Asked at', value: time(signIn.created_at) },
		{ label: 'Ends at', value: time(signIn.expires_at) }
	] : [
		{ label: 'Device ID', value: device.hub_device_id || device.device_id, mono: true },
		{ label: 'Platform', value: device.platform || 'Unknown' },
		{ label: 'Key expires', value: expires }
	]}
>
	{#snippet banner()}
		{#if requests.error}
			<InlineBanner tone="warn">
				<span role="alert">{requests.error} Use this worker or an approved device, then refresh.</span>
			</InlineBanner>
		{/if}
		{#if requests.notice}
			<InlineBanner tone="info"><span role="status">{requests.notice}</span></InlineBanner>
		{/if}
	{/snippet}

	<RowGroup title={signIn ? 'Check the code' : 'Request'}>
		{#snippet actions()}<HelpTip text={browser ? BROWSER_HELP : PHONE_HELP} about="Approving devices" />{/snippet}
		{#if signIn}
			<SettingRow
				label={browser ? 'Code shown in the browser' : 'Code shown on the phone'}
				hint="Allow it only if both codes are the same"
			>
				<span class="match-code">{signIn.match_code}</span>
			</SettingRow>
		{/if}
		{#if signIn && !browser}
			<SettingRow
				label="Device ID"
				hint="Only for an app that shows no code. Compare every character, and allow it only if the phone shows it for this same worker, right now. Or update the app"
				wrapHint
			>
				<span class="device-id">{device.hub_device_id || device.device_id}</span>
			</SettingRow>
		{/if}
		{#if pending}
			<!-- Under the code it depends on, and one question at a time. -->
			<SettingRow
				label={signIn ? (browser ? 'Sign this browser in?' : 'Let this phone in?') : browser ? 'This sign-in has ended' : 'This request has ended'}
				hint={signIn ? 'It becomes the owner here' : browser ? 'Start again in the browser' : 'Open this worker again on the phone'}
			>
				{#if !requests.isArmed(device, true)}
					<InlineConfirm
						label="Deny"
						question="Deny it?"
						disabled={blocked}
						bind:armed={() => requests.isArmed(device, false), (v) => (v ? requests.arm(device, false) : requests.disarm())}
						onConfirm={() => requests.decide()}
					/>
				{/if}
				{#if signIn && !requests.isArmed(device, false)}{@render approve()}{/if}
			</SettingRow>
		{/if}
		{#if device.confirmation === 'denied'}
			<SettingRow
				label="Denied for good"
				hint={browser ? 'It can ask again with a new sign-in' : 'To ask again, sign out and in again in the phone app'}
			>
				<ValueText value="Cannot be approved again" />
			</SettingRow>
		{/if}
		<SettingRow label="Requests">
			<button
				type="button"
				class="st-btn"
				disabled={requests.loading || requests.saving}
				onclick={() => requests.refresh()}
			>
				<RefreshCw />{requests.loading ? 'Refreshing…' : 'Refresh requests'}
			</button>
		</SettingRow>
	</RowGroup>
</DetailPane>

{#snippet approve()}
	<InlineConfirm
		label="Allow"
		question={browser ? 'Codes match?' : 'Same on the phone?'}
		tone="primary"
		variant="primary"
		disabled={blocked || expired}
		bind:armed={() => requests.isArmed(device, true), (v) => (v ? requests.arm(device, true) : requests.disarm())}
		onConfirm={() => requests.decide()}
	/>
{/snippet}

{#snippet denyRow()}
	<SettingRow
		label={device.confirmation === 'approved' ? 'Revoke approval' : 'Deny this request'}
		hint={device.confirmation === 'approved' ? 'Stops its chats here' : 'Final for this identity'}
	>
		<InlineConfirm
			label={device.confirmation === 'approved' ? 'Revoke' : 'Deny'}
			question="{device.confirmation === 'approved' ? 'Revoke' : 'Deny'} {name}?"
			disabled={blocked}
			bind:armed={() => requests.isArmed(device, false), (v) => (v ? requests.arm(device, false) : requests.disarm())}
			onConfirm={() => requests.decide()}
		/>
	</SettingRow>
{/snippet}

<style>
	/* Compared character by character, so it wraps and is never cut off. */
	.device-id {
		font-family: var(--font-mono, monospace);
		font-size: 13px;
		color: var(--st-fg);
		overflow-wrap: anywhere;
	}
	.match-code {
		font-family: var(--font-mono, monospace);
		font-size: 20px;
		font-weight: 600;
		letter-spacing: 0.1em;
		color: var(--st-fg);
	}
</style>
