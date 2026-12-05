import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
const m = vi.hoisted(() => ({ bindings:new Set<string>(),listener: undefined as undefined | ((s: any)=>void), start:vi.fn(),setWritable:vi.fn(),stop:vi.fn(),reconnect:vi.fn(),hydrate:vi.fn(),refresh:vi.fn(),invalidate:vi.fn(),clear:vi.fn(),handle:vi.fn(),unsubscribe:vi.fn(),check:vi.fn().mockResolvedValue(undefined),loadProjects:vi.fn(),loadClusterProjects:vi.fn(),loadProjectCatalog:vi.fn(),loadSessions:vi.fn(),
 feed:{invalidate:vi.fn(),invalidateUnverified:vi.fn(),isFeeding:vi.fn(()=>false),hasLogEpoch:vi.fn(()=>false),restart:vi.fn(),revive:vi.fn(),resyncPending:vi.fn()} }));
vi.mock('$lib/stores/auth.svelte',()=>({auth:{current:{status:{preview_access:false}},subscribe:(fn:(s:any)=>void)=>{m.listener=fn;return m.unsubscribe;},checkAuth:m.check}}));
vi.mock('./preferences',()=>({preferenceSync:{start:m.start,setWritable:m.setWritable,stop:m.stop,reconnect:m.reconnect,hydrate:m.hydrate,refresh:m.refresh,register:(key:string)=>m.bindings.add(key),registerPrefix:vi.fn()}}));
vi.mock('./resource-sync', async (importOriginal) => {
 const actual = await importOriginal<typeof import('./resource-sync')>();
 const sync = new actual.ResourceSync();
 m.invalidate.mockImplementation(sync.invalidate.bind(sync));
 m.clear.mockImplementation(sync.clear.bind(sync));
 return { ...actual, resourceSync: { subscribe: vi.fn(sync.subscribe.bind(sync)), invalidate: m.invalidate, clear: m.clear } };
});
vi.mock('$lib/stores/active-session',()=>({handleGlobalUserEvent:m.handle,activeSession:{current:{sessionId:null},applyComposerDefaults:vi.fn(),dropMissingProject:vi.fn(),adoptAttachedProject:vi.fn(),reconcileOwner:vi.fn(),revalidateStoredProject:vi.fn(),resetForAccountChange:vi.fn()}}));
vi.mock('$lib/stores/app-data.svelte',()=>({appData:{current:{sessions:[]},loadProfiles:vi.fn().mockResolvedValue(undefined),loadProjects:m.loadProjects,loadClusterProjects:m.loadClusterProjects,loadProjectCatalog:m.loadProjectCatalog,loadSessions:m.loadSessions}}));
vi.mock('$lib/stores/notifications',()=>({notify:{resetLocal:vi.fn()}}));
vi.mock('$lib/constants/models',()=>({hydrateModelRegistry:vi.fn().mockResolvedValue(true)}));
vi.mock('$lib/stores/session/v2/feed-controller',()=>({feedController:m.feed}));
vi.mock('$lib/stores/theme.svelte',()=>({}));
vi.mock('$lib/stores/timezonePreference.svelte',()=>({}));
vi.mock('$lib/stores/chatPreferences.svelte',()=>({}));
vi.mock('$lib/stores/hotkeyPreferences.svelte',()=>({}));
vi.mock('$lib/stores/gitActionPreferences.svelte',()=>({}));
vi.mock('$lib/stores/modelFavorites.svelte',()=>({}));
vi.mock('$lib/stores/files.svelte',()=>({}));
vi.mock('$lib/stores/groups.svelte',()=>({}));
vi.mock('$lib/stores/layout.svelte',()=>({}));
vi.mock('$lib/stores/sidebar-prefs.svelte',()=>({}));
vi.mock('$lib/stores/sessionMode.svelte',()=>({}));
vi.mock('$lib/stores/browser-panel.svelte',()=>({}));
const access = vi.hoisted(() => ({get: vi.fn()}));
vi.mock('$lib/api/client', async (importOriginal) => {
 const actual = await importOriginal<typeof import('$lib/api/client')>();
 // VaultPanel reads the session row through /live metadata (getSessionOwnerMeta).
 const getShared = async (url: string) => {
  const row = await access.get(url);
  return url.includes('/live?') ? {session_meta: {is_remote: false, device_name: null, ...row}} : row;
 };
 return {...actual, api: {...actual.api, get: access.get, getShared}};
});
import { render, screen, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import VaultPanel from '$lib/components/chat/VaultPanel.svelte';
import { startLiveSync } from './live-sync';
import { resourceSync } from './resource-sync';
import { hydrateModelRegistry } from '$lib/constants/models';
import { activeSession } from '$lib/stores/active-session';
import { appData } from '$lib/stores/app-data.svelte';
import { TAB_ACTIVE_SESSION_KEY } from '$lib/stores/device-id';
import { TAB_SESSION_OWNER_KEY } from '$lib/stores/session-owner';
import { readDraft, writeDraft } from '$lib/stores/session/draft-persistence';
class Socket {
 static OPEN=1;static CLOSED=3;static all:Socket[]=[];readyState=0;
 onopen?:()=>void;onmessage?:(event:{data:string})=>void;onclose?:(event:{code:number})=>void;onerror?:()=>void;
 constructor(public url:string){Socket.all.push(this);}
 send=vi.fn();close=vi.fn(()=>{this.readyState=3;this.onclose?.({code:1000});});
 emit(data:unknown){this.onmessage?.({data:JSON.stringify(data)});}
}
let stop:()=>void;
function account(username:string|null) {m.listener?.({loading:false,status:{authenticated:!!username,username,preference_identity:username ? {user_type:'admin',user_id:username} : null}});}
beforeEach(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:false});vi.useFakeTimers();vi.clearAllMocks();(activeSession.current as {sessionId:string|null}).sessionId=null;m.feed.isFeeding.mockReturnValue(false);m.feed.hasLogEpoch.mockReturnValue(false);Socket.all=[];localStorage.clear();sessionStorage.clear();vi.stubGlobal('WebSocket',Socket);});
afterEach(()=>{stop?.();vi.useRealTimers();vi.unstubAllGlobals();vi.unstubAllEnvs();});
describe('root authenticated live-sync lifecycle',()=>{
 it('delivers a scoped socket access change through the real resource subscriber to the approval card', async () => {
  Object.defineProperty(document, 'hidden', {configurable:true, value:false});
  const empty = {requests:[],actions:[],grants:[],saved_connections:[],vault_available:false};
  let snapshot: Record<string, unknown> = empty;
  access.get.mockImplementation(async (url: string) => url.startsWith('/sessions/') ? {mode:'code'} : snapshot);
  stop=startLiveSync();account('alice');
  const view=render(VaultPanel,{sessionId:'s1'});
  try {
   await vi.advanceTimersByTimeAsync(0);
   snapshot = {...empty, actions:[{id:'a1',grant_id:'g1',operation:'command',arguments:{command:'pwd'},expires_at:9999999999}]};
   Socket.all[0].emit({type:'vault_changed',session_id:'other'});
   await vi.advanceTimersByTimeAsync(100);await tick();
   expect(screen.queryByRole('region',{name:'One-time approval'})).toBeNull();
   Socket.all[0].emit({type:'vault_changed',session_id:'s1'});
   await vi.advanceTimersByTimeAsync(100);await tick();
   expect(screen.getByRole('region',{name:'One-time approval'})).toBeTruthy();
   expect(screen.getByText('Run this on this resource?')).toBeTruthy();
   expect(access.get.mock.calls.filter(([url])=>url.startsWith('/vault/sessions/'))).toHaveLength(2);
   expect(access.get.mock.calls.filter(([url])=>url.startsWith('/sessions/'))).toHaveLength(1);
  } finally {view.unmount();cleanup();resourceSync.clear();}
 });
 it.each(['settings','agents'])('refreshes synced %s and reapplies composer defaults without opening Settings',async(resource)=>{
  stop=startLiveSync();account('alice');
  const subscription=vi.mocked(resourceSync.subscribe).mock.calls.find(([names])=>names.includes(resource));
  const loader=resource==='settings'?hydrateModelRegistry:appData.loadProfiles;
  expect(subscription).toBeDefined();
  await subscription![1]();
  expect(loader).toHaveBeenCalledOnce();
  expect(activeSession.applyComposerDefaults).toHaveBeenCalledOnce();
  expect(vi.mocked(loader).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(activeSession.applyComposerDefaults).mock.invocationCallOrder[0]);
 });

 it('registers the install choice before authentication starts the first snapshot',()=>{
  expect(m.bindings.has('install_prompt')).toBe(true);
  expect(m.start).not.toHaveBeenCalled();
 });
 it('retires the old session before preference resets and clears stale tab restores',()=>{
  stop=startLiveSync();account('alice');
  sessionStorage.setItem(TAB_ACTIVE_SESSION_KEY, '{"sessionId":"private"}');
  writeDraft(null,'alice private draft');
  m.stop.mockClear();
  account('bob');
  expect(activeSession.resetForAccountChange).toHaveBeenCalledOnce();
  expect(readDraft(null)).toBeNull();
  expect(sessionStorage.getItem(TAB_ACTIVE_SESSION_KEY)).toBeNull();
  expect(vi.mocked(activeSession.resetForAccountChange).mock.invocationCallOrder[0]).toBeLessThan(m.stop.mock.invocationCallOrder[0]);
 });
 it('preserves a same-owner startup draft and retires a different owner after reload',()=>{
  sessionStorage.setItem(TAB_SESSION_OWNER_KEY, JSON.stringify('admin:alice'));
  localStorage.setItem('ai-shuffle-preferences-owner','admin:bob');
  writeDraft(null,'alice private draft');
  stop=startLiveSync();account('alice');
  expect(activeSession.resetForAccountChange).not.toHaveBeenCalled();
  expect(readDraft(null)).toBe('alice private draft');
  stop();
  stop=startLiveSync();account('bob');
  expect(activeSession.resetForAccountChange).toHaveBeenCalledOnce();
  expect(readDraft(null)).toBeNull();
 });
 it('opens a cookie-auth global socket outside chat and refetches on every sync_ready',()=>{
  stop=startLiveSync();account('alice');const socket=Socket.all[0];
  expect(socket.url).toContain('/api/v1/ws/global?device_id=');expect(socket.url).not.toContain('token=');
  socket.emit({type:'sync_ready'});socket.emit({type:'sync_ready'});
  // The first sync_ready joins the bind's preference snapshot; a later one re-reads.
  expect(m.hydrate).toHaveBeenCalledTimes(1);expect(m.reconnect).toHaveBeenCalledTimes(2);expect(m.invalidate).toHaveBeenCalledTimes(2);
  socket.emit({type:'preferences_changed',keys:['theme','theme',17]});expect(m.refresh).toHaveBeenCalledTimes(1);
  socket.emit({type:'resources_changed',resources:['notes',null]});expect(m.invalidate).toHaveBeenLastCalledWith(['notes']);
 });
 it('tells the open chat to re-read its prompts when the worker reports prompt rows changed',()=>{
  stop=startLiveSync();account('alice');const socket=Socket.all[0];
  m.feed.resyncPending.mockClear();
  socket.emit({type:'resources_changed',resources:['sessions']});
  expect(m.feed.resyncPending).not.toHaveBeenCalled();
  socket.emit({type:'resources_changed',resources:['sessions','session_prompts']});
  expect(m.feed.resyncPending).toHaveBeenCalledTimes(1);
  expect(m.invalidate).toHaveBeenLastCalledWith(['sessions','session_prompts']);
 });
 it('leaves the open transcript alone on the first sync_ready and resumes it at the cursor after a reconnect',async()=>{
  (activeSession.current as {sessionId:string|null}).sessionId='s1';
  m.feed.isFeeding.mockReturnValue(true);m.feed.hasLogEpoch.mockReturnValue(true);
  stop=startLiveSync();account('alice');m.feed.invalidate.mockClear();
  // The feed started its own load before this socket existed; nothing was missed.
  Socket.all[0].emit({type:'sync_ready'});
  expect(m.feed.restart).not.toHaveBeenCalled();expect(m.feed.revive).not.toHaveBeenCalled();
  expect(m.feed.invalidate).not.toHaveBeenCalled();expect(m.feed.invalidateUnverified).not.toHaveBeenCalled();
  // A reconnect follows a gap: resume at the cursor, the server checks the epoch.
  Socket.all[0].close();await vi.advanceTimersByTimeAsync(1000);
  Socket.all[1].emit({type:'sync_ready'});
  expect(m.feed.revive).toHaveBeenCalledExactlyOnceWith('s1');
  expect(m.feed.invalidateUnverified).toHaveBeenCalledOnce();
  expect(m.feed.restart).not.toHaveBeenCalled();expect(m.feed.invalidate).not.toHaveBeenCalled();
 });
 it('reloads the open transcript after a reconnect when the server reports no log epoch',()=>{
  (activeSession.current as {sessionId:string|null}).sessionId='s1';
  m.feed.isFeeding.mockReturnValue(true);
  stop=startLiveSync();account('alice');
  Socket.all[0].emit({type:'sync_ready'});Socket.all[0].emit({type:'sync_ready'});
  expect(m.feed.restart).toHaveBeenCalledExactlyOnceWith('s1');expect(m.feed.revive).not.toHaveBeenCalled();
 });
 it('drops cached transcripts on an owner change and treats the next sync_ready as the first',()=>{
  (activeSession.current as {sessionId:string|null}).sessionId='s1';
  m.feed.isFeeding.mockReturnValue(true);
  stop=startLiveSync();account('alice');Socket.all[0].emit({type:'sync_ready'});
  m.feed.invalidate.mockClear();
  account('bob');
  expect(m.feed.invalidate).toHaveBeenCalledOnce();
  Socket.all[1].emit({type:'sync_ready'});
  expect(m.feed.restart).not.toHaveBeenCalled();expect(m.feed.revive).not.toHaveBeenCalled();
 });
 it('ignores loading auth polls and isolates account changes; late messages cannot update the next user',()=>{
  localStorage.setItem('ai-shuffle-preferences-owner','admin:alice');stop=startLiveSync();account('bob');
  expect(m.start).toHaveBeenCalledWith(true,'admin:bob',true);const old=Socket.all[0];
  m.listener?.({loading:true});expect(old.close).not.toHaveBeenCalled();
  account(null);expect(old.close).toHaveBeenCalled();expect(m.stop).toHaveBeenLastCalledWith(true);
  m.refresh.mockClear();old.emit({type:'preferences_changed',keys:['theme']});expect(m.refresh).not.toHaveBeenCalled();
  account('carol');expect(Socket.all).toHaveLength(2);expect(m.start).toHaveBeenLastCalledWith(true,'admin:carol',true);
 });
 it('defers hidden list invalidations and reconciles once on visibility',async()=>{
  Object.defineProperty(document,'hidden',{configurable:true,value:true});
  Object.defineProperty(document,'visibilityState',{configurable:true,value:'hidden'});
  stop=startLiveSync();account('alice');
  for(let i=0;i<20;i++) {
   Socket.all[0].emit({type:'resources_changed',resources:['sessions','projects']});
   await vi.advanceTimersByTimeAsync(100);
  }
  expect(m.loadSessions).not.toHaveBeenCalled();
  expect(m.loadProjectCatalog).not.toHaveBeenCalled();
  Object.defineProperty(document,'hidden',{configurable:true,value:false});
  Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'});
  document.dispatchEvent(new Event('visibilitychange'));
  await vi.advanceTimersByTimeAsync(100);
  expect(m.loadProjectCatalog).toHaveBeenCalledOnce();
  // Both subscriptions enter the central coalescing loadSessions operation.
  expect(m.loadSessions).toHaveBeenCalledTimes(2);
 });
 it('adopts a project attached elsewhere into the open chat once the session list reloads',async()=>{
  stop=startLiveSync();account('alice');
  const subscription=vi.mocked(resourceSync.subscribe).mock.calls.filter(([names])=>names.includes('sessions')).at(-1);
  await subscription?.[1]();
  expect(m.loadSessions).toHaveBeenCalled();
  expect(activeSession.adoptAttachedProject).toHaveBeenCalledWith([]);
  // #1659: the open chat's project follows an owner change from the same rows.
  expect(activeSession.reconcileOwner).toHaveBeenCalledWith([]);
  // #1725: an open chat not in those rows reads its stored project again.
  expect(activeSession.revalidateStoredProject).toHaveBeenCalledWith([]);
  expect(vi.mocked(m.loadSessions).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(activeSession.reconcileOwner).mock.invocationCallOrder[0]);
  expect(vi.mocked(m.loadSessions).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(activeSession.adoptAttachedProject).mock.invocationCallOrder[0]);
 });
 it('refreshes session project assignments when a project is changed or removed',async()=>{
  stop=startLiveSync();account('alice');
  const subscription=vi.mocked(resourceSync.subscribe).mock.calls.filter(([names])=>names.includes('projects')).at(-1);
  await subscription?.[1]();
  expect(m.loadProjectCatalog).toHaveBeenCalledOnce();expect(m.loadSessions).toHaveBeenCalledOnce();
  // A deleted project is dropped from a new session only after the catalog reloads.
  expect(activeSession.dropMissingProject).toHaveBeenCalledOnce();
  expect(vi.mocked(m.loadProjectCatalog).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(activeSession.dropMissingProject).mock.invocationCallOrder[0]);
 });
 it('lets the first catalog refresh join a boot load that started after sync_ready',async()=>{
  // The full first refresh (VITE_PERF_STARTUP_DEDUPE=0 or a reconnect).
  vi.stubEnv('VITE_PERF_STARTUP_DEDUPE','0');
  stop=startLiveSync();account('alice');
  const before=performance.now();
  Socket.all[0].emit({type:'sync_ready'});
  await vi.advanceTimersByTimeAsync(100);
  expect(m.loadProjectCatalog).toHaveBeenCalledOnce();
  // The refresh names the moment of the invalidation, not of the refresh.
  const [freshSince]=m.loadProjectCatalog.mock.calls[0];
  expect(freshSince).toBeGreaterThanOrEqual(before);
  expect(freshSince).toBeLessThanOrEqual(performance.now());
  m.loadProjectCatalog.mockClear();
  Socket.all[0].emit({type:'resources_changed',resources:['sessions']});
  await vi.advanceTimersByTimeAsync(100);
  expect(m.loadProjectCatalog).not.toHaveBeenCalled();
 });
 it('uses stable server identities for renamed devices and separates roles with equal IDs',()=>{
  stop=startLiveSync();account('alice');m.start.mockClear();
  m.listener?.({loading:false,status:{authenticated:true,username:'Phone',preference_identity:{user_type:'admin',user_id:'alice'}}});
  expect(m.start).not.toHaveBeenCalled();
  m.listener?.({loading:false,status:{authenticated:true,username:'alice',preference_identity:{user_type:'api_user',user_id:'alice'}}});
  expect(m.start).toHaveBeenCalledWith(true,'api_user:alice',true);
 });
 it('starts an agent preview read-only and follows a later grant change without a restart',()=>{
  stop=startLiveSync();
  const status=(preview:boolean)=>({loading:false,status:{authenticated:true,is_admin:true,preview_access:preview,preference_identity:{user_type:'admin',user_id:'alice'}}});
  m.listener?.(status(true));
  expect(m.start).toHaveBeenLastCalledWith(false,'admin:alice',false);
  m.start.mockClear();
  m.listener?.(status(false));
  expect(m.start).not.toHaveBeenCalled();expect(m.setWritable).toHaveBeenLastCalledWith(true);
 });
 it('resynchronizes on return from suspension even when the socket still looks open',()=>{
  stop=startLiveSync();account('alice');m.reconnect.mockClear();m.invalidate.mockClear();
  Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'});
  document.dispatchEvent(new Event('visibilitychange'));
  expect(m.reconnect).toHaveBeenCalledOnce();expect(m.invalidate).toHaveBeenCalledOnce();
  stop();m.reconnect.mockClear();
  document.dispatchEvent(new Event('visibilitychange'));
  expect(m.reconnect).not.toHaveBeenCalled();
 });
 describe('hidden periods (#1282)',()=>{
  const setHidden=(hidden:boolean)=>{
   Object.defineProperty(document,'hidden',{configurable:true,value:hidden});
   Object.defineProperty(document,'visibilityState',{configurable:true,value:hidden?'hidden':'visible'});
   document.dispatchEvent(new Event('visibilitychange'));
  };
  afterEach(()=>{Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'});});
  it('a periodic reconcile while hidden reads nothing; the return reads each list and preferences once',async()=>{
   stop=startLiveSync();account('alice');await vi.advanceTimersByTimeAsync(100);
   m.reconnect.mockClear();m.loadSessions.mockClear();m.loadProjectCatalog.mockClear();
   setHidden(true);
   Socket.all[0].emit({type:'sync_reconcile'});await vi.advanceTimersByTimeAsync(30_000);
   expect(m.reconnect).not.toHaveBeenCalled();expect(m.loadSessions).not.toHaveBeenCalled();
   expect(hydrateModelRegistry).not.toHaveBeenCalled();
   m.invalidate.mockClear();setHidden(false);await vi.advanceTimersByTimeAsync(100);
   // A short hide does not ask for a second blanket refresh on top.
   expect(m.invalidate).not.toHaveBeenCalled();
   expect(m.reconnect).toHaveBeenCalledOnce();expect(m.loadProjectCatalog).toHaveBeenCalledOnce();
   expect(hydrateModelRegistry).toHaveBeenCalledOnce();
   // sessions/tags and projects subscribers share the central list load.
   expect(m.loadSessions).toHaveBeenCalledTimes(2);
  });
  it('a quick hide with nothing reported costs no catalogue or preference read',async()=>{
   stop=startLiveSync();account('alice');await vi.advanceTimersByTimeAsync(100);
   m.reconnect.mockClear();m.invalidate.mockClear();m.loadSessions.mockClear();
   setHidden(true);await vi.advanceTimersByTimeAsync(5_000);setHidden(false);await vi.advanceTimersByTimeAsync(100);
   expect(m.reconnect).not.toHaveBeenCalled();expect(m.invalidate).not.toHaveBeenCalled();expect(m.loadSessions).not.toHaveBeenCalled();
  });
  it('a device sleep counts as a long hide although the monotonic clock stood still',async()=>{
   stop=startLiveSync();account('alice');await vi.advanceTimersByTimeAsync(100);
   m.reconnect.mockClear();m.invalidate.mockClear();
   setHidden(true);
   const before=performance.now();vi.setSystemTime(Date.now()+3_600_000);expect(performance.now()).toBe(before);
   setHidden(false);
   expect(m.reconnect).toHaveBeenCalledOnce();expect(m.invalidate).toHaveBeenCalledOnce();
  });
  it('a quick hide after the socket went quiet for a reconcile period refreshes everything',async()=>{
   stop=startLiveSync();account('alice');await vi.advanceTimersByTimeAsync(100);
   Socket.all[0].emit({type:'sync_ready'});
   // Visible, but nothing heard for a period: the socket may be half-open.
   await vi.advanceTimersByTimeAsync(60_000);
   m.reconnect.mockClear();m.invalidate.mockClear();
   setHidden(true);await vi.advanceTimersByTimeAsync(1_000);setHidden(false);
   expect(m.reconnect).toHaveBeenCalledOnce();expect(m.invalidate).toHaveBeenCalledOnce();
  });
  it('coming back online while hidden makes even a quick return refresh everything',async()=>{
   stop=startLiveSync();account('alice');await vi.advanceTimersByTimeAsync(100);
   m.reconnect.mockClear();m.invalidate.mockClear();
   setHidden(true);window.dispatchEvent(new Event('online'));
   expect(m.invalidate).not.toHaveBeenCalled();
   await vi.advanceTimersByTimeAsync(5_000);setHidden(false);
   expect(m.reconnect).toHaveBeenCalledOnce();expect(m.invalidate).toHaveBeenCalledOnce();
  });
  it('a hide past one reconcile period, or coming back online, refreshes everything once',async()=>{
   stop=startLiveSync();account('alice');await vi.advanceTimersByTimeAsync(100);
   m.reconnect.mockClear();m.invalidate.mockClear();
   setHidden(true);await vi.advanceTimersByTimeAsync(60_000);setHidden(false);
   expect(m.reconnect).toHaveBeenCalledOnce();expect(m.invalidate).toHaveBeenCalledOnce();
   window.dispatchEvent(new Event('online'));
   expect(m.reconnect).toHaveBeenCalledTimes(2);expect(m.invalidate).toHaveBeenCalledTimes(2);
  });
 });
 it('reconnects after close, but teardown removes retries and stale callbacks',async()=>{
  stop=startLiveSync();account('alice');Socket.all[0].close();await vi.advanceTimersByTimeAsync(1000);
  expect(Socket.all).toHaveLength(2);Socket.all[1].close();stop();await vi.advanceTimersByTimeAsync(30000);
  expect(Socket.all).toHaveLength(2);expect(m.unsubscribe).toHaveBeenCalled();
 });
 describe('first sync_ready after a bind (VITE_PERF_STARTUP_DEDUPE)',()=>{
  const ok=()=>vi.fn(async()=>new Response('{}',{status:200,headers:{'content-type':'application/json'}}));
  const invalidated=()=>m.invalidate.mock.calls.flatMap(([names])=>names ?? ['<all>']);
  it('skips the refresh of reads sent or still to come for this owner and joins the preference snapshot',async()=>{
   const {api:real}=await vi.importActual<typeof import('$lib/api/client')>('$lib/api/client');
   vi.stubGlobal('fetch',ok());
   stop=startLiveSync();account('alice');m.reconnect.mockClear();m.invalidate.mockClear();
   await real.get('/models');await real.get('/sessions/cursor?limit=50');
   Socket.all[0].emit({type:'sync_ready'});
   expect(m.hydrate).toHaveBeenCalledOnce();expect(m.reconnect).not.toHaveBeenCalled();
   expect(invalidated()).not.toContain('settings');expect(invalidated()).not.toContain('sessions');
   // Not read yet: the boot load that reads it starts after the subscription.
   expect(invalidated()).not.toContain('tags');
   // No read stands for this name: it is refreshed as before.
   expect(invalidated()).toContain('vault');
   // A reconnect afterwards catches up on everything.
   Socket.all[0].emit({type:'sync_ready'});
   expect(m.reconnect).toHaveBeenCalledOnce();expect(m.invalidate).toHaveBeenLastCalledWith(undefined);
  });
  it('still refreshes a read that failed or was made for the previous owner',async()=>{
   const {api:real}=await vi.importActual<typeof import('$lib/api/client')>('$lib/api/client');
   vi.stubGlobal('fetch',ok());
   stop=startLiveSync();account('alice');m.reconnect.mockClear();m.invalidate.mockClear();
   await real.get('/models');
   vi.stubGlobal('fetch',vi.fn(async()=>new Response('{}',{status:500})));
   await expect(real.get('/tags')).rejects.toBeTruthy();
   await vi.advanceTimersByTimeAsync(10);
   account('bob');
   Socket.all[1].emit({type:'sync_ready'});
   expect(invalidated()).toContain('settings');expect(invalidated()).toContain('tags');
  });
  it('refreshes everything and re-reads preferences with VITE_PERF_STARTUP_DEDUPE=0',async()=>{
   vi.stubEnv('VITE_PERF_STARTUP_DEDUPE','0');
   const {api:real}=await vi.importActual<typeof import('$lib/api/client')>('$lib/api/client');
   vi.stubGlobal('fetch',ok());
   stop=startLiveSync();account('alice');m.reconnect.mockClear();m.invalidate.mockClear();
   await real.get('/models');
   Socket.all[0].emit({type:'sync_ready'});
   expect(m.hydrate).not.toHaveBeenCalled();expect(m.reconnect).toHaveBeenCalledOnce();
   expect(m.invalidate).toHaveBeenCalledWith(undefined);
  });
 });
});
