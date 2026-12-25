<script lang="ts">
	import '$lib/components/ui/surfaces.css';
 import { tick, untrack } from 'svelte';
 import { Search, ArrowUpRight, SlidersHorizontal } from 'lucide-svelte';
 import type { Session } from '$lib/api/client';
 import type { ViewType } from '$lib/stores/layout.svelte';
 import { createSearchSources, searchPages, terminalPage, matches, mergeSameTargets, settingsResults, type SearchGroup, type SearchItem, type SettingsQuery } from '$lib/api/search';
 import type { SearchItem as SettingsSearchItem, SettingsTarget } from '$lib/settings/types';
 import { terminals } from '$lib/stores/terminals.svelte';
 import { terminalAccess } from '$lib/terminal/gating';
 import { focusTrap } from '$lib/components/ui/focus-trap';

 interface Props {
  visible: boolean;
  sessions: Session[];
  currentProjectId?: string;
  onClose: () => void;
  onSelectSession: (session: Session) => void;
  onSelectAgent: (id: string) => void;
  onOpenFeature?: (view: ViewType, itemId?: string) => void;
  onNewChat: () => void;
  onOpenSettings: () => void;
  /** Open Settings at one setting's row (a Settings search hit). */
  onOpenSetting?: (target: SettingsTarget) => void;
  onImportSession?: () => void;
  onManageTags?: () => void;
  /** Open "Message all active chats". */
  onMessageAllActive?: () => void;
 }
 let { visible, currentProjectId, onClose, onSelectSession, onSelectAgent, onOpenFeature,
  onNewChat, onOpenSettings, onOpenSetting, onImportSession, onManageTags, onMessageAllActive }: Props = $props();
 let query = $state('');
 let selectedIndex = $state(0);
 let input = $state<HTMLInputElement>();
 let list = $state<HTMLDivElement>();
 let results = $state<SearchGroup[]>([]);
 let failures = $state<string[]>([]);
 let searching = $state(false);
 let loadingMore = $state(false);
 let sources = $state.raw(createSearchSources());
 // The Settings page's own index, built once per opening (some rows come from
 // live lists). Loaded on first use so the registry stays out of the startup bundle.
 let settingsIndex = $state.raw<SettingsSearchItem[]>([]);
 let settingsQuery = $state.raw<SettingsQuery | null>(null);
 const trimmed = $derived(query.trim());
 const actions = $derived<SearchItem[]>([
  { id: 'new', label: 'New conversation', action: onNewChat },
  { id: 'settings', label: 'Open settings', action: onOpenSettings },
  ...(onMessageAllActive ? [{ id: 'message-all', label: 'Message all active chats', action: onMessageAllActive }] : []),
  ...(onImportSession ? [{ id: 'import', label: 'Import session', action: onImportSession }] : []),
  ...(onManageTags ? [{ id: 'tags', label: 'Manage session tags', action: onManageTags }] : [])
 ]);
 // The worker's terminal probe is the only gate for the Terminal page.
 const pages = $derived(terminalAccess(terminals.capability).kind === 'ready' ? [...searchPages, terminalPage] : searchPages);
 // Local groups come first: they are instant, so slower sources arriving
 // later add rows below instead of moving the one Enter would open, or
 // anything else on screen (#1600).
 const settingsItems = $derived(onOpenSetting && settingsQuery ? settingsResults(trimmed, settingsIndex, settingsQuery, onOpenSetting) : []);
 // A row opening the same place under the same name as one above it (the
 // Hooks page and Settings > Hooks) is shown once, where it first appears.
 const groups = $derived<SearchGroup[]>(mergeSameTargets([
  { id: 'settings', label: 'Settings', items: settingsItems },
  ...(trimmed && onOpenFeature ? [{ id: 'pages', label: 'App pages', items: pages.filter(item => matches(item, trimmed)) }] : []),
  { id: 'actions', label: 'Quick actions', items: actions.filter(item => !trimmed || matches(item, trimmed)) },
  ...results
 ]).filter(group => group.items.length || group.hasMore));
 const items = $derived(groups.flatMap(group => group.items));

 $effect(() => {
  if (!visible) return;
  // Untracked: the probe's answer must not reset the query.
  untrack(() => void terminals.ensureCapability());
  sources = createSearchSources(currentProjectId);
  if (onOpenSetting) {
   void import('$lib/settings/search').then(module => {
    settingsIndex = module.buildIndex();
    settingsQuery = module.query;
   }).catch(() => { settingsIndex = []; });
  }
  query = '';
  selectedIndex = 0;
  tick().then(() => input?.focus());
 });

 $effect(() => {
  const text = trimmed;
  const open = visible;
  // Cleanup invalidates requests immediately, including the debounce window,
  // clearing the query and closing the palette.
  let cancelled = false;
  results = [];
  failures = [];
  selectedIndex = 0;
  searching = open && !!text;
  if (!open || !text) return;
  const currentSources = sources;
  const timer = setTimeout(async () => {
   const settled = await Promise.allSettled(currentSources.map(source => source.load(text)));
   if (cancelled) return;
   results = settled.flatMap((result, index) => result.status === 'fulfilled'
    ? [{ id: currentSources[index].id, label: currentSources[index].label, items: result.value, total: currentSources[index].total, hasMore: currentSources[index].hasMore, nextOffset: currentSources[index].nextOffset }] : []);
   failures = settled.flatMap((result, index) => result.status === 'rejected' ? [currentSources[index].label] : []);
   searching = false;
  }, 250);
  return () => { cancelled = true; clearTimeout(timer); for (const source of currentSources) source.cancel?.(); };
 });

 async function moreChats(group: SearchGroup) {
  if (loadingMore || !group.hasMore || group.nextOffset === undefined) return;
  const text = trimmed;
  const currentSources = sources;
  const source = currentSources.find(source => source.id === group.id);
  if (!source) return;
  loadingMore = true;
  try {
   const more = await source.load(text, group.nextOffset);
   if (!visible || trimmed !== text || sources !== currentSources) return;
   const seen = new Set(group.items.map(item => item.id));
   const added = more.filter(item => !seen.has(item.id) && !!seen.add(item.id));
   results = results.map(row => row.id !== group.id ? row : {
    ...row, items: [...row.items, ...added],
    total: source.total, hasMore: added.length > 0 && source.hasMore && (source.nextOffset ?? 0) > group.nextOffset!, nextOffset: source.nextOffset
   });
  } catch {
   if (visible && trimmed === text && sources === currentSources) failures = [...new Set([...failures, 'More chats'])];
  } finally { loadingMore = false; }
 }

 function select(item: SearchItem) {
  if (item.session) onSelectSession(item.session);
  else if (item.action) item.action();
  else if (item.view === 'profile' && item.itemId) onSelectAgent(item.itemId);
  else if (item.view) onOpenFeature?.(item.view, item.itemId);
  onClose();
 }
 async function handleKeyDown(event: KeyboardEvent) {
  if (!visible) return;
  if (event.key === 'Escape') { event.preventDefault(); onClose(); }
  else if (event.key === 'Enter') {
   // A Tab-focused result button opens itself; only Enter from the search
   // field (or the dialog) opens the arrow-key selection.
   if (event.target instanceof Element && event.target.closest('button')) return;
   event.preventDefault(); if (items[selectedIndex]) select(items[selectedIndex]);
  }
  else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
   event.preventDefault();
   if (!items.length) return;
   selectedIndex = (selectedIndex + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
   await tick();
   list?.querySelector(`[data-index="${selectedIndex}"]`)?.scrollIntoView({ block: 'nearest' });
  }
 }
 function indexOf(groupIndex: number, index: number) {
  return groups.slice(0, groupIndex).reduce((count, group) => count + group.items.length, index);
 }
