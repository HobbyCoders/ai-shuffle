<script lang="ts">
	import '$lib/components/ui/surfaces.css';
	import { growFromField, shrinkToField } from '$lib/components/layout/search-motion';
 import '$lib/components/ui/phone-sheet.css';
 import { onDestroy, tick, untrack } from 'svelte';
 import {
  Search, SlidersHorizontal, BarChart3, BookOpen, Bot, Cable, CalendarClock, CircleX, Files, Folder,
  GitPullRequest, Import, Megaphone, Notebook, Puzzle, Settings, SquarePen, SquareTerminal, Tag, Webhook
 } from 'lucide-svelte';
 import type { Session } from '$lib/api/client';
 import type { ViewType } from '$lib/stores/layout.svelte';
 import { createSearchSources, searchPages, terminalPage, matches, mergeSameTargets, settingsResults, type SearchGroup, type SearchItem, type SettingsQuery } from '$lib/api/search';
 import type { SearchItem as SettingsSearchItem, SettingsTarget } from '$lib/settings/types';
 import { terminals } from '$lib/stores/terminals.svelte';
 import { terminalAccess } from '$lib/terminal/gating';
 import { focusTrap } from '$lib/components/ui/focus-trap';
 import { platform } from '$lib/stores/platform.svelte';
 import { needsYou } from '$lib/stores/needs-you.svelte';
 import { projects } from '$lib/stores/app-data.svelte';
 import { activeSession } from '$lib/stores/active-session';
 import { overlayEntry } from '$lib/navigation/app-history.svelte';
 import { chatPlace, chatTitle, recentChats, splitWaiting } from '$lib/components/layout/recent-chats';

 interface Props {
  visible: boolean;
  sessions: Session[];
  currentProjectId?: string;
  onClose: () => void;
  /** A result was picked (not a cancel): whatever search was opened over can close. */
  onPicked?: () => void;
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
 let { visible, currentProjectId, onClose, onPicked, onSelectSession, onSelectAgent, onOpenFeature,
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

 // The phone app's search is a screen of its own: chats first, no keyboard
 // hints, and Android Back closes it onto the drawer it was opened from.
 const phone = $derived(platform.isMobile);
 const RECENT_CHATS = 5;
 const TITLE_MATCHES = 8;
 let openedAt = $state(0);
 /** Only for how much of the placeholder fits. */
 let windowWidth = $state(390);
 /** The chat search answered (or failed) for this text. Until then the phone
  *  shows chats alone, so no row below them moves when the rest arrives. */
 let chatsAnswered = $state(false);
 const entry = untrack(() => platform.isMobile) ? overlayEntry('spotlight', () => { if (visible) onClose(); }) : null;
 $effect(() => {
  if (visible) entry?.opened();
  else entry?.dismissed();
 });
 onDestroy(() => { if (visible) entry?.dismissed(); entry?.release(); });

 // The desktop dialog grows out of the sidebar's field and shrinks back into it.
 let overlay = $state<HTMLElement>();
 let picked = false;
 $effect.pre(() => {
  if (!visible) untrack(() => { if (overlay) shrinkToField(overlay, picked); });
 });

 const chatItem = (session: Session): SearchItem => ({ id: session.id, label: chatTitle(session), session });
 const phoneStart = $derived.by<SearchGroup[]>(() => {
  if (!phone || !visible || trimmed) return [];
  const { waiting, rest } = splitWaiting($recentChats, needsYou.ids, $activeSession.sessionId);
  return [
   { id: 'needs', label: 'Needs you', items: waiting.map(chatItem) },
   { id: 'recent', label: 'Recent chats', items: rest.slice(0, RECENT_CHATS).map(chatItem) }
  ];
 });
 /** Title matches from the list already here, then what the search found. */
 const phoneChats = $derived.by<SearchGroup[]>(() => {
  if (!phone || !trimmed) return [];
  const found = results.find(group => group.id === 'sessions');
  const local = $recentChats.map(chatItem).filter(item => matches({ id: '', label: item.label }, trimmed)).slice(0, TITLE_MATCHES);
  const answered = new Map(found?.items.map(item => [item.id, item]));
  const listed = new Set(local.map(item => item.id));
  return [{ id: 'sessions', label: 'Chats', ...found,
   items: [...local.map(item => ({ ...item, description: answered.get(item.id)?.description })), ...(found?.items ?? []).filter(item => !listed.has(item.id))] }];
 });
 const VIEW_ICONS: Partial<Record<ViewType, typeof Search>> = {
  profile: Bot, mcp: Cable, plugins: Puzzle, hooks: Webhook, automations: CalendarClock, notes: Notebook, docs: BookOpen,
  project: Folder, 'file-browser': Files, prs: GitPullRequest, stats: BarChart3, terminal: SquareTerminal, settings: Settings
 };
 const ACTION_ICONS: Record<string, typeof Search> = { new: SquarePen, settings: Settings, 'message-all': Megaphone, import: Import, tags: Tag };
 const iconOf = (group: SearchGroup, item: SearchItem) =>
  (group.id === 'actions' ? ACTION_ICONS[item.id] : item.view && VIEW_ICONS[item.view]) ?? SlidersHorizontal;
 const actions = $derived<SearchItem[]>([
  { id: 'new', label: 'New chat', action: onNewChat },
  { id: 'settings', label: 'Open settings', action: onOpenSettings },
  ...(onMessageAllActive ? [{ id: 'message-all', label: 'Message all active chats', action: onMessageAllActive }] : []),
  ...(onImportSession ? [{ id: 'import', label: 'Import chat', action: onImportSession }] : []),
  ...(onManageTags ? [{ id: 'tags', label: 'Manage chat tags', action: onManageTags }] : [])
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
  ...phoneStart,
  ...phoneChats,
  ...(phone && trimmed && !chatsAnswered ? [] : [
  { id: 'settings', label: 'Settings', items: settingsItems },
  ...(trimmed && onOpenFeature ? [{ id: 'pages', label: 'App pages', items: pages.filter(item => matches(item, trimmed)) }] : []),
  { id: 'actions', label: 'Quick actions', items: actions.filter(item => !trimmed || matches(item, trimmed)) },
  ...(phone ? results.filter(group => group.id !== 'sessions') : results)
  ])
 ]).filter(group => group.items.length || group.hasMore));
 const items = $derived(groups.flatMap(group => group.items));

 $effect(() => {
  if (!visible) return;
  // Untracked: the probe's answer must not reset the query.
  untrack(() => void terminals.ensureCapability());
  picked = false;
  sources = createSearchSources(currentProjectId);
  if (onOpenSetting) {
   void import('$lib/settings/search').then(module => {
    settingsIndex = module.buildIndex();
    settingsQuery = module.query;
   }).catch(() => { settingsIndex = []; });
  }
  query = '';
  openedAt = Date.now();
  selectedIndex = phone ? -1 : 0;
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
  chatsAnswered = false;
  // Nothing is preselected on a phone: a tap opens a row, not Enter.
  selectedIndex = phone ? -1 : 0;
  searching = open && !!text;
  if (!open || !text) return;
  const currentSources = sources;
  const timer = setTimeout(async () => {
   const loads = currentSources.map(source => source.load(text));
   if (phone) {
    const chats = currentSources.findIndex(source => source.id === 'sessions');
    void loads[chats].then(items => {
     const { id, label, total, hasMore, nextOffset } = currentSources[chats];
     if (!cancelled) results = [{ id, label, items, total, hasMore, nextOffset }];
    }, () => {}).finally(() => { if (!cancelled) chatsAnswered = true; });
   }
   const settled = await Promise.allSettled(loads);
   if (cancelled) return;
   // The phone's chats are up already, maybe with a further page added.
   const shown = phone ? results.find(group => group.id === 'sessions') : undefined;
   results = settled.flatMap((result, index) => result.status === 'fulfilled'
    ? [shown?.id === currentSources[index].id ? shown : { id: currentSources[index].id, label: currentSources[index].label, items: result.value, total: currentSources[index].total, hasMore: currentSources[index].hasMore, nextOffset: currentSources[index].nextOffset }] : []);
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
  // Off the history first, so what the pick opens is stacked on the page below.
  entry?.dismissed();
  picked = true;
  onPicked?.();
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
   // On the phone Enter puts the keyboard away, to read the results.
   else if (phone) input?.blur();
  }
  else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
   event.preventDefault();
   if (!items.length) return;
   if (selectedIndex < 0 && event.key === 'ArrowUp') selectedIndex = 0;
   selectedIndex = (selectedIndex + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
   await tick();
   list?.querySelector(`[data-index="${selectedIndex}"]`)?.scrollIntoView({ block: 'nearest' });
  }
 }
 function indexOf(groupIndex: number, index: number) {
  return groups.slice(0, groupIndex).reduce((count, group) => count + group.items.length, index);
 }
</script>

<svelte:window onkeydown={handleKeyDown} bind:innerWidth={windowWidth} />
{#if visible && phone}
 <div class="search-screen ui-surface" role="dialog" aria-modal="true" aria-label="Search everything" tabindex="-1" data-no-drawer-swipe use:focusTrap={{ initial: 'input' }}>
  <div class="search-bar">
   <div class="search-field">
    <Search size={18} strokeWidth={1.8} aria-hidden="true" />
    <input bind:this={input} bind:value={query} aria-label="Search everything" placeholder={windowWidth < 360 ? 'Search chats, settings…' : 'Search chats, settings, notes…'} enterkeyhint="search" autocomplete="off" autocapitalize="off" spellcheck="false" />
    {#if query}
     <button type="button" class="search-clear" aria-label="Clear search" onclick={() => { query = ''; input?.focus(); }}><CircleX size={18} strokeWidth={1.8} aria-hidden="true" /></button>
    {/if}
   </div>
   <button type="button" class="search-cancel" onclick={onClose}>Cancel</button>
  </div>
  <div bind:this={list} class="search-list" aria-busy={searching}>
   {#each groups as group, groupIndex (group.id)}
    <section aria-label={group.label}>
     <h3 class="phone-sheet-label">{group.label}</h3>
     <div class="phone-sheet-group">
      {#each group.items as item, index (item.id)}
       {@const globalIndex = indexOf(groupIndex, index)}
       {@const Icon = item.session ? null : iconOf(group, item)}
       <button type="button" data-index={globalIndex} class="phone-sheet-row" class:selected={selectedIndex === globalIndex} onclick={() => select(item)}>
        {#if Icon}<Icon size={18} strokeWidth={1.8} aria-hidden="true" />{/if}
        <span class="grow">
         <span class="search-title">{item.label}</span>
         {#if item.session}
          <small class="chat-place">{#if needsYou.ids.includes(item.id)}<span class="chat-waits" class:failed={needsYou.failed.includes(item.id)}>{needsYou.failed.includes(item.id) ? 'Failed' : 'Needs you'}</span>{' · '}{/if}{chatPlace(item.session, $projects, openedAt)}</small>
         {/if}
         {#if item.description}<small class="search-snippet">{item.description}</small>{/if}
        </span>
       </button>
      {/each}
      {#if group.hasMore}
       <button type="button" class="phone-sheet-row search-more" disabled={loadingMore} onclick={() => moreChats(group)}>{loadingMore ? 'Loading chats…' : 'More chat results'}</button>
      {/if}
     </div>
    </section>
   {/each}
   {#if searching}<p role="status" class="search-note">Searching…</p>{/if}
   {#if trimmed && !searching && !items.length}<p class="search-note">No results found.</p>{/if}
   {#if failures.length}<p role="status" class="search-note">Could not search: {failures.join(', ')}. Try again.</p>{/if}
  </div>
 </div>
{:else if visible}
 <div class="ui-overlay ui-surface spotlight-overlay" role="dialog" aria-modal="true" aria-label="Search everything" tabindex="-1" bind:this={overlay} use:growFromField use:focusTrap={{ initial: 'input' }}>
  <button class="ui-scrim" onclick={onClose} tabindex="-1" aria-label="Close search"></button>
  <div class="ui-dialog">
   <div class="spotlight-search flex items-center gap-3 px-5 py-4">
    <Search size={20} class="text-muted-foreground shrink-0" />
    <input bind:this={input} bind:value={query} aria-label="Search everything" placeholder="Search everything" class="min-w-0 flex-1 bg-transparent text-foreground placeholder-muted-foreground focus:outline-hidden" />
    <kbd class="text-xs text-muted-foreground">esc</kbd>
   </div>
   <div bind:this={list} class="spotlight-results max-h-[65vh] overflow-y-auto" aria-busy={searching}>
    {#if !trimmed}<p class="px-5 pb-3 text-sm text-muted-foreground">Find settings, chats, agents, MCP servers, plugins, notes and docs.</p>{/if}
    {#each groups as group, groupIndex (group.id)}
     <section aria-label={group.label}>
      <h3 class="px-5 pt-3 pb-1 text-xs font-medium text-muted-foreground">{group.label} <span class="opacity-60">{group.total ?? group.items.length}{group.hasMore ? '+' : ''}</span></h3>
      {#each group.items as item, index (item.id)}
       {@const globalIndex = indexOf(groupIndex, index)}
       {@const Icon = item.session ? null : iconOf(group, item)}
       <button type="button" data-index={globalIndex} class="spotlight-item px-3 py-2.5 flex items-start gap-3 text-left transition-colors {selectedIndex === globalIndex ? 'selected' : ''}" onmouseenter={() => selectedIndex = globalIndex} onclick={() => select(item)}>
        <span class="mt-0.5 w-4 shrink-0 text-muted-foreground">{#if Icon}<Icon size={16} />{/if}</span>
        <span class="flex-1 min-w-0">
         <span class="block text-sm text-foreground truncate">{item.label}</span>
         {#if item.description}<span class="block text-xs text-muted-foreground line-clamp-2 mt-0.5">{item.description}</span>{/if}
        </span>
       </button>
      {/each}
      {#if group.hasMore}
       <button type="button" class="spotlight-item px-3 py-2.5 text-left text-sm text-muted-foreground" disabled={loadingMore} onclick={() => moreChats(group)}>{loadingMore ? 'Loading chats…' : 'More chat results'}</button>
      {/if}
     </section>
    {/each}
    <!-- Below the rows, so the results replacing it move nothing above (#1600). -->
    {#if searching}<p role="status" class="px-4 py-3 text-sm text-muted-foreground">Searching…</p>{/if}
    {#if trimmed && !searching && !items.length && !failures.length}<p class="px-4 py-8 text-center text-muted-foreground">No results found.</p>{/if}
    {#if failures.length}<p role="status" class="px-4 py-3 text-sm text-muted-foreground">Could not search: {failures.join(', ')}. Try again.</p>{/if}
   </div>
   <div class="px-5 pt-2 pb-3 text-xs text-muted-foreground">↑ ↓ to move, Enter to open</div>
  </div>
 </div>
{/if}

<style>
 .spotlight-search input { font-size: 1.1875rem; letter-spacing: -0.01em; }
 .spotlight-item { width: calc(100% - 16px); margin: 0 8px; border-radius: var(--radius); }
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