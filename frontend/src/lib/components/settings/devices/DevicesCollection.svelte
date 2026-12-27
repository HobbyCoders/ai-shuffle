<script lang="ts">
	/**
	 * Devices: the Shuffle account, approval requests, pairing codes, this
	 * worker, the other workers, phones and browsers, devices known only to
	 * the account, and legacy shared-database installs. "Add device" makes a
	 * pairing code item.
	 */
	import { onMount } from 'svelte';
	import {
		CircleUser,
		Cloud,
		Database,
		Globe,
		MonitorSmartphone,
		QrCode,
		Server,
		ShieldQuestion,
		Smartphone
	} from 'lucide-svelte';
	import { settingsNav } from '$lib/settings/navigation.svelte';
	import { ownerAccess } from '$lib/stores/owner-access.svelte';
	import { FORBIDDEN_TEXT } from '$lib/settings/access.svelte';
	import type { SettingsIcon } from '$lib/settings/categories';
	import type { StatusTone } from '$lib/settings/types';
	import { NETWORK_STATE_LABELS } from '$lib/api/network-status';
	import CollectionPage from '../shell/CollectionPage.svelte';
	import EmptyDetail from '../shell/EmptyDetail.svelte';
	import ListItem from '../rows/ListItem.svelte';
	import RowGroup from '../rows/RowGroup.svelte';
	import InlineBanner from '../rows/InlineBanner.svelte';
	import AccountDetail from './AccountDetail.svelte';
	import RequestDetail from './RequestDetail.svelte';
	import PairingDetail from './PairingDetail.svelte';
	import ThisWorkerDetail from './ThisWorkerDetail.svelte';
	import DeviceDetail from './DeviceDetail.svelte';
	import { clientKind, clientPlatform, devicesModel, type DevicesModel } from './devices-model.svelte';
	import { isPendingRequest, requestId, requestStatusText } from './device-requests.svelte';
	import { KIND_NAME } from './pairing-codes.svelte';
	import { accountStatus } from './device-status';
	import { heldCount } from './skill-sync';

	interface Props {
		/** Tests pass their own model. */
		model?: DevicesModel;
	}

	let { model = devicesModel }: Props = $props();
	const heldSkills = $derived(heldCount(model.status?.prose_skills?.skills));

	const CATEGORY = 'devices' as const;
	const RECENT_MS = 10 * 60 * 1000;
	let filter = $state('');

	onMount(() => model.start());

	interface Row {
		id: string;
		name: string;
		summary: string;
		status: StatusTone;
		icon: SettingsIcon;
	}

	const selfTone: Record<string, StatusTone> = {
		ready: 'ok',
		syncing: 'busy',
		waiting: 'busy',
		'needs-setup': 'warn',
		offline: 'err'
	};

	function recent(iso: string | null | undefined): boolean {
		if (!iso) return false;
		const t = new Date(iso).getTime();
		return Number.isFinite(t) && model.now - t < RECENT_MS;
	}

	const allGroups = $derived.by((): { label: string; rows: Row[] }[] => {
		const acct = accountStatus(model.account);
		const list: { label: string; rows: Row[] }[] = [
			{
				label: 'Account',
				rows: [{ id: 'account', name: 'Shuffle account', summary: acct.summary, status: acct.tone, icon: CircleUser }]
			},
			{
				label: 'Requests',
				// Only items that still need a decision. Approved phones are listed
				// under Phones and browsers; revoked, denied and expired ones need
				// no action here. RequestDetail still opens a decided item by id.
				rows: model.requests.devices
					.filter((d) => isPendingRequest(d, model.now))
					.map((d) => ({
						id: requestId(d),
						name: d.device_name || 'Unnamed device',
						summary: requestStatusText(d),
						status: 'warn' as StatusTone,
						icon: ShieldQuestion
					}))
			},
			{
				label: 'Pairing codes',
				rows: model.pairing.items.map((item) => ({
					id: item.id,
					name: KIND_NAME[item.kind],
					summary: item.grant
						? `Works once, ${model.pairing.countdown(item)} left`
						: item.creating
							? 'Creating…'
							: item.expired
								? 'Expired'
								: item.error
									? 'Not created'
									: 'Not created yet',
					status: item.grant || item.creating ? 'busy' : 'off',
					icon: QrCode
				}))
			},
			{
				label: 'This worker',
				rows: model.status
					? [
							{
								id: 'self',
								name: model.workerLabel,
								// The held-skill warning leads: the summary is one ellipsized line.
								summary: [
									heldSkills ? `${heldSkills} ${heldSkills === 1 ? 'skill' : 'skills'} not syncing` : '',
									model.status.revision,
									model.status.version,
									model.status.platform,
									NETWORK_STATE_LABELS[model.uiState].toLowerCase()
								]
									.filter(Boolean)
									.join(', '),
								status: selfTone[model.uiState],
								icon: Server
							}
						]
					: []
			},
			{
				label: 'Workers',
				rows: [
					...model.members.map((m) => ({
						id: `member:${m.device_id}`,
						name: m.name,
						summary: [m.revision, m.version, m.platform, m.online ? 'online' : model.seen(m.last_seen).toLowerCase()]
							.filter(Boolean)
							.join(', '),
						status: (m.online ? 'ok' : 'off') as StatusTone,
						icon: Server
					})),
					...model.joining.map((j) => ({
						id: j.key,
						name: j.name,
						summary: j.via === 'account' ? 'Joining through your account' : 'Joining with an invite',
						status: 'busy' as StatusTone,
						icon: Server
					}))
				]
			},
			{
				label: 'Phones and browsers',
				rows: model.clients.map((c) => ({
					id: `client:${c.id}`,
					name: c.device_name,
					summary: [clientKind(c), clientPlatform(c), model.seen(c.last_seen).toLowerCase()].filter(Boolean).join(', '),
					status: (recent(c.last_seen) ? 'ok' : 'off') as StatusTone,
					icon: clientKind(c) === 'Phone' ? Smartphone : Globe
				}))
			},
			{
				label: 'On your account',
				rows: model.accountDevices.map((d) => ({
					id: d.key,
					name: d.name,
					summary: `${d.kind}, availability unknown`,
					status: 'off' as StatusTone,
					icon: d.kind === 'Worker' ? Server : d.kind === 'Phone' ? Smartphone : d.kind === 'Browser' ? Globe : Cloud
				}))
			},
			{
				label: 'Shared database',
				rows: model.legacyInstalls.map((i) => ({
					id: `legacy:${i.id}`,
					name: i.device_name,
					summary: i.approved === false ? 'Not approved' : i.online ? 'Online' : model.seen(i.last_seen),
					status: (i.approved === false ? 'warn' : i.online ? 'ok' : 'off') as StatusTone,
					icon: Database
				}))
			}
		];
		return list.filter((g) => g.rows.length);
	});
 const rowCount = $derived(allGroups.reduce((n, group) => n + group.rows.length, 0));
 const groups = $derived.by(() => {
  const q = filter.trim().toLowerCase();
  return allGroups.map(g => ({ ...g, rows: q ? g.rows.filter(r => `${r.name} ${r.summary} ${g.label}`.toLowerCase().includes(q)) : g.rows })).filter(g => g.rows.length);
 });

	const count = $derived(
		model.complete
			? model.total
			: model.workersLoaded || model.clientsLoaded || model.workersError || model.clientsError
				? `${model.total} loaded`
				: ''
	);
	const selected = $derived(settingsNav.selectedItem(CATEGORY));

	async function add() {
		const id = await model.pairing.add();
		settingsNav.selectItem(id, CATEGORY);
	}