</script>

<svelte:window onkeydown={handleKeyDown} />
{#if visible}
 <div class="ui-overlay ui-surface spotlight-overlay" role="dialog" aria-modal="true" aria-label="Search everything" tabindex="-1" use:focusTrap={{ initial: 'input' }}>
  <button class="ui-scrim" onclick={onClose} tabindex="-1" aria-label="Close search"></button>
  <div class="ui-dialog">
   <div class="spotlight-search flex items-center gap-3 px-4 py-3 border-b border-border">
    <Search size={20} class="text-muted-foreground shrink-0" />
    <input bind:this={input} bind:value={query} aria-label="Search everything" placeholder="Search everything" class="min-w-0 flex-1 bg-transparent text-foreground placeholder-muted-foreground focus:outline-hidden text-base" />
    <kbd class="text-xs text-muted-foreground">esc</kbd>
   </div>
   <div bind:this={list} class="spotlight-results max-h-[65vh] overflow-y-auto" aria-busy={searching}>
    {#if !trimmed}<p class="px-4 py-3 text-sm text-muted-foreground">Find settings, session messages, agents, MCP servers, plugins, notes and docs.</p>{/if}
    {#each groups as group, groupIndex (group.id)}
     <section aria-label={group.label}>
      <h3 class="px-4 py-2 text-xs font-medium text-muted-foreground border-t border-border">{group.label} <span class="opacity-60">{group.total ?? group.items.length}{group.hasMore ? '+' : ''}</span></h3>
      {#each group.items as item, index (item.id)}
       {@const globalIndex = indexOf(groupIndex, index)}
       <button type="button" data-index={globalIndex} class="spotlight-item w-full px-4 py-2.5 flex items-start gap-3 text-left transition-colors {selectedIndex === globalIndex ? 'selected' : ''}" onmouseenter={() => selectedIndex = globalIndex} onclick={() => select(item)}>
        {#if group.id === 'settings'}<SlidersHorizontal size={16} class="mt-1 text-muted-foreground shrink-0" />{:else}<Search size={16} class="mt-1 text-muted-foreground shrink-0" />{/if}
        <span class="flex-1 min-w-0">
         <span class="block text-sm text-foreground truncate">{item.label}</span>
         {#if item.description}<span class="block text-xs text-muted-foreground line-clamp-2 mt-0.5">{item.description}</span>{/if}
        </span>
        <ArrowUpRight size={14} class="mt-1 text-muted-foreground shrink-0" />
       </button>
      {/each}
      {#if group.hasMore}
       <button type="button" class="spotlight-item w-full px-4 py-2.5 text-left text-sm text-muted-foreground" disabled={loadingMore} onclick={() => moreChats(group)}>{loadingMore ? 'Loading chats…' : 'More chat results'}</button>
      {/if}
     </section>
    {/each}
    <!-- Below the rows, so the results replacing it move nothing above (#1600). -->
    {#if searching}<p role="status" class="px-4 py-3 text-sm text-muted-foreground">Searching…</p>{/if}
    {#if trimmed && !searching && !items.length && !failures.length}<p class="px-4 py-8 text-center text-muted-foreground">No results found.</p>{/if}
    {#if failures.length}<p role="status" class="px-4 py-3 text-sm text-muted-foreground">Could not search: {failures.join(', ')}. Try again.</p>{/if}
   </div>
   <div class="px-4 py-2 border-t border-border text-xs text-muted-foreground">↑ ↓ navigate · Enter open · Esc close</div>
  </div>
 </div>
{/if}

<style>
 .spotlight-search:focus-within { outline: 2px solid var(--ring); outline-offset: -2px; }
 .spotlight-search input, .spotlight-search input:focus, .spotlight-search input:focus-visible { border: 0; outline: none; box-shadow: none; }
 .spotlight-overlay { align-items: start; padding-top: 10dvh; }
 /* The phone sheet is bottom-anchored, so a sheet that grew with its results
    moved its top edge (and the search field) each time a search answered
    (#1600). A fixed height keeps it still; the results scroll inside. */
 @media (max-width: 600px) {
  .spotlight-overlay { padding: 0; align-items: end; }
  .spotlight-overlay .ui-dialog { height: 85dvh; }
  .spotlight-results { flex: 1 1 auto; min-height: 0; max-height: none; }
  .spotlight-item { min-height: 44px; }
 }
  .spotlight-item:hover {
    background: var(--hover-overlay);
  }

  .spotlight-item.selected {
    background: var(--row-selected);
  }

  .spotlight-item:focus-visible {
    outline: 2px solid var(--ring);
    outline-offset: -2px;
  }
</style>