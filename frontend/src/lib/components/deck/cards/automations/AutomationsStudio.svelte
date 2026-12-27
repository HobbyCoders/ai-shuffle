<script lang="ts">
	/** Shared side panel for the automation collection and pending approvals. */
	import type { Automation, AutomationApproval, TriggerType } from '$lib/api/automations';
	import { ViewPanel, PanelSearch, InlineBanner, RowGroup, SettingRow } from '$lib/components/layout/view';
 import AutomationsList from './AutomationsList.svelte';
	import { onMount } from 'svelte';
	import { Plus } from 'lucide-svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { automationStanding, nextRun, whenText } from './schedule';

	interface Props {
 selectedId?: string | null;
		automations: Automation[];
		pendingApprovals: AutomationApproval[];
		loading?: boolean;
		error?: string;
		/** Something the page has to say while no automation is open. */
		notice?: string;
		onOpenCreate: () => void;
		onOpenDetail: (automation: Automation) => void;
		onApprove: (approvalId: string) => void;
		onDeny: (approvalId: string) => void;
		onClearError: () => void;
		triggerTypeLabel: (type: TriggerType) => string;
	}

	let {
 selectedId = null,		automations,
		pendingApprovals,
		loading = false,
		error = '',
		notice = '',
		onOpenCreate,
		onOpenDetail,
		onApprove,
		onDeny,
		onClearError,
		triggerTypeLabel
	}: Props = $props();

	let searchQuery = $state('');
	const matches = $derived.by(() => {
		const q = searchQuery.trim().toLowerCase();
		return q ? automations.filter(a => a.name.toLowerCase().includes(q) || a.trigger_type.toLowerCase().includes(q) || (a.triggers || []).some(t => t.type.toLowerCase().includes(q)) || a.description?.toLowerCase().includes(q)) : automations;
	});

	let now = $state(Date.now());
	onMount(() => {
		if (!platform.isDesktop) return;
		const clock = setInterval(() => { now = Date.now(); }, 30_000);
		return () => clearInterval(clock);
	});
	const facts = $derived.by(() => {
		if (loading) return '';
		const all = `${automations.length} ${automations.length === 1 ? 'automation' : 'automations'}`;
		const failed = automations.filter((a) => automationStanding(a, now).mark === 'failed').length;
		const times = automations.map((a) => nextRun(a, now)).filter((at) => at !== null);
		return [all, failed && `${failed} failed`, times.length && `next ${whenText(Math.min(...times), now)}`].filter(Boolean).join(', ');
	});
</script>
{#snippet approvals()}
  <RowGroup title="Pending approvals" count={pendingApprovals.length} bare>
   {#each pendingApprovals as approval (approval.id)}
    <SettingRow label={approval.automation_name || 'Automation'} hint={approval.prompt_preview || 'Waiting for your approval.'}>
     <button class="st-btn primary" onclick={() => onApprove(approval.id)}>Approve</button>
     <button class="st-btn" onclick={() => onDeny(approval.id)}>Deny</button>
    </SettingRow>
   {/each}
  </RowGroup>
{/snippet}
<ViewPanel title="Automations" count={matches.length} {loading} {facts} main={{ label: 'New automation', icon: Plus, onclick: onOpenCreate }}>
 {#snippet search()}<PanelSearch bind:value={searchQuery} placeholder="Search automations" />{/snippet}
 {#if error}<InlineBanner tone="warn">{error}<button class="st-btn" onclick={onClearError}>Dismiss</button></InlineBanner>{/if}
 {#if notice}<InlineBanner tone="info">{notice}</InlineBanner>{/if}
 {#if pendingApprovals.length && platform.isDesktop}{@render approvals()}{/if}
 {#if loading}<p class="p-4 text-sm text-muted-foreground" role="status">Loading automations…</p>
 {:else}
  <AutomationsList automations={matches} bind:searchQuery {selectedId} {onOpenDetail} {onOpenCreate} {triggerTypeLabel} {now} />
 {/if}
 {#if pendingApprovals.length && !platform.isDesktop}{@render approvals()}{/if}
</ViewPanel>