</script>

<CollectionPage category={CATEGORY} {count} addLabel="Add device" onAdd={add} filterPlaceholder={rowCount > 6 || filter ? "Filter devices" : null} bind:filter>
	{#snippet list()}
		{#if model.statusError}
			<InlineBanner tone="warn">
				<span role="alert">{model.statusError}</span>
				{#snippet actions()}<button type="button" class="st-btn sm" onclick={() => model.loadStatus()}>Retry</button
					>{/snippet}
			</InlineBanner>
		{/if}
		{#if model.workersError}
			<InlineBanner tone="warn">
				<span role="alert">Workers: {model.workersError}</span>
				{#snippet actions()}<button type="button" class="st-btn sm" onclick={() => model.loadWorkers()}
						>Retry workers</button
					>{/snippet}
			</InlineBanner>
		{/if}
		{#if model.clientsError}
			<InlineBanner tone="warn">
				<span role="alert">Phones and browsers: {model.clientsError}</span>
				{#snippet actions()}
					<button type="button" class="st-btn sm" onclick={() => model.loadClients()}>Retry phones and browsers</button>
				{/snippet}
			</InlineBanner>
		{/if}
		{#if model.requests.error && !model.requests.byId(selected)}
			<InlineBanner tone="warn">
				<span role="alert">
					{#if model.requests.refused}
						This browser cannot show or answer approval requests. Use the desktop app, a browser signed in with the owner
						password, or a phone or browser you already approved.
						{#if ownerAccess.status?.trusted_lan}
							Trusted LAN let this browser in without a sign-in.
							{#if ownerAccess.status.password_set}
								Turn it off under Settings > Security, sign in with the owner password when asked, and come back. You can
								then turn it on again.
							{:else}
								Set an owner password under Settings > Security to sign this browser in, and come back.
							{/if}
						{/if}
					{:else}
						Approval requests: {model.requests.error}
					{/if}
				</span>
				{#snippet actions()}
					<button type="button" class="st-btn sm" disabled={model.requests.loading} onclick={() => model.requests.refresh()}
						>Retry requests</button
					>
				{/snippet}
			</InlineBanner>
		{/if}
		{#if model.stale && model.status}
			<InlineBanner tone="info">No answer from the worker. Showing saved data.</InlineBanner>
		{/if}
		{#if model.startupSyncNote}
			<InlineBanner tone="info">{model.startupSyncNote}</InlineBanner>
		{/if}
		{#if model.error}
			<InlineBanner tone="warn">
				<span role="alert">{model.error}</span>
				{#snippet actions()}<button type="button" class="st-btn ghost sm" onclick={() => (model.error = '')}
						>Dismiss</button
					>{/snippet}
			</InlineBanner>
		{/if}
		{#if model.forbidden}<p class="st-empty">{FORBIDDEN_TEXT}</p>{/if}
		{#if model.notice}<p class="notice" role="status">{model.notice}</p>{/if}

		{#each groups as group (group.label)}
   <RowGroup title={group.label}>
			{#each group.rows as row (row.id)}
				<ListItem variant="card" id={row.id} name={row.name} summary={row.summary} status={row.status} icon={row.icon} category={CATEGORY} />
			{/each}
   </RowGroup>
		{/each}
		{#if !model.clientsLoaded && !model.clientsError && !model.forbidden}
			<p class="st-empty" role="status">Loading devices…</p>
		{/if}
		{#if model.account.profile && model.account.profile.devices === undefined}
			<p class="st-empty">Update the account service to list its phones and browsers.</p>
		{/if}
		{#if filter.trim() && groups.length === 0}<EmptyDetail message="Nothing matches." actionLabel="Clear" onAction={() => filter = ''} />{/if}
	{/snippet}
	{#snippet detail()}
		{@const request = model.requests.byId(selected)}
		{@const code = model.pairing.byId(selected)}
		{#if selected === 'account'}
			<AccountDetail flow={model.account} />
		{:else if request}
			<RequestDetail requests={model.requests} device={request} />
		{:else if code}
			<PairingDetail pairing={model.pairing} item={code} />
		{:else if selected === 'self' && model.status}
			<ThisWorkerDetail {model} />
		{:else if selected && selected !== 'self' && model.status !== null && selected.includes(':')}
			<DeviceDetail {model} key={selected} />
		{:else if model.forbidden && !model.status}
			<EmptyDetail icon={MonitorSmartphone} title="Devices" message={FORBIDDEN_TEXT} />
		{:else}
			<EmptyDetail icon={MonitorSmartphone} message="Select a device." idle />
		{/if}
	{/snippet}
</CollectionPage>

<style>
	.notice {
		margin: 6px 4px 4px;
		padding: 6px 10px;
		font-size: 12.5px;
		color: var(--st-mfg);
		border-radius: var(--st-radius-md);
		background: var(--st-muted);
	}
</style>
