import { auth } from '$lib/stores/auth.svelte';
import { wsUrl } from '$lib/api/runtime';
import '$lib/stores/theme.svelte';
import '$lib/stores/timezonePreference.svelte';
import '$lib/stores/chatPreferences.svelte';
import '$lib/stores/hotkeyPreferences.svelte';
import '$lib/stores/gitActionPreferences.svelte';
import '$lib/stores/modelFavorites.svelte';
import '$lib/stores/files.svelte';
import '$lib/stores/groups.svelte';
import '$lib/stores/layout.svelte';
import '$lib/stores/expansion-preferences';
import '$lib/stores/install-prompt-preference.svelte';
import '$lib/stores/sessionMode.svelte';
import '$lib/stores/browser-panel.svelte';
import { getOrCreateDeviceId } from '$lib/stores/device-id';
import { bindSessionOwner } from '$lib/stores/session-owner';
import { takeHandedDrafts } from '$lib/stores/session/handed-drafts';
import { promptStash } from '$lib/stores/session/prompt-stash';
import { preferenceSync } from './preferences';
import { RESOURCE_NAMES, resourceSync } from './resource-sync';
import { resetUserEventDedupe } from './user-event-dedupe';
import { handleGlobalUserEvent, activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { awayMode } from '$lib/stores/away-mode.svelte';
import { refreshProjectsOverviewIfUsed } from '$lib/stores/projects-overview';
import { hydrateModelRegistry } from '$lib/constants/models';
import { notify } from '$lib/stores/notifications';
import { feedController } from '$lib/stores/session/v2/feed-controller';
import { lastGetFailed, lastGetStartedAt, startupDedupeEnabled } from '$lib/api/client';
import { reportServerReconnected } from './app-update';

/** The read that answers each resource-sync name, for the first sync_ready. */
const FIRST_SYNC_READS: Record<string, string> = {
 sessions: '/sessions/cursor',
 tags: '/tags',
 projects: '/projects',
 agents: '/agents',
 settings: '/models',
 notifications: '/notifications',
 away_mode: '/away-mode',
 owner_agent: '/owner/agent',
 updates: '/settings/application-updates/workers'
};

/** A hide at least this long refreshes every resource on return, as the
 * server's periodic sync_reconcile would have (app/core/global_events.py). */
export const FULL_RESUME_AFTER_MS = 60_000;

/** Root-layout lifetime, not chat lifetime. Cookie authentication also supports
 * HttpOnly sessions; no token is copied to storage or put into diagnostics. */
export function startLiveSync() {
 let owner: string | null | undefined;
 let socket: WebSocket | null = null;
 let retry: ReturnType<typeof setTimeout> | undefined;
 let heartbeat: ReturnType<typeof setInterval> | undefined;
 let generation = 0, attempts = 0;
 // The server sends sync_ready on every /ws/global connection. Only a LATER one
 // follows a gap in which broadcasts (a clear, a delete) may have been missed;
 // the first one after start or an owner change has nothing to catch up on.
 let syncedBefore = false;
 // When the current owner was bound: reads sent since then were made for it.
 const startedAt = performance.now();
 let boundAt = startedAt;
 // Keep lifecycle/permission delivery live. Catalogue reads wait while the
 // tab is hidden: resourceSync keeps them dirty and refreshes each once on
 // return, and loadSessions coalesces the two list subscribers into one load.
 // The preference snapshot a reconcile asks for waits the same way.
 let preferencesDeferred = false;
 const reconcilePreferences = () => {
  if (document.hidden) preferencesDeferred = true;
  else void preferenceSync.reconnect();
 };
 // When the tab was last hidden (Date.now()). A short hide catches up only
 // on what the socket reported meanwhile; a long one (past a server reconcile
 // period, a page that loaded hidden, or a network drop while hidden)
 // refreshes everything once. Wall clock, not performance.now(): the
 // monotonic clock stops during device sleep on Android, macOS and Linux.
 let hiddenAt: number | null = document.hidden ? -Infinity : null;
 // When the global socket last heard from the server. A socket that went
 // quiet for a reconcile period may be half-open after a sleep, so what it
 // "reported meanwhile" cannot be trusted either.
 let lastSocketMessageAt = Date.now();
 // When the project catalog was last invalidated: a catalog request that
 // started after it (the boot load, at startup) already answers it.
 let projectsInvalidatedAt = 0;
 const invalidate = (names?: string[]) => {
  if (!names || names.includes('projects')) projectsInvalidatedAt = performance.now();
  resourceSync.invalidate(names);
 };
 const unsubscribeResources = [
  resourceSync.subscribe(['sessions', 'tags'], async () => {
   await appData.loadSessions();
   // The open chat handed to or taken from another worker (#1659).
   activeSession.reconcileOwner(appData.current.sessions);
   // The open chat's agent, changed by a send from another worker.
   activeSession.adoptSavedAgent(appData.current.sessions);
   // The open chat's name, changed on another worker.
   activeSession.adoptSavedTitle(appData.current.sessions);
   // Not listed here: its stored project is read again (#1725).
   activeSession.revalidateStoredProject(appData.current.sessions);
   // A project attached elsewhere (another tab, or the worker that runs this
   // chat) turns the open no-project chat into a project session here too.
   activeSession.adoptAttachedProject(appData.current.sessions);
   // An API user's chat, open here from Settings, is not in that list.
   const open = activeSession.current.sessionId;
   if (open && appData.current.apiUserSessions.some(row => row.id === open)) await appData.loadApiUserSessions();
  }),
  resourceSync.subscribe(['projects'], async () => {
   await Promise.all([appData.loadProjectCatalog(projectsInvalidatedAt), appData.loadSessions(), refreshProjectsOverviewIfUsed()]);
   activeSession.applyComposerDefaults();
   activeSession.dropMissingProject();
  }),
  resourceSync.subscribe(['agents'], async () => {
   await appData.loadProfiles();
   activeSession.applyComposerDefaults();
  }),
  resourceSync.subscribe(['settings'], async () => {
   await hydrateModelRegistry();
   activeSession.applyComposerDefaults();
  }),
  resourceSync.subscribe(['notifications'], () => notify.loadHistory()),
  resourceSync.subscribe(['away_mode'], () => awayMode.refreshGlobal())
 ];
 function disconnect(reset: boolean) {
  generation++; if (retry) clearTimeout(retry); if (heartbeat) clearInterval(heartbeat);
  retry = undefined; heartbeat = undefined;
  const old = socket; socket = null; old?.close();
  preferenceSync.stop(reset); resourceSync.clear(); resetUserEventDedupe();
  if (reset) notify.resetLocal();
 }
 function resyncFeedAfterGap() {
  // Cached transcripts that carry a server log epoch are checked on resume (a
  // rewritten log answers with a reset), so only unverifiable ones are dropped.
  feedController.invalidateUnverified();
  const selected = activeSession.current.sessionId;
  if (!selected || !feedController.isFeeding(selected)) return;
  // Resume at the cursor when the server can vouch for it; otherwise the only
  // safe answer to a possibly missed clear is a full reload.
  if (feedController.hasLogEpoch(selected)) feedController.revive(selected);
  else feedController.restart(selected);
 }
 function connect() {
  if (!owner) return;
  const epoch = generation;
  const ws = new WebSocket(wsUrl('/api/v1/ws/global', { device_id: getOrCreateDeviceId() }));
  socket = ws;
  let lastMessage = Date.now();
  lastSocketMessageAt = lastMessage;
  ws.onmessage = event => {
   if (epoch !== generation || socket !== ws) return;
   lastMessage = lastSocketMessageAt = Date.now();
   let data: Record<string, unknown>;
   try { data = JSON.parse(event.data); } catch { return; }
   if (data.type === 'sync_ready') {
    attempts = 0;
    const first = !syncedBefore;
    // A reconnect after a gap: the worker may have restarted on a new build.
    if (syncedBefore) { resyncFeedAfterGap(); reportServerReconnected(); }
    syncedBefore = true;
    if (first && startupDedupeEnabled()) {
     // Nothing to catch up on yet (sync_reconcile repairs a missed change):
     // join the bind's preference snapshot, and refresh only a resource whose
     // read failed or was made for a previous owner. One read for this owner
     // already went out, and one not yet sent goes out after the subscription.
     void preferenceSync.hydrate();
     const stale = RESOURCE_NAMES.filter(name => {
      const read = FIRST_SYNC_READS[name];
      if (!read || lastGetFailed(read)) return true;
      const at = lastGetStartedAt(read);
      return at !== undefined && at < boundAt;
     });
     if (stale.length) invalidate(stale);
     return;
    }
    reconcilePreferences();
    invalidate();
   } else if (data.type === 'sync_reconcile') {
    reconcilePreferences();
    invalidate();
   } else if (data.type === 'vault_changed' && typeof data.session_id === 'string') {
    resourceSync.invalidate([`vault:${data.session_id}`]);
   } else if (data.type === 'preferences_changed' && Array.isArray(data.keys)) {
    for (const key of new Set(data.keys)) if (typeof key === 'string') void preferenceSync.refresh(key);
   } else if (data.type === 'resources_changed' && Array.isArray(data.resources)) {
    const names = data.resources.filter((v): v is string => typeof v === 'string');
    // A peer's question or approval rows changed on this worker: the open
    // chat re-reads its own (the signal names no session).
    if (names.includes('session_prompts')) feedController.resyncPending();
    invalidate(names);
   } else handleGlobalUserEvent(data);
  };
  ws.onopen = () => {
   if (epoch !== generation) return;
   heartbeat = setInterval(() => {
    if (Date.now() - lastMessage > 90000) ws.close();
    else if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'ping' }));
   }, 25000);
  };
  ws.onclose = event => {
   if (epoch !== generation || socket !== ws) return;
   socket = null;
   if (heartbeat) clearInterval(heartbeat);
   if (event.code === 4001 || event.code === 1008) { void auth.checkAuth().catch(() => {}); return; }
   retry = setTimeout(connect, Math.min(30000, 1000 * 2 ** attempts++));
  };
  ws.onerror = () => ws.close();
 }
 const unsubscribeAuth = auth.subscribe(state => {
  if (state.loading) return;
  awayMode.setGlobalAccess(state.status?.authenticated === true && state.status?.is_admin === true);
  const identity = state.status?.preference_identity;
  const next = !state.status?.authenticated ? null : identity
   ? `${identity.user_type}:${identity.user_id}`
   : state.status.is_admin && state.status.username ? `admin:${state.status.username}` : null;
  // The server refuses preference writes from an agent preview (HTTP 403).
  const writable = state.status?.preview_access !== true;
  if (next === owner) { preferenceSync.setWritable(writable); return; }
  let cachedOwner: string | null = null;
  try { cachedOwner = localStorage.getItem('ai-shuffle-preferences-owner'); } catch { /* no cache */ }
  // Retire old editors and restores before resetting adapters can notify them.
  if (bindSessionOwner(owner, next, cachedOwner)) activeSession.resetForAccountChange();
  const newChat = next && takeHandedDrafts(next);
  if (newChat) activeSession.keepNewChat(newChat);
  const previous = owner; disconnect(!!previous); owner = next;
  // Reads sent since the page started already belong to the first owner.
  boundAt = previous === undefined ? startedAt : performance.now();
  // Stashed prompts belong to the account that stashed them.
  promptStash.setOwner(owner);
  syncedBefore = false;
  // Cached transcripts belong to the account that loaded them.
  feedController.invalidate();
  // So is the sidebar list; the first bind keeps the list its boot read started.
  if (previous !== undefined) appData.resetSessionListForAccountChange();
  if (!owner) return;
  preferenceSync.start(!!cachedOwner && cachedOwner !== owner, owner, writable);
  try { localStorage.setItem('ai-shuffle-preferences-owner', owner); } catch { /* no cache */ }
  void preferenceSync.reconnect();
  connect();
 });
 const reconnect = () => { if (owner && (!socket || socket.readyState === WebSocket.CLOSED)) { if (retry) clearTimeout(retry); connect(); } };
 const resume = (full: boolean) => {
  if (!owner || document.visibilityState !== 'visible') return;
  reconnect();
  if (full || preferencesDeferred) { preferencesDeferred = false; void preferenceSync.reconnect(); }
  if (full) invalidate();
 };
 const online = () => {
  // Hidden: resume() would skip it, so the next return catches up in full.
  if (document.hidden) { hiddenAt = -Infinity; return; }
  resume(true);
 };
 const visibility = () => {
  if (document.hidden) { hiddenAt ??= Date.now(); return; }
  const since = hiddenAt;
  hiddenAt = null;
  const now = Date.now();
  resume(since === null || now - since >= FULL_RESUME_AFTER_MS || now - lastSocketMessageAt >= FULL_RESUME_AFTER_MS);
 };
 window.addEventListener('online', online);
 document.addEventListener('visibilitychange', visibility);
 return () => {
  unsubscribeAuth(); unsubscribeResources.forEach(unsubscribe => unsubscribe());
  window.removeEventListener('online', online);
  document.removeEventListener('visibilitychange', visibility);
  disconnect(false);
 };
}
