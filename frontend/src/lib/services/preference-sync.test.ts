import { describe, it, expect, vi } from 'vitest';
import { PreferenceSync, type PreferenceTransport } from './preference-sync';
function deferred<T>() { let resolve!: (value: T) => void; let reject!: (reason?: unknown) => void; const promise = new Promise<T>((a,b) => { resolve=a; reject=b; }); return { promise, resolve, reject }; }
const settle = async () => { for (let i=0;i<12;i++) await Promise.resolve(); };
function fixture(initial: Record<string, unknown> = { theme: 'server' }) {
 let value: unknown = 'legacy';
 const server = { ...initial };
 const transport: PreferenceTransport = {
  all: vi.fn(async () => ({ ...server })),
  get: vi.fn(async key => key in server ? { value: server[key] } : null),
  put: vi.fn(async (key, next, missing) => { if (!missing || !(key in server)) server[key] = next; return { value: server[key] }; })
 };
 const sync = new PreferenceSync(transport);
 const apply = vi.fn(next => { value = next ?? 'default'; });
 sync.register('theme', { read: () => value, apply });
 sync.start();
 return { sync, transport, server, apply, value: () => value, edit: (next: unknown) => { value=next; sync.save('theme', next); } };
}
describe('authoritative preference coordination', () => {
 it('reads retired family records only from snapshots and never recreates them or follows alias GETs', async () => {
  const family='composer.modelEffort.opus', concrete='composer.modelEffort.claude-opus-5';
  const server:Record<string,unknown>={[family]:'low',[concrete]:'max'};
  const values:Record<string,unknown>={};
  const transport:PreferenceTransport={all:vi.fn(async()=>({...server})),
   get:vi.fn(async()=>({value:'max'})),put:vi.fn(async(_key,value)=>({value}))};
  const sync=new PreferenceSync(transport);
  sync.registerPrefix('composer.modelEffort.',key=>({readOnly:key===family,read:()=>values[key],apply:v=>values[key]=v}));
  sync.start();
  // Early invalidations must not make snapshot await its own bootstrap.
  await sync.refresh(family); await sync.hydrate();
  expect(values[family]).toBe('low'); expect(values[concrete]).toBe('max');
  server[family]='medium'; await sync.refresh(family);
  expect(values[family]).toBe('medium'); expect(transport.get).not.toHaveBeenCalled();
  sync.save(family,'high'); await settle(); expect(transport.put).not.toHaveBeenCalled();
  delete server[family]; await sync.refresh(family);
  expect(values[family]).toBeUndefined(); expect(transport.put).not.toHaveBeenCalled();
  const missing=new PreferenceSync(transport), reset=vi.fn();
  missing.register(family,{readOnly:true,read:()=> 'cached legacy choice',apply:reset});
  missing.start(); await missing.hydrate();
  expect(reset).toHaveBeenCalledWith(undefined); expect(transport.put).not.toHaveBeenCalled();
 });
 it('keeps simultaneous per-model edits and clears from two clients and discovers new remote entries', async () => {
  const server:Record<string,unknown> = {'composer.modelEffort.opus':'medium','composer.modelEffort.sol':'high'};
  const versions:Record<string,string> = Object.fromEntries(Object.keys(server).map(k=>[k,'v1']));
  let revision=1;
  const transport:PreferenceTransport = {
   all:async()=>({...server}),
   allWithVersions:async()=>({preferences:{...server},versions:{...versions}}),
   get:async key=>key in server?{value:server[key],version:versions[key]}:null,
   put:vi.fn(async(key,value,missing,expected)=>{
    if (missing && key in server) return {value:server[key],version:versions[key]};
    if (expected !== undefined && expected !== (versions[key]??null)) throw {status:409};
    server[key]=value; versions[key]=`v${++revision}`; return {value,version:versions[key]};
   })
  };
  const client=()=>{
   const values:Record<string,unknown>={}; const sync=new PreferenceSync(transport);
   sync.registerPrefix('composer.modelEffort.',key=>({read:()=>values[key]??null,apply:v=>values[key]=v}));
   sync.start(); return {sync,values};
  };
  const a=client(),b=client(); await Promise.all([a.sync.hydrate(),b.sync.hydrate()]);
  a.sync.save('composer.modelEffort.opus','low'); b.sync.save('composer.modelEffort.sol','xhigh');
  await settle(); await Promise.all([a.sync.reconnect(),b.sync.reconnect()]);
  for (const c of [a,b]) expect(c.values).toMatchObject({'composer.modelEffort.opus':'low','composer.modelEffort.sol':'xhigh'});
  a.sync.save('composer.modelEffort.opus',null); b.sync.save('composer.modelEffort.sol','max');
  await settle(); await Promise.all([a.sync.reconnect(),b.sync.reconnect()]);
  for (const c of [a,b]) expect(c.values).toMatchObject({'composer.modelEffort.opus':null,'composer.modelEffort.sol':'max'});
  server['composer.modelEffort.terra']='ultra'; versions['composer.modelEffort.terra']='v99';
  await b.sync.refresh('composer.modelEffort.terra');
  expect(b.values['composer.modelEffort.terra']).toBe('ultra');
 });
 it('hydrate joins the snapshot in flight and reads nothing once ready; reconnect asks again', async () => {
  const f=fixture();
  const first=f.sync.reconnect();
  await f.sync.hydrate(); await first;
  expect(f.transport.all).toHaveBeenCalledTimes(1);
  await f.sync.hydrate();
  expect(f.transport.all).toHaveBeenCalledTimes(1);
  await f.sync.reconnect();
  expect(f.transport.all).toHaveBeenCalledTimes(2);
 });
 it('hydrate reads the snapshot when none has been taken', async () => {
  const f=fixture();
  await f.sync.hydrate();
  expect(f.transport.all).toHaveBeenCalledTimes(1); expect(f.value()).toBe('server');
 });
 it('serializes a versioned migration before the user edit made during its response', async () => {
  const f=fixture({});
  f.transport.allWithVersions=async()=>({preferences:{},versions:{}});
  const migration=deferred<{value:unknown;version:string}>();
  f.transport.put=vi.fn().mockReturnValueOnce(migration.promise).mockResolvedValue({value:'new-pick',version:'v2'});
  f.transport.get=async()=>({value:'new-pick',version:'v2'});
  const ready=f.sync.reconnect(); await settle();
  f.edit('new-pick');
  expect(f.transport.put).toHaveBeenCalledTimes(1);
  migration.resolve({value:'legacy',version:'v1'}); await ready;
  expect(f.transport.put).toHaveBeenLastCalledWith('theme','new-pick',false,'v1',expect.any(String));
  expect(f.value()).toBe('new-pick');
 });
 it('reconciles a stale offline edit instead of overwriting another device', async () => {
  const f=fixture(); let version='v1';
  f.transport.allWithVersions=async()=>({preferences:{...f.server},versions:{theme:version}});
  f.transport.get=async()=>({value:f.server.theme,version:version});
  f.transport.put=vi.fn(async (_key,value,_missing,expected)=>{
   if (expected !== version) throw {status:409};
   f.server.theme=value; version='v2'; return {value,version:version};
  });
  await f.sync.reconnect();
  // Other device commits, before this device observes its invalidation.
  f.server.theme='other-device'; version='other-version';
  f.edit('stale-local'); await settle();
  expect(f.transport.put).toHaveBeenCalledWith('theme','stale-local',false,'v1',expect.any(String));
  expect(f.server.theme).toBe('other-device'); expect(f.value()).toBe('other-device');
 });
 it('never mistakes its own committed write, whose response was lost, for a conflict', async () => {
  const f=fixture(); let version='v1'; let lose=true;
  f.transport.allWithVersions=async()=>({preferences:{...f.server},versions:{theme:version}});
  f.transport.get=async()=>({value:f.server.theme,version});
  // Like the backend: the write ID becomes the version, and a retry of the
  // write the row already holds is applied, not a conflict.
  f.transport.put=vi.fn(async (_key,value,_missing,expected,writeId)=>{
   if (expected !== version) { if (writeId && writeId === version) return {value:f.server.theme,version}; throw {status:409}; }
   f.server.theme=value; version=writeId ?? 'v-unversioned';
   if (lose) { lose=false; throw new Error('network'); }
   return {value,version};
  });
  await f.sync.reconnect();
  f.edit('mine'); await settle();
  expect(f.server.theme).toBe('mine');
  // A newer edit before reconnect still builds on the write that committed.
  f.edit('newer'); await f.sync.reconnect(); await settle();
  expect(f.server.theme).toBe('newer'); expect(f.value()).toBe('newer');
  const [first, replay] = vi.mocked(f.transport.put).mock.calls;
  expect(replay).toEqual(first);
 });
 // A versioned account store; `fail(value)` may throw before the write applies.
 function versioned(f: ReturnType<typeof fixture>, fail: (value: unknown) => unknown) {
  const row = {value:f.server.theme, version:'v1'};
  f.transport.allWithVersions=async()=>({preferences:{theme:row.value},versions:{theme:row.version}});
  f.transport.get=async()=>({...row});
  f.transport.put=vi.fn(async (_key,value,_missing,expected,writeId)=>{
   const error = fail(value); if (error) throw error;
   if (expected !== row.version) { if (writeId && writeId === row.version) return {...row}; throw {status:409}; }
   Object.assign(row, {value, version:writeId ?? 'v-unversioned'}); return {...row};
  });
  return row;
 }
 it('retries an unanswered edit against the version it first saw, never a newer one', async () => {
  const f=fixture(); let offline=true;
  const row=versioned(f, () => offline && {status:503});
  // Queued before the first snapshot, so the version comes from hydration.
  f.edit('queued'); await f.sync.reconnect(); await settle();
  f.edit('newer'); await settle();
  Object.assign(row, {value:'other-device', version:'v2'}); offline=false;
  await f.sync.reconnect(); await settle();
  expect(row.value).toBe('other-device'); expect(f.value()).toBe('other-device');
  expect(vi.mocked(f.transport.put).mock.calls.every(call => call[3] === 'v1')).toBe(true);
 });
 it('lets a newer edit go ahead once a replayed edit is definitively rejected', async () => {
  const f=fixture(); let lose=true;
  const row=versioned(f, value => value === 'too-large' && (lose ? (lose=false, new Error('network')) : {status:413}));
  await f.sync.reconnect();
  f.edit('too-large'); await settle();
  f.edit('small'); await settle();
  expect(row.value).toBe('small');
  f.edit('later'); await f.sync.reconnect(); await settle();
  expect(row.value).toBe('later'); expect(f.value()).toBe('later');
 });
 it('applies remote values and deletions without echo saves', async () => {
  const f=fixture(); await f.sync.reconnect(); expect(f.value()).toBe('server');
  f.server.theme='remote'; await f.sync.refresh('theme'); expect(f.value()).toBe('remote');
  delete f.server.theme; await f.sync.refresh('theme'); expect(f.value()).toBe('default');
  await f.sync.reconnect(); expect(f.transport.put).not.toHaveBeenCalled();
 });
 it('migrates only if missing, accepting the concurrent winner', async () => {
  const f=fixture({}); const migration=deferred<{value: unknown}>();
  vi.mocked(f.transport.put).mockReturnValueOnce(migration.promise);
  const ready=f.sync.reconnect(); await settle();
  expect(f.transport.put).toHaveBeenCalledWith('theme','legacy',true);
  migration.resolve({value:'other device won'}); await ready; expect(f.value()).toBe('other device won');
 });
 it('does not mistake a failed startup GET for absent preferences', async () => {
  const f=fixture(); vi.mocked(f.transport.all).mockRejectedValueOnce(new Error('offline'));
  await f.sync.reconnect(); expect(f.transport.put).not.toHaveBeenCalled(); expect(f.value()).toBe('legacy');
 });
 it('serializes per-key writes and keeps edits made during a save', async () => {
  const f=fixture(); await f.sync.reconnect(); const first=deferred<{value:unknown}>();
  vi.mocked(f.transport.put).mockImplementationOnce(() => first.promise);
  f.edit('one'); f.edit('two'); f.edit('three'); expect(f.transport.put).toHaveBeenCalledTimes(1);
  first.resolve({value:'one'}); await settle();
  expect(vi.mocked(f.transport.put).mock.calls.map(c=>c[1])).toEqual(['one','three']);
  expect(f.value()).toBe('three');
 });
 it('late fetches cannot override an edit even when the save already completed', async () => {
  const f=fixture(); await f.sync.reconnect(); const old=deferred<{value:unknown}|null>();
  vi.mocked(f.transport.get).mockReturnValueOnce(old.promise);
  const refresh=f.sync.refresh('theme'); f.edit('new'); await settle();
  old.resolve({value:'old'}); await refresh; expect(f.value()).toBe('new');
 });
 it('startup snapshot cannot override edits made while it was in flight', async () => {
  const f=fixture(); const all=deferred<Record<string,unknown>>(); vi.mocked(f.transport.all).mockReturnValueOnce(all.promise);
  const ready=f.sync.reconnect(); f.edit('typed during bootstrap'); all.resolve({theme:'old'}); await ready;
  expect(f.value()).toBe('typed during bootstrap'); expect(f.server.theme).toBe('typed during bootstrap');
 });
 it('retains genuinely failed saves and retries on reconnect before applying a stale snapshot', async () => {
  const f=fixture(); await f.sync.reconnect(); vi.mocked(f.transport.put).mockRejectedValueOnce(new Error('offline'));
  f.edit('unsaved'); await settle(); expect(f.value()).toBe('unsaved');
  await f.sync.reconnect(); expect(f.server.theme).toBe('unsaved'); expect(f.value()).toBe('unsaved');
 });
 it('reconciles invalidations racing the PUT response using a fresh authoritative GET', async () => {
  const f=fixture(); await f.sync.reconnect(); const put=deferred<{value:unknown}>(); vi.mocked(f.transport.put).mockReturnValueOnce(put.promise);
  f.edit('mine'); f.server.theme='another device after mine'; await f.sync.refresh('theme');
  put.resolve({value:'mine'}); await settle(); expect(f.value()).toBe('another device after mine');
 });
 it('logout retires in-flight work and pending saves; next account starts from defaults', async () => {
  const f=fixture(); await f.sync.reconnect(); const put=deferred<{value:unknown}>(); vi.mocked(f.transport.put).mockReturnValueOnce(put.promise);
  f.edit('private account A'); f.edit('pending A'); f.sync.stop(); expect(f.value()).toBe('default');
  f.sync.start(true); f.server.theme='account B'; await f.sync.reconnect();
  put.resolve({value:'private account A'}); await settle(); expect(f.value()).toBe('account B');
  expect(vi.mocked(f.transport.put).mock.calls.some(c=>c[1]==='pending A')).toBe(false);
 });
 it('refetches invalidations received before the first snapshot resolves', async () => {
  const f=fixture(); const all=deferred<Record<string,unknown>>();
  vi.mocked(f.transport.all).mockReturnValueOnce(all.promise);
  const ready=f.sync.reconnect();
  f.server.theme='remote update during bootstrap';
  await f.sync.refresh('theme');
  all.resolve({theme:'stale snapshot'}); await ready;
  expect(f.value()).toBe('remote update during bootstrap');
  expect(f.transport.put).not.toHaveBeenCalled();
 });
 it('does not resurrect a deleted server preference from an offline device cache after reload', async () => {
  localStorage.clear();
  const first=fixture(); first.sync.start(false,'alice'); await first.sync.reconnect(); first.sync.stop(false);
  const returning=fixture({}); returning.sync.start(false,'alice'); await returning.sync.reconnect();
  expect(returning.value()).toBe('default'); expect(returning.transport.put).not.toHaveBeenCalled();
  const other=fixture({}); other.sync.start(false,'bob'); await other.sync.reconnect();
  expect(other.transport.put).toHaveBeenCalledWith('theme','legacy',true);
 });
 it('migration responses cannot overwrite a newer user edit', async () => {
  const f=fixture({}); const migration=deferred<{value:unknown}>(); vi.mocked(f.transport.put).mockReturnValueOnce(migration.promise);
  const ready=f.sync.reconnect(); await settle(); f.edit('new'); await settle(); migration.resolve({value:'legacy'}); await ready;
  expect(f.value()).toBe('new');
 });
});
// One account's server, with per-key versions, shared by several tabs or devices.
let accounts = 0;
function versionedServer(initial: Record<string, unknown> = {}) {
 const server: Record<string, unknown> = { ...initial };
 const versions: Record<string, string> = Object.fromEntries(Object.keys(server).map(k => [k, 'v1']));
 let revision = 1;
 // Tabs share this browser's per-account history; each test is a new account.
 const owner = `admin:owner-${++accounts}`;
 const transport: PreferenceTransport = {
  all: async () => ({ ...server }),
  allWithVersions: async () => ({ preferences: JSON.parse(JSON.stringify(server)), versions: { ...versions } }),
  get: async key => key in server ? { value: JSON.parse(JSON.stringify(server[key])), version: versions[key] } : null,
  put: vi.fn(async (key, value, missing, expected) => {
   if (missing && key in server) return { value: server[key], version: versions[key] };
   if (expected !== undefined && expected !== (versions[key] ?? null)) throw { status: 409 };
   server[key] = value; versions[key] = `v${++revision}`; return { value, version: versions[key] };
  })
 };
 // A tab: a layout and a theme store, each re-saving its whole value on any edit.
 // `cached`: values the stores read back from this browser's local cache at boot.
 const tab = (writable = true, cached: Record<string, unknown> = {}) => {
  const state: Record<string, unknown> = { layout: { collapsed: false, width: 320 }, theme: 'system', ...cached };
  const sync = new PreferenceSync(transport);
  for (const key of Object.keys(state)) sync.register(key, { read: () => state[key], apply: v => { state[key] = v ?? (key === 'theme' ? 'system' : { collapsed: false, width: 320 }); } });
  sync.start(false, owner, writable);
  return { sync, state, edit: (key: string, value: unknown) => { state[key] = value; sync.save(key, value); },
   resaveAll: () => { for (const key of Object.keys(state)) sync.save(key, state[key]); } };
 };
 return { server, transport, tab };
}
describe('saving only what changed', () => {
 it('two tabs change different preferences and neither reverts the other, even when one re-saves every store', async () => {
  const s = versionedServer({ layout: { collapsed: false, width: 320 }, theme: 'system' });
  const one = s.tab(), two = s.tab();
  await Promise.all([one.sync.hydrate(), two.sync.hydrate()]);
  vi.mocked(s.transport.put).mockClear();
  one.edit('layout', { collapsed: false, width: 377 }); // A in tab 1
  two.edit('theme', 'dark'); // B in tab 2
  await settle();
  expect(s.transport.put).toHaveBeenCalledTimes(2);
  // Neither tab has heard of the other's edit yet; each re-saves everything it holds.
  vi.mocked(s.transport.put).mockClear();
  one.resaveAll(); two.resaveAll(); await settle();
  expect(s.transport.put).not.toHaveBeenCalled();
  expect(s.server).toEqual({ layout: { collapsed: false, width: 377 }, theme: 'dark' });
  await Promise.all([one.sync.reconnect(), two.sync.reconnect()]);
  for (const t of [one, two]) expect(t.state).toEqual({ layout: { collapsed: false, width: 377 }, theme: 'dark' });
 });
 it('skips a value the server already holds, saves a real change, and still writes a clear (null)', async () => {
  const s = versionedServer({ theme: 'dark' });
  const t = s.tab(); await t.sync.hydrate();
  vi.mocked(s.transport.put).mockClear();
  t.edit('theme', 'dark'); await settle();
  expect(s.transport.put).not.toHaveBeenCalled();
  t.edit('theme', 'light'); await settle();
  t.edit('theme', 'light'); await settle();
  expect(s.transport.put).toHaveBeenCalledTimes(1);
  t.edit('theme', null); await settle();
  expect(s.transport.put).toHaveBeenCalledTimes(2); expect(s.server.theme).toBeNull();
  // Going back while a write is queued must still be sent.
  const gate = deferred<void>(), real = vi.mocked(s.transport.put).getMockImplementation()!;
  vi.mocked(s.transport.put).mockImplementationOnce(async (...args) => { await gate.promise; return real(...args); });
  t.edit('theme', 'dark'); t.edit('theme', null);
  gate.resolve(); await settle();
  expect(vi.mocked(s.transport.put).mock.calls.map(([, value]) => value).slice(-2)).toEqual(['dark', null]);
  expect(s.server.theme).toBeNull();
 });
 it('a new install uploads its defaults once; a later device or reload sends nothing', async () => {
  const s = versionedServer();
  const first = s.tab(); await first.sync.hydrate();
  expect(s.transport.put).toHaveBeenCalledTimes(2);
  expect(s.server).toEqual({ layout: { collapsed: false, width: 320 }, theme: 'system' });
  vi.mocked(s.transport.put).mockClear();
  const later = s.tab(); await later.sync.hydrate(); await first.sync.reconnect();
  later.resaveAll(); first.resaveAll(); await settle();
  expect(s.transport.put).not.toHaveBeenCalled();
 });
 it('an agent preview uploads nothing and keeps its own edits on screen across a reconnect', async () => {
  const s = versionedServer({ theme: 'dark' });
  const preview = s.tab(false); await preview.sync.hydrate();
  expect(preview.state.theme).toBe('dark');
  preview.edit('theme', 'light'); preview.edit('layout', { collapsed: false, width: 400 });
  await settle(); await preview.sync.reconnect();
  expect(s.transport.put).not.toHaveBeenCalled();
  expect(preview.state).toEqual({ theme: 'light', layout: { collapsed: false, width: 400 } });
  expect(s.server).toEqual({ theme: 'dark' });
  // Becoming writable drops the preview's local-only edits and re-reads the account;
  // the layout it resized (absent on the server) goes back to its default.
  preview.sync.setWritable(true); await settle(); await preview.sync.hydrate();
  expect(preview.state).toEqual({ theme: 'dark', layout: { collapsed: false, width: 320 } });
  // A real edit of one field afterwards carries none of the preview's width.
  preview.edit('layout', { ...(preview.state.layout as object), collapsed: true }); await settle();
  expect(s.server).toEqual({ theme: 'dark', layout: { collapsed: true, width: 320 } });
 });
 it('a preview edit still cached after a reload is not uploaded once the same owner can write', async () => {
  const s = versionedServer({ theme: 'dark' });
  const preview = s.tab(false); await preview.sync.hydrate();
  preview.edit('layout', { collapsed: true, width: 400 }); await settle();
  preview.sync.stop(false);
  // Reloaded, still a preview: the cached edit stays on screen and is not sent.
  const reloaded = s.tab(false, { layout: preview.state.layout }); await reloaded.sync.hydrate();
  expect(reloaded.state.layout).toEqual({ collapsed: true, width: 400 });
  reloaded.sync.stop(false);
  // The same owner, now allowed to write, boots with that cache.
  const owner = s.tab(true, { layout: reloaded.state.layout }); await owner.sync.hydrate();
  expect(s.transport.put).not.toHaveBeenCalled();
  expect(s.server).toEqual({ theme: 'dark' });
  expect(owner.state.layout).toEqual({ collapsed: false, width: 320 });
  // Until the owner really saves that key, no boot uploads it; a real edit does.
  owner.sync.stop(false);
  const next = s.tab(true, { layout: owner.state.layout }); await next.sync.hydrate();
  expect(s.server).toEqual({ theme: 'dark' });
  next.edit('layout', { collapsed: true, width: 320 }); await settle();
  expect(s.server).toEqual({ theme: 'dark', layout: { collapsed: true, width: 320 } });
 });
 it('two writable tabs that both loaded a cached preview value upload neither', async () => {
  const s = versionedServer({ theme: 'dark' });
  const preview = s.tab(false); await preview.sync.hydrate();
  preview.edit('layout', { collapsed: false, width: 400 }); await settle();
  preview.sync.stop(false);
  const one = s.tab(true, { layout: preview.state.layout }), two = s.tab(true, { layout: preview.state.layout });
  await one.sync.hydrate(); await two.sync.hydrate();
  expect(s.transport.put).not.toHaveBeenCalled();
  expect(s.server).toEqual({ theme: 'dark' });
  for (const t of [one, two]) expect(t.state.layout).toEqual({ collapsed: false, width: 320 });
 });
 it('two preview tabs editing different keys each keep their own mark', async () => {
  const s = versionedServer();
  // Both keys are absent on the server and this browser has never uploaded them.
  const a = s.tab(false), b = s.tab(false);
  await Promise.all([a.sync.hydrate(), b.sync.hydrate()]);
  a.edit('theme', 'dark'); b.edit('layout', { collapsed: true, width: 400 }); await settle();
  a.sync.stop(false); b.sync.stop(false);
  const owner = s.tab(true, { theme: a.state.theme, layout: b.state.layout }); await owner.sync.hydrate();
  expect(s.transport.put).not.toHaveBeenCalled();
  expect(owner.state).toEqual({ theme: 'system', layout: { collapsed: false, width: 320 } });
 });
 it('a preview edit cached across a reload is reset on leaving the preview even if the re-read fails', async () => {
  const s = versionedServer({ theme: 'dark' });
  const preview = s.tab(false); await preview.sync.hydrate();
  preview.edit('layout', { collapsed: false, width: 400 }); await settle();
  preview.sync.stop(false);
  const reloaded = s.tab(false, { layout: preview.state.layout }); await reloaded.sync.hydrate();
  s.transport.allWithVersions = async () => { throw new TypeError('offline'); };
  reloaded.sync.setWritable(true); await settle();
  expect(reloaded.state.layout).toEqual({ collapsed: false, width: 320 });
  // The owner's next one-field edit carries none of the preview's width.
  reloaded.edit('layout', { ...(reloaded.state.layout as object), collapsed: true }); await settle();
  expect(s.server.layout).toEqual({ collapsed: true, width: 320 });
 });
 it('leaving a preview puts an edited store back to the server value even if the re-read fails', async () => {
  const s = versionedServer({ layout: { collapsed: true, width: 377 } });
  const preview = s.tab(false); await preview.sync.hydrate();
  preview.edit('layout', { collapsed: false, width: 377 });
  s.transport.allWithVersions = async () => { throw new TypeError('offline'); };
  preview.sync.setWritable(true); await settle();
  expect(preview.state.layout).toEqual({ collapsed: true, width: 377 });
  // An edit of one field keeps the width the user never changed.
  preview.edit('layout', { ...(preview.state.layout as object), collapsed: false }); await settle();
  expect(s.server.layout).toEqual({ collapsed: false, width: 377 });
 });
 it('a preview keeps track of what another tab saved under its own local edit', async () => {
  const s = versionedServer({ layout: { collapsed: true, width: 377 } });
  const preview = s.tab(false), other = s.tab();
  await Promise.all([preview.sync.hydrate(), other.sync.hydrate()]);
  preview.edit('layout', { collapsed: false, width: 377 });
  other.edit('layout', { collapsed: true, width: 320 }); await settle();
  await preview.sync.reconnect(); // sees the new value, keeps its own edit on screen
  expect(preview.state.layout).toEqual({ collapsed: false, width: 377 });
  s.transport.allWithVersions = async () => { throw new TypeError('offline'); };
  preview.sync.setWritable(true); await settle();
  expect(preview.state.layout).toEqual({ collapsed: true, width: 320 });
  preview.edit('layout', { ...(preview.state.layout as object), collapsed: false }); await settle();
  expect(s.server.layout).toEqual({ collapsed: false, width: 320 });
 });
 it('a preview edit made while its re-read is in flight still keeps what another tab saved', async () => {
  const s = versionedServer({ layout: { collapsed: true, width: 377 } });
  const preview = s.tab(false), other = s.tab();
  await Promise.all([preview.sync.hydrate(), other.sync.hydrate()]);
  other.edit('layout', { collapsed: true, width: 320 }); await settle();
  const real = s.transport.allWithVersions!, gate = deferred<void>();
  s.transport.allWithVersions = async () => { const snapshot = await real(); await gate.promise; return snapshot; };
  const reading = preview.sync.reconnect(); await settle();
  preview.edit('layout', { collapsed: false, width: 377 }); // during the read
  gate.resolve(); await reading;
  s.transport.allWithVersions = async () => { throw new TypeError('offline'); };
  preview.sync.setWritable(true); await settle();
  preview.edit('layout', { ...(preview.state.layout as object), collapsed: false }); await settle();
  expect(s.server.layout).toEqual({ collapsed: false, width: 320 });
 });
 it('compares values, not key order: the server returning keys reordered sends nothing', async () => {
  const s = versionedServer({ layout: { width: 320, collapsed: false, cols: [1, 2] } });
  const t = s.tab(); await t.sync.hydrate();
  vi.mocked(s.transport.put).mockClear();
  t.edit('layout', { collapsed: false, cols: [1, 2], width: 320 }); await settle();
  expect(s.transport.put).not.toHaveBeenCalled();
  // Array order is part of the value.
  t.edit('layout', { collapsed: false, cols: [2, 1], width: 320 }); await settle();
  expect(s.transport.put).toHaveBeenCalledTimes(1);
 });
 it('a key found absent on reconnect is no longer known as saved, so choosing it again is sent', async () => {
  const s = versionedServer({ theme: 'dark' });
  const t = s.tab(); await t.sync.hydrate();
  delete s.server.theme; // cleared elsewhere while this tab missed the event
  await t.sync.reconnect();
  expect(t.state.theme).toBe('system');
  vi.mocked(s.transport.put).mockClear();
  t.edit('theme', 'dark'); await settle();
  expect(s.transport.put).toHaveBeenCalledTimes(1); expect(s.server.theme).toBe('dark');
 });
 it('does not retry a refused first-boot upload at every reconnect, but retries a network failure', async () => {
  const s = versionedServer();
  vi.mocked(s.transport.put).mockImplementation(async key => { if (key === 'theme') throw { status: 403 }; throw new TypeError('offline'); });
  const t = s.tab(); await t.sync.hydrate(); await t.sync.reconnect(); await t.sync.reconnect();
  const calls = (key: string) => vi.mocked(s.transport.put).mock.calls.filter(([k]) => k === key).length;
  expect(calls('theme')).toBe(1); expect(calls('layout')).toBe(3);
  expect(t.state.theme).toBe('system');
 });
});
