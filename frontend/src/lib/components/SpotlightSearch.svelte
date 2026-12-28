<script lang="ts">
 /**
  * Search over everything. On the desktop it takes the side panel in place of the
  * chats (stores/view-panel), so the card keeps what is open; on the phone it is
  * a screen of its own. Both start with the chats that wait and the recent ones.
  */
 import '$lib/components/ui/phone-sheet.css';
 import { onDestroy, tick, untrack } from 'svelte';
 import {
  Search, SlidersHorizontal, BarChart3, BookOpen, Bot, Cable, CalendarClock, CircleX, Files, Folder,
  GitPullRequest, Import, Megaphone, Notebook, Puzzle, Settings, SquarePen, SquareTerminal, Tag, Webhook, X
 } from 'lucide-svelte';
 import type { Session } from '$lib/api/client';
 import type { ViewType } from '$lib/stores/layout.svelte';
 import { createSearchSources, searchPages, terminalPage, matches, mergeSameTargets, settingsResults, type SearchGroup, type SearchItem, type SettingsQuery } from '$lib/api/search';
 import type { SearchItem as SettingsSearchItem, SettingsTarget } from '$lib/settings/types';
 import { terminals } from '$lib/stores/terminals.svelte';
 import { terminalAccess } from '$lib/terminal/gating';
 import StateLine from '$lib/components/ui/StateLine.svelte';
 import { focusTrap } from '$lib/components/ui/focus-trap';
 import { platform } from '$lib/stores/platform.svelte';
 import { sidePanel } from '$lib/stores/view-panel.svelte';
 import { streamingSessions } from '$lib/stores/streaming-sessions';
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

 // The phone app's search is a screen of its own: Android Back closes it onto
 // the drawer it was opened from.
 const phone = $derived(platform.isMobile);
 const RECENT_CHATS = 5;
 const TITLE_MATCHES = 8;
 let openedAt = $state(0);
 /** Only for how much of the placeholder fits. */
 let windowWidth = $state(390);
 /** The chat search answered (or failed) for this text. Until then the chats
  *  stand alone, so no row below them moves when the rest arrives. */
 let chatsAnswered = $state(false);
 const entry = untrack(() => platform.isMobile) ? overlayEntry('spotlight', () => { if (visible) onClose(); }) : null;
 $effect(() => {
  if (visible) entry?.opened();
  else entry?.dismissed();
 });
 onDestroy(() => { if (visible) entry?.dismissed(); entry?.release(); });

 // In the side panel: it says so, and hands the caret back where it was.
 let desk = $state<HTMLElement>();
 let from: HTMLElement | null = null;
 $effect.pre(() => {
  const open = visible && !phone;
  untrack(() => {
   if (open) from = document.activeElement as HTMLElement | null;
   sidePanel.searching = open;
   sidePanel.closeSearch = open ? cancel : null;
  });
 });
 onDestroy(() => { sidePanel.searching = false; sidePanel.closeSearch = null; });
 /** Closed without a pick. */
 function cancel() {
  const held = desk?.contains(document.activeElement);
  onClose();
  if (held) void tick().then(() => { if (from?.isConnected) from.focus({ preventScroll: true }); });
 }
 function into(node: HTMLElement, host: HTMLElement | null) {
  const place = (to: HTMLElement | null) => { if (to && node.parentElement !== to) { to.append(node); input?.focus(); } };
  place(host);
  return { update: place, destroy: () => node.remove() };
 }

 const chatItem = (session: Session): SearchItem => ({ id: session.id, label: chatTitle(session), session });
 const startGroups = $derived.by<SearchGroup[]>(() => {
  if (!visible || trimmed) return [];
  const { waiting, rest } = splitWaiting($recentChats, needsYou.ids, $activeSession.sessionId);
  return [
   { id: 'needs', label: 'Needs you', items: waiting.map(chatItem) },
   { id: 'recent', label: 'Recent chats', items: rest.slice(0, RECENT_CHATS).map(chatItem) }
  ];
 });
 /** Title matches from the list already here, then what the search found. */
 const chatMatches = $derived.by<SearchGroup[]>(() => {
  if (!trimmed) return [];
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
 // The chats come first, from the list already here, and the rest waits for the
 // chat search: slower sources add rows below instead of moving the one Enter
 // would open, or anything else on screen (#1600).
 const settingsItems = $derived(onOpenSetting && settingsQuery ? settingsResults(trimmed, settingsIndex, settingsQuery, onOpenSetting) : []);
 // A row opening the same place under the same name as one above it (the
 // Hooks page and Settings > Hooks) is shown once, where it first appears.
 const groups = $derived<SearchGroup[]>(mergeSameTargets([
  ...startGroups,
  ...chatMatches,
  ...(trimmed && !chatsAnswered ? [] : [
  { id: 'settings', label: 'Settings', items: settingsItems },
  ...(trimmed && onOpenFeature ? [{ id: 'pages', label: 'App pages', items: pages.filter(item => matches(item, trimmed)) }] : []),
  { id: 'actions', label: 'Quick actions', items: actions.filter(item => !trimmed || matches(item, trimmed)) },
  ...results.filter(group => group.id !== 'sessions')
  ])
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
   const chats = currentSources.findIndex(source => source.id === 'sessions');
   void loads[chats].then(items => {
    const { id, label, total, hasMore, nextOffset } = currentSources[chats];
    if (!cancelled) results = [{ id, label, items, total, hasMore, nextOffset }];
   }, () => {}).finally(() => { if (!cancelled) chatsAnswered = true; });
   const settled = await Promise.allSettled(loads);
   if (cancelled) return;
   // The chats are up already, maybe with a further page added.
   const shown = results.find(group => group.id === 'sessions');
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
  onPicked?.();
  if (item.session) onSelectSession(item.session);
  else if (item.action) item.action();
  else if (item.view === 'profile' && item.itemId) onSelectAgent(item.itemId);
  else if (item.view) onOpenFeature?.(item.view, item.itemId);
  onClose();
 }
 async function handleKeyDown(event: KeyboardEvent) {
  if (!visible) return;
  // Beside the open chat it owns only the keys pressed in it.
  if (!phone && !(event.target instanceof Node && desk?.contains(event.target))) return;
  if (event.key === 'Escape') { event.preventDefault(); if (phone) onClose(); else cancel(); }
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
 <section class="desk-search" role="search" aria-label="Search everything" bind:this={desk} use:into={sidePanel.search}>
  <div class="find">
   <input bind:this={input} bind:value={query} aria-label="Search everything" placeholder="Search" autocomplete="off" spellcheck="false" />
   {#if query}<button type="button" class="clear" aria-label="Clear search" title="Clear" onclick={() => { query = ''; input?.focus(); }}><X size={18} strokeWidth={1.8} aria-hidden="true" /></button>{/if}
  </div>
  <div bind:this={list} class="found" aria-busy={searching}>
   {#each groups as group, groupIndex (group.id)}
    <section aria-label={group.label}>
     <h3>{group.label}{#if trimmed && group.id === 'sessions' && chatsAnswered}{' '}<span>{group.total ?? group.items.length}{group.hasMore ? '+' : ''}</span>{/if}</h3>
     {#each group.items as item, index (item.id)}
      {@const globalIndex = indexOf(groupIndex, index)}
      {@const Icon = item.session ? null : iconOf(group, item)}
      {@const waits = needsYou.ids.includes(item.id)}
      {@const failed = needsYou.failed.includes(item.id)}
      <button type="button" data-index={globalIndex} class="hit" class:selected={selectedIndex === globalIndex} onmousemove={() => selectedIndex = globalIndex} onclick={() => select(item)}>
       <span class="mark" aria-hidden="true">{#if Icon}<Icon size={18} strokeWidth={1.7} />{:else}<StateLine state={failed ? 'failed' : waits ? 'needs' : $streamingSessions.has(item.id) ? 'working' : 'done'} />{/if}</span>
       <span class="words">
        <span class="name">{item.label}</span>
        {#if item.session}<span class="sub">{#if waits}<b class:failed>{failed ? 'Failed' : 'Needs you'}</b>{', '}{/if}{chatPlace(item.session, $projects, openedAt)}</span>{/if}
        {#if item.description}<span class="sub snippet">{item.description}</span>{/if}
       </span>
      </button>
     {/each}
     {#if group.hasMore}
      <button type="button" class="hit more" disabled={loadingMore} onclick={() => moreChats(group)}><span class="mark"></span>{loadingMore ? 'Loading chats…' : 'More chat results'}</button>
     {/if}
    </section>
   {/each}
   <!-- Below the rows, so the results replacing it move nothing above (#1600). -->
   {#if searching}<p role="status">Searching…</p>{/if}
   {#if trimmed && !searching && !items.length && !failures.length}<p>No results found.</p>{/if}
   {#if failures.length}<p role="status">Could not search: {failures.join(', ')}. Try again.</p>{/if}
  </div>
 </section>
{/if}

<style>
 /* Set like the chats it stands in for: the field is the headline, the results are its rows. */
 .desk-search { display: flex; flex-direction: column; height: 100%; color: var(--foreground); }
 .find { display: flex; flex: none; align-items: center; gap: 4px; margin: 20px 0 8px; padding: 0 12px 0 24px; }
 .find input, .find input:focus, .find input:focus-visible { flex: 1; min-width: 0; height: 40px; padding: 0; border: 0; outline: none; background: none; box-shadow: none; color: inherit; font: inherit; font-size: 28px; font-weight: 600; letter-spacing: -0.03em; }
 .find input::placeholder { color: color-mix(in oklab, var(--muted-foreground) 70%, transparent); opacity: 1; }
 button { border: 0; background: none; color: inherit; font: inherit; cursor: pointer; }
 .clear { display: grid; flex: none; place-items: center; width: 36px; height: 36px; padding: 0; border-radius: 50%; color: var(--muted-foreground); }
 .clear:hover { background: var(--row-hover); color: var(--foreground); }
 /* Clear of the bar at the foot (Sidebar .dock), under which the rows fade out. */
 .found { flex: 1; min-height: 0; overflow-y: auto; padding: 0 12px 92px; scroll-padding: 8px 0 88px; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
 h3 { display: flex; gap: 6px; margin: 0; padding: 14px 12px 6px; font-size: 13px; font-weight: 500; line-height: 18px; color: var(--muted-foreground); }
 h3 span { opacity: 0.7; font-variant-numeric: tabular-nums; }
 .hit { display: flex; align-items: flex-start; gap: 12px; width: 100%; padding: 8px 12px; border-radius: 12px; text-align: left; }
 .hit.selected { background: var(--row-selected); }
 .hit:focus-visible, .clear:focus-visible { outline: 2px solid var(--ring); outline-offset: -2px; }
 .mark { display: grid; flex: none; place-items: center; width: 26px; height: 20px; color: var(--muted-foreground); }
 .words { display: flex; flex: 1; flex-direction: column; min-width: 0; }
 .name { overflow: hidden; font-size: 15px; font-weight: 500; line-height: 20px; text-overflow: ellipsis; white-space: nowrap; }
 .sub { overflow: hidden; font-size: 13px; line-height: 18px; color: var(--muted-foreground); text-overflow: ellipsis; white-space: nowrap; }
 .sub b { font-weight: 600; color: var(--warning); }
 .sub b.failed { color: var(--destructive); }
 .snippet { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2; white-space: normal; }
 .more { align-items: center; font-size: 14px; color: var(--muted-foreground); }
 .more:hover { color: var(--foreground); }
 .found p { margin: 0; padding: 12px; font-size: 14px; color: var(--muted-foreground); }
</style>
