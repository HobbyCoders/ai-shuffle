<script lang="ts">
	/** Shared side panel for the automation collection and pending approvals. */
	import type { Automation, AutomationApproval, TriggerType } from '$lib/api/automations';
	import { ViewPanel, PanelSearch, PanelIconButton, InlineBanner, RowGroup, SettingRow } from '$lib/components/layout/view';
 import AutomationsList from './AutomationsList.svelte';
	import { Plus } from 'lucide-svelte';

	interface Props {
 selectedId?: string | null;
		automations: Automation[];
		pendingApprovals: AutomationApproval[];
		loading?: boolean;
		error?: string;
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
</script>
<ViewPanel title="Automations" count={matches.length} {loading}>
 {#snippet actions()}<PanelIconButton label="New automation" icon={Plus} onclick={onOpenCreate} />{/snippet}
 {#snippet search()}<PanelSearch bind:value={searchQuery} placeholder="Search automations" />{/snippet}
 {#if error}<InlineBanner tone="warn">{error}<button class="st-btn" onclick={onClearError}>Dismiss</button></InlineBanner>{/if}
 {#if loading}<p class="p-4 text-sm text-muted-foreground" role="status">Loading automations…</p>
 {:else}
  <AutomationsList automations={matches} bind:searchQuery {selectedId} {onOpenDetail} {onOpenCreate} {triggerTypeLabel} />
 {/if}
 {#if pendingApprovals.length}
  <RowGroup title="Pending approvals" count={pendingApprovals.length} bare>
   {#each pendingApprovals as approval (approval.id)}
    <SettingRow label={approval.automation_name || 'Automation'} hint={approval.prompt_preview || 'Waiting for your approval.'}>
     <button class="st-btn primary" onclick={() => onApprove(approval.id)}>Approve</button>
     <button class="st-btn" onclick={() => onDeny(approval.id)}>Deny</button>
    </SettingRow>
   {/each}
  </RowGroup>
 {/if}
</ViewPanel>
