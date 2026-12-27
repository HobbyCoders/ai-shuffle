<script lang="ts">
	import type { Automation } from '$lib/api/automations';
	import { platform } from '$lib/stores/platform.svelte';
	import { formatAgo } from '$lib/components/layout/session-card-data';
	import { automationStanding, byStanding } from './schedule';
	import { ListItem, EmptyDetail } from '$lib/components/layout/view';
	import StatusDot from '$lib/components/settings/rows/StatusDot.svelte';
	import {
		CalendarClock,
		Plus
	} from 'lucide-svelte';

	interface Props {
 selectedId?: string | null;
		automations: Automation[];
		searchQuery: string;
		onOpenDetail: (automation: Automation) => void;
		onOpenCreate: () => void;
		triggerTypeLabel: (type: any) => string;
		/** Desktop: the time the page tells its rows by. */
		now?: number;
	}

	let {
 selectedId = null,		automations,
		searchQuery = $bindable(),
		onOpenDetail,
		onOpenCreate,
		triggerTypeLabel,
		now = Date.now()
	}: Props = $props();

	const filteredAutomations = $derived(() => {
		if (!searchQuery.trim()) return automations;
		const q = searchQuery.toLowerCase();
		return automations.filter(
			(a) =>
				a.name.toLowerCase().includes(q) ||
				a.trigger_type.toLowerCase().includes(q) ||
				(a.triggers || []).some(t => t.type.toLowerCase().includes(q)) ||
				a.description?.toLowerCase().includes(q)
		);
	});
	const rows = $derived(platform.isDesktop
		? filteredAutomations().map((automation) => ({ automation, stands: automationStanding(automation, now) })).sort((a, b) => byStanding(a.stands, b.stands))
		: []);
</script>
{#if filteredAutomations().length === 0}
 <EmptyDetail icon={CalendarClock} title={searchQuery ? 'No matching automations' : 'No automations yet'}
  message={searchQuery ? 'Try a different search term.' : 'Create a scheduled or event-driven task.'}
  actionLabel={searchQuery ? 'Clear search' : undefined} onAction={() => searchQuery = ''}>
  {#if !searchQuery}<button class="st-btn primary" onclick={onOpenCreate}><Plus size={14} />New automation</button>{/if}
 </EmptyDetail>
{:else if platform.isDesktop}
 <div class="list-group">
 {#each rows as { automation, stands } (automation.id)}
  {@const ran = automation.last_run_at ? Date.parse(automation.last_run_at) : NaN}
  <ListItem id={automation.id} name={automation.name} mark={stands.mark} note={stands.note} noteStrong={stands.strong}
   selected={selectedId === automation.id} onselect={() => onOpenDetail(automation)}
   summary={automation.description || (automation.triggers || [{type: automation.trigger_type}]).map(t => triggerTypeLabel(t.type)).join(', ')}
   meta={Number.isFinite(ran) ? formatAgo(now - ran) : undefined} />
 {/each}
 </div>
{:else}
 <div class="list-group">
 {#each filteredAutomations() as automation (automation.id)}
  {@const state = automation.status === 'paused' ? 'Paused' : !automation.is_enabled ? 'Disabled' : automation.status === 'running' ? 'Running' : automation.status === 'error' ? 'Error' : 'Enabled'}
  {@const tone = state === 'Paused' ? 'warn' : state === 'Disabled' ? 'off' : state === 'Error' ? 'err' : 'ok'}
  <ListItem id={automation.id} name={automation.name} icon={CalendarClock}
   selected={selectedId === automation.id} onselect={() => onOpenDetail(automation)}
   status={tone}
   summary={automation.description || (automation.triggers || [{type: automation.trigger_type}]).map(t => triggerTypeLabel(t.type)).join(' · ')}
   ariaLabel={`${automation.name} — ${state}${automation.description ? ` · ${automation.description}` : ''}`}>
   {#snippet lead()}<span class="automation-state" title={state}><StatusDot {tone} label={state} /></span>{/snippet}
   {#snippet badges()}{#if !automation.profile_id}<span>No agent</span>{/if}{/snippet}
  </ListItem>
  {#if automation.last_error}<p class="px-3 pb-2 text-xs text-muted-foreground" role="status">{automation.last_error}</p>{/if}
 {/each}
 </div>
{/if}
<style>
 .automation-state { display: inline-flex; align-items: center; justify-content: center; width: 10px; }
</style>
