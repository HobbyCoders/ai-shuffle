import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { beforeEach, describe, expect, it, vi } from 'vitest';
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api, getErrorMessage: (error: Error) => error.message }));
const updateAuth = vi.hoisted(() => ({current: {status: {preview_access: false}}}));
vi.mock('$lib/stores/auth.svelte', () => ({auth: updateAuth}));
const notice = vi.hoisted(() => ({ info: vi.fn(), warning: vi.fn(), error: vi.fn(), success: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: notice }));
import DesktopUpdateButton from './DesktopUpdateButton.svelte';
import { resourceSync } from '$lib/services/resource-sync';
import DesktopUpdateButtonHarness from '$lib/test-stubs/DesktopUpdateButtonHarness.svelte';
const worker = { device_id:'local', device_name:'Current worker', online:true, supported:true, allow_updates:true, phase:'available', version:'abc123' };
const state = { allow_updates:true, update_all_workers:false, workers:[worker] };
/** The workers a request is bound to: those whose app it updates, and those whose providers. */
const to = (app: string[], providers: string[] = []) => ({ targets: { app, providers } });
beforeEach(() => { localStorage.clear(); updateAuth.current.status.preview_access = false; vi.resetAllMocks(); api.get.mockResolvedValue(state); api.post.mockResolvedValue({results:[{device_name:'Current worker',accepted:true,reason:'Request queued'}]}); });

// The condensed summary is announced, not rendered as a second native tooltip.
const announcedStatus = () => [...screen.queryAllByRole('alert'), ...screen.queryAllByRole('status')]
 .find(el => el.classList.contains('sr-only'))?.textContent ?? '';

it('produces the ready bell action from the desktop bridge and executes canonical coordination', async () => {
 Object.defineProperty(window,'matchMedia',{configurable:true,value:()=>({matches:false,addEventListener(){},removeEventListener(){}})});
 const install=vi.fn();
 let report!: (state: import('$lib/services/desktop').DesktopUpdateState)=>void;
 window.shuffleDesktop={version:'preview',platform:'linux',window:{getState:async()=>({maximized:false,fullscreen:false,focused:true}),onStateChange:()=>()=>{},setTitleBarTheme(){}},shell:{onCommand:()=>()=>{}},updates:{getState:async()=>({phase:'idle',version:null,percent:null,error:null,checkedAt:null}),onState:listener=>{report=listener;return()=>{};},install}};
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'}]});
 render(DesktopUpdateButton);
 await screen.findByRole('button',{name:'Update and restart'});
 const {initDesktop}=await import('$lib/services/desktop');
 const stop=initDesktop();
 try {
  report({phase:'ready',version:'notification-produced',percent:100,error:null,checkedAt:null});
  await waitFor(()=>expect(notice.info).toHaveBeenCalledWith(expect.any(String),expect.objectContaining({category:'desktop-update'})));
  const options=notice.info.mock.calls.find(call=>call[1]?.category==='desktop-update')![1];
  options.action.onClick();
  await waitFor(()=>expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',{action:'install',...to(['local'])}));
  expect(install).not.toHaveBeenCalled();
 } finally {stop();delete window.shuffleDesktop;}
});

it.each([false, true])('routes a desktop ready notification through fresh canonical scope (all=%s)', async all => {
 api.get.mockResolvedValue({...state, workers:[{...worker,phase:'ready'}]});
 render(DesktopUpdateButton);
 await screen.findByRole('button',{name:'Update and restart'});
 // Policy changes after mount: the peer it brings was not shown yet, so the press does nothing there and shows it.
 api.get.mockResolvedValue({...state, update_all_workers:all, workers:all
  ? [{...worker,phase:'ready'}, {...worker,is_self:false,device_id:'peer',device_name:'Peer',phase:'available'}]
  : [{...worker,phase:'ready'}]});
 if (all) api.post.mockResolvedValue({changed:true,sent:null,request_state:'not_sent',reason:'The workers changed. Nothing was sent.',results:[]});
 window.dispatchEvent(new Event('application-update-request'));
 await waitFor(()=>expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',all?{action:'download',...to([])}:{action:'install',...to(['local'])}));
 if (all) await waitFor(()=>expect(notice.warning).toHaveBeenCalledWith('The workers changed. Nothing was sent.',expect.anything()));
 else await waitFor(()=>expect(notice.info).toHaveBeenCalledWith(expect.stringContaining('Current worker'),expect.anything()));
});
it('shows per-worker refusals from a notification request', async () => {
 api.get.mockResolvedValue({...state, update_all_workers:true, workers:[{...worker,phase:'ready'}]});
 api.post.mockResolvedValue({results:[{device_name:'Peer',accepted:false,reason:'Worker is offline; not replayed'}]});
 render(DesktopUpdateButton);
 await screen.findByRole('button',{name:'Update and restart'});
 window.dispatchEvent(new Event('application-update-request'));
 await waitFor(()=>expect(notice.warning).toHaveBeenCalledWith(expect.stringContaining('Peer: Worker is offline; not replayed'),expect.anything()));
});
it.each(['policy-read','disabled','preview','post'])('never bypasses %s failure with a local install', async reason => {
 api.get.mockResolvedValue({...state, workers:[{...worker,phase:'ready'}]});
 render(DesktopUpdateButton);
 await screen.findByRole('button',{name:'Update and restart'});
 if(reason==='policy-read') api.get.mockRejectedValue(new Error('Scope unavailable'));
 if(reason==='disabled') api.get.mockResolvedValue({...state,allow_updates:false});
 if(reason==='preview') updateAuth.current.status.preview_access=true;
 if(reason==='post') api.post.mockRejectedValue(new Error('Worker refused the update'));
 window.dispatchEvent(new Event('application-update-request'));
 await waitFor(()=>expect(notice.error).toHaveBeenCalled());
 if(reason!=='post') expect(api.post).not.toHaveBeenCalled();
});

it('does not poll or show update controls in an agent preview', async () => {
 vi.useFakeTimers();
 try {
  updateAuth.current.status.preview_access = true;
  render(DesktopUpdateButton);
  await vi.advanceTimersByTimeAsync(60_000);
  window.dispatchEvent(new Event('application-update-policy'));
  expect(api.get).not.toHaveBeenCalled();
  expect(screen.queryByRole('button')).toBeNull();
 } finally { cleanup(); vi.useRealTimers(); }
});
it.each(['idle','unsupported','error'])('hides %s without a known update', async phase => {
 api.get.mockResolvedValue({...state,workers:[{...worker,phase,version:null}]});
 render(DesktopUpdateButton); await waitFor(()=>expect(api.get).toHaveBeenCalledOnce());
 expect(screen.queryByRole('button')).toBeNull(); expect(api.post).not.toHaveBeenCalled();
});
it('uses the same button for Docker or desktop and only restarts on a ready click', async () => {
 render(DesktopUpdateButton);
 const download = await screen.findByRole('button',{name:'Download update'});
 expect(announcedStatus()).toContain('Current worker');
 api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready'}]});
 await fireEvent.click(download);
 expect(api.post).toHaveBeenLastCalledWith('/settings/application-updates',{action:'download',...to(['local'])});
 const restart = await screen.findByRole('button',{name:'Update and restart'});
 await fireEvent.click(restart);
 expect(api.post).toHaveBeenLastCalledWith('/settings/application-updates',{action:'install',...to(['local'])});
});
it('blocks duplicate clicks and preserves transport failures for retry',async()=>{
 let reject!: (error:Error)=>void;
 api.post.mockReturnValue(new Promise((_,no)=>{reject=no;}));
 render(DesktopUpdateButton); const button=await screen.findByRole('button',{name:'Download update'});
 await fireEvent.click(button);await fireEvent.click(button);
 expect(api.post).toHaveBeenCalledOnce();expect(button.getAttribute('aria-disabled')).toBe('true');
 reject(new Error('Worker unavailable'));
 await waitFor(()=>expect(screen.getByRole('alert').textContent).toContain('Worker unavailable'));
 expect(button.getAttribute('aria-disabled')).toBe('false');
});
it('refreshes the saved scope immediately after the settings event', async()=>{
 render(DesktopUpdateButton);const button=await screen.findByRole('button',{name:'Download update'});
 api.get.mockResolvedValue({...state,update_all_workers:true});window.dispatchEvent(new Event('application-update-policy'));
 await waitFor(()=>expect(announcedStatus()).toContain('All online workers'));
});
it('shows an install started on another worker as soon as the server says updates changed', async()=>{
 const ready={...state,update_all_workers:true,workers:[{...worker,phase:'ready'}]};
 const operation={id:'op',phase:'waiting',outcome:'waiting',workers:[{device_id:'local',device_name:'Current worker',status:'waiting',message:'Waiting for startup…'}]};
 // The change arrives while a read answered before it is still on its way.
 let answer!:(value:unknown)=>void;
 api.get.mockReturnValueOnce(new Promise(resolve=>{answer=resolve;}));
 api.get.mockResolvedValue({...ready,operation});
 render(DesktopUpdateButton);
 await waitFor(()=>expect(api.get).toHaveBeenCalledOnce());
 resourceSync.invalidate(['updates']);
 await new Promise(resolve=>setTimeout(resolve,150));
 expect(api.get).toHaveBeenCalledOnce();
 answer(ready);
 expect((await screen.findByRole('button',{name:'Waiting on all workers to finish startup'})).getAttribute('aria-disabled')).toBe('true');
 expect(api.post).not.toHaveBeenCalled();
});
it('follows a check asked for elsewhere on workers that are up to date', async()=>{
 vi.useFakeTimers();
 try {
  // The container updater reports the running version while it is idle or checking.
  const current={...worker,phase:'idle',version:'abc123',running_version:'abc123',role:'excluded',label:'Already up to date'};
  api.get.mockResolvedValue({...state,workers:[current]});
  render(DesktopUpdateButton); await vi.advanceTimersByTimeAsync(0);
  api.get.mockResolvedValue({...state,workers:[{...current,phase:'checking'}]});
  resourceSync.invalidate(['updates']); await vi.advanceTimersByTimeAsync(150);
  expect(screen.queryByRole('button')).toBeNull();
  api.get.mockResolvedValue({...state,workers:[{...worker,version:'def456',running_version:'abc123'}]});
  await vi.advanceTimersByTimeAsync(2_100);
  expect(screen.getByRole('button',{name:'Download update'})).toBeTruthy();
 } finally { cleanup(); vi.useRealTimers(); }
});
it('reads again on a change only while it is mounted', async()=>{
 const view=render(DesktopUpdateButton);
 await screen.findByRole('button',{name:'Download update'});
 api.get.mockResolvedValue({...state,workers:[{...worker,phase:'downloading',percent:10}]});
 resourceSync.invalidate(['updates']);
 await screen.findByRole('button',{name:'Downloading update'});
 view.unmount(); api.get.mockClear();
 resourceSync.invalidate(['updates']);
 await new Promise(resolve=>setTimeout(resolve,150));
 expect(api.get).not.toHaveBeenCalled();
});
it('pauses all actions when allow updates is disabled',async()=>{
 api.get.mockResolvedValue({...state,allow_updates:false});render(DesktopUpdateButton);
 await waitFor(()=>expect(api.get).toHaveBeenCalledOnce());expect(screen.queryByRole('button')).toBeNull();
});

const operation = { id: 'install-1', phase: 'waiting', workers: [
 {device_id:'local',device_name:'Desktop',status:'verified',message:'Updated and verified'},
 {device_id:'peer',device_name:'Worker 2',status:'waiting',message:'Waiting for startup…'}
] };
const settled = {...state,workers:[{...worker,phase:'idle',version:null}],operation:{...operation,phase:'complete',workers:operation.workers.map(w=>({...w,status:'verified',message:'Updated and verified'}))}};
// The app restarted into this install a moment ago, so a fresh mount may celebrate it.
const justSettled = {...settled,server_time:1_000_030,operation:{...settled.operation,completed_at:1_000_000}};

it('restores waiting after reload instead of offering a stale ready update', async()=>{
 api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready'}],operation});
 const view=render(DesktopUpdateButton);
 let button=await screen.findByRole('button',{name:'Waiting on all workers to finish startup'});
 expect(announcedStatus()).toContain('Worker 2: Waiting for startup');
 expect(button.hasAttribute('title')).toBe(false);
 // A first start after an update can take minutes: say so rather than look hung.
 expect(announcedStatus()).toContain('Starting the new version can take a few minutes.');
 await fireEvent.click(button);expect(api.post).not.toHaveBeenCalled();
 await fireEvent.focus(button);
 expect(screen.getByRole('tooltip').textContent).toContain('Worker 2');
 expect(screen.getByRole('tooltip').textContent).toContain('can take a few minutes');
 view.unmount();render(DesktopUpdateButton);
 button=await screen.findByRole('button',{name:'Waiting on all workers to finish startup'});
 expect(button.getAttribute('aria-disabled')).toBe('true');
 expect(screen.queryByRole('button',{name:'Update and restart'})).toBeNull();
});

it('keeps waiting through transport loss without enabling another install', async()=>{
 vi.useFakeTimers();
 try {
  api.get.mockResolvedValue({...state,operation});render(DesktopUpdateButton);await vi.advanceTimersByTimeAsync(0);
  api.get.mockRejectedValue(new Error('restarting'));await vi.advanceTimersByTimeAsync(6000);
  const button=screen.getByRole('button',{name:'Waiting on all workers to finish startup'});
  await fireEvent.click(button);expect(api.post).not.toHaveBeenCalled();
 } finally { cleanup();vi.useRealTimers(); }
});

it('shows startup failures for retry without a success animation', async()=>{
 api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready'}],operation:{...operation,phase:'error'}});
 render(DesktopUpdateButton);const button=await screen.findByRole('button',{name:'Update and restart'});
 expect(announcedStatus()).toContain('startup could not be confirmed');
 expect(document.querySelector('.complete')).toBeNull();
 await fireEvent.click(button);expect(api.post).toHaveBeenCalledWith('/settings/application-updates',{action:'install',...to(['local'])});
});

it('offers a newly staged update plainly once the worker settled an old failed install as replaced', async()=>{
 // app/core/update_progress.py settles a failed install whose worker staged a
 // different update: complete, with nothing verified, so nothing celebrates.
 const replaced={...operation,phase:'complete',workers:operation.workers.map(w=>({...w,status:'replaced',message:'Update 24b1105c7276 replaces this one'}))};
 api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready',version:'24b1105c7276'}],operation:replaced});
 render(DesktopUpdateButton);const button=await screen.findByRole('button',{name:'Update and restart'});
 expect(button.classList.contains('failed')).toBe(false);expect(button.classList.contains('ready')).toBe(true);
 expect(announcedStatus()).not.toContain('startup could not be confirmed');expect(announcedStatus()).toContain('Update ready');
 expect(document.querySelector('.complete')).toBeNull();
});

it('suppresses stale updater availability for the running revision, but shows a newer update', async()=>{
 localStorage.setItem('application-update-completed','install-1');
 api.get.mockResolvedValue({...settled,workers:[{...worker,phase:'ready',version:'bbbbbbbbbbbb',running_version:'b'.repeat(40)}]});
 render(DesktopUpdateButton);await waitFor(()=>expect(api.get).toHaveBeenCalledOnce());
 expect(screen.queryByRole('button')).toBeNull();
 api.get.mockResolvedValue({...settled,workers:[{...worker,version:'cccccccccccc',running_version:'b'.repeat(40)}]});
 window.dispatchEvent(new Event('application-update-policy'));
 expect(await screen.findByRole('button',{name:'Download update'})).toBeTruthy();
});

it('does not appear just to recommend the installer, and says nothing when the flag is off', async()=>{
 api.get.mockResolvedValue({...state,workers:[{...worker,phase:'idle',version:null,kind:'desktop',installer_recommended:true}]});
 render(DesktopUpdateButton);
 await waitFor(()=>expect(api.get).toHaveBeenCalled());
 expect(screen.queryByRole('button',{name:/update/i})).toBeNull();
 cleanup();api.get.mockResolvedValue({...state,workers:[{...worker,kind:'desktop',installer_recommended:false}]});
 render(DesktopUpdateButton);const button=await screen.findByRole('button',{name:'Download update'});
 await fireEvent.mouseEnter(button);
 expect((await screen.findByRole('tooltip')).querySelector('[data-testid="installer-recommended"]')).toBeNull();
});

// #1623: readiness aggregates over every included worker, each row shows its real phase.
const peer = {...worker,device_id:'peer',device_name:'ServerWorker'};
it('waits for every included worker before offering restart and labels each phase', async()=>{
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,phase:'downloading',message:'Building frontend…'}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Downloading update'});
 expect(button.getAttribute('aria-disabled')).toBe('true');
 expect(announcedStatus()).toContain('1 of 2 staged');
 expect(announcedStatus()).toContain('Current worker: Staged, awaiting restart');
 expect(announcedStatus()).toContain('ServerWorker: Building frontend…');
 await fireEvent.click(button);expect(api.post).not.toHaveBeenCalled();
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,phase:'checking'}]});
 window.dispatchEvent(new Event('application-update-policy'));
 await waitFor(()=>expect(announcedStatus()).toContain('ServerWorker: Checking for updates…'));
 expect(screen.queryByRole('button',{name:'Update and restart'})).toBeNull();
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,phase:'ready',message:'Update ready. Choose Update and restart.'}]});
 window.dispatchEvent(new Event('application-update-policy'));
 const restart=await screen.findByRole('button',{name:'Update and restart'});
 expect(announcedStatus()).toContain('ServerWorker: Staged, awaiting restart');
 expect(announcedStatus()).not.toContain('running');
 await fireEvent.focus(restart);
 const rows=[...screen.getByRole('tooltip').querySelectorAll('.worker-row')].map(row=>row.textContent);
 expect(rows).toEqual(['Current workerStaged, awaiting restart','ServerWorkerStaged, awaiting restart']);
});
it('lists excluded workers with a reason without counting them ready or letting them block', async()=>{
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[
  {...worker,phase:'ready'},
  {...peer,device_id:'off',device_name:'Laptop',online:false,supported:false,phase:'unsupported',reason:'Offline; not queued'},
  {...peer,device_id:'cur',device_name:'Desk',phase:'ready',version:'bbbbbbbbbbbb',running_version:'b'.repeat(40)},
  {...peer,device_id:'old',device_name:'Old',supported:false,phase:'unsupported',version:null},
  {...peer,device_id:'off2',device_name:'Locked',allow_updates:false,phase:'available'},
  {...peer,device_id:'idle',device_name:'Idle',phase:'idle',version:null},
  // The container updater names the running revision on this phase (#1901).
  {...peer,device_id:'img',device_name:'Docker',phase:'image-required',message:null,version:'bbbbbbbbbbbb',running_version:'b'.repeat(40)},
 ]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Update and restart'});
 for (const text of ['Laptop: Offline; not queued','Desk: Already up to date','Old: No application updater; not included',
  'Locked: Updates disabled on this worker; not included','Idle: No update offered','Docker: Needs a new Docker image; not included']) expect(announcedStatus()).toContain(text);
 expect(announcedStatus()).not.toContain('Docker: Already up to date');
});
it.each([
 ['an unreadable status',{phase:'unknown',supported:false,reason:'Worker unavailable or does not support application updates'},'ServerWorker (Status unavailable)'],
 ['a failed check',{phase:'error',version:null,error:'Feed unreachable'},'Feed unreachable'],
])('never offers restart while an included worker has %s', async(_label,change,text)=>{
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,...change}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Check for updates'});
 expect(announcedStatus()).toContain(text);
 expect(screen.getByRole('alert').textContent).toContain(text);
 await fireEvent.click(button);
 expect(api.post).toHaveBeenCalledWith('/settings/application-updates',{action:'check'});
});

// #1623: a reload while staged must not replay a historical completion.
const history = {...settled,server_time:2_000_000,operation:{...settled.operation,completed_at:1_000_000}};
it.each([
 ['an old completion', history],
 ['a completion from an older worker without a timestamp', settled],
 ['a recent completion', justSettled],
])('reloading with fresh storage while staged skips %s and shows restart', async(_label,snap)=>{
 vi.useFakeTimers();
 try {
  api.get.mockResolvedValue({...snap,workers:[{...worker,phase:'ready',version:'cccccccccccc',running_version:'b'.repeat(40)}]});
  render(DesktopUpdateButton);await vi.advanceTimersByTimeAsync(0);
  expect(document.querySelector('.complete')).toBeNull();
  expect(screen.queryByRole('button',{name:'Update complete'})).toBeNull();
  expect(screen.getByRole('button',{name:'Update and restart'})).toBeTruthy();
  expect(localStorage.getItem('application-update-completed')).toBe('install-1');
  await vi.advanceTimersByTimeAsync(2500);
  expect(document.querySelector('.complete')).toBeNull();
  expect(screen.getByRole('button',{name:'Update and restart'})).toBeTruthy();
 } finally { cleanup();vi.useRealTimers(); }
});
it('celebrates a just-finished install once after the app restarts into it', async()=>{
 localStorage.setItem('application-update-completed','install-0');
 api.get.mockResolvedValue(justSettled);
 const view=render(DesktopUpdateButton);
 expect(await screen.findByRole('button',{name:'Update complete'})).toBeTruthy();
 view.unmount();render(DesktopUpdateButton);await waitFor(()=>expect(api.get).toHaveBeenCalledTimes(2));
 expect(screen.queryByRole('button',{name:'Update complete'})).toBeNull();
});
it('does not let a peer outside a current-worker update hold or join the restart', async()=>{
 // A peer read only to verify an earlier all-worker install stays out of a current-worker update.
 api.get.mockResolvedValue({...state,workers:[{...worker,is_self:true,phase:'ready'},{...peer,is_self:false,phase:'unknown',supported:false}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Update and restart'});
 expect(announcedStatus()).not.toContain('Restart waits');
 expect(announcedStatus()).toContain('ServerWorker: Not in scope; current worker only');
});
it('never celebrates a recent completion while an update is staged but held for an unknown worker', async()=>{
 api.get.mockResolvedValue({...justSettled,update_all_workers:true,workers:[{...worker,phase:'ready',version:'cccccccccccc',running_version:'b'.repeat(40)},{...peer,phase:'unknown',supported:false}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Check for updates'});
 expect(announcedStatus()).toContain('Restart waits for ServerWorker');
 expect(document.querySelector('.complete')).toBeNull();
 expect(screen.queryByRole('button',{name:'Update complete'})).toBeNull();
});

// #1623 live test: a peer that refused the fanned-out request was left idle and
// the button offered restart from the initiating worker's state alone.
it('names a worker that refused the last request and holds restart for it', async()=>{
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker},{...peer,phase:'idle',version:null}]});
 api.post.mockResolvedValue({results:[
  {device_id:'peer',device_name:'ServerWorker',accepted:false,reason:'No application update available; current version left running'},
  {device_id:'local',device_name:'Current worker',accepted:true,reason:'Request queued'}]});
 render(DesktopUpdateButton);
 const download=await screen.findByRole('button',{name:'Download update'});
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,phase:'idle',version:null}]});
 await fireEvent.click(download);
 const button=await screen.findByRole('button',{name:'Check for updates'});
 expect(screen.queryByRole('button',{name:'Update and restart'})).toBeNull();
 expect(announcedStatus()).toContain('Restart waits for ServerWorker (Refused: No application update available');
 expect(screen.getByRole('alert').textContent).toContain('Refused: No application update available');
 await fireEvent.focus(button);
 const rows=[...screen.getByRole('tooltip').querySelectorAll('.worker-row')].map(row=>row.textContent);
 expect(rows).toContain('ServerWorkerRefused: No application update available; current version left running');
 // A check that reaches the peer clears the refusal; the peer then reports its own phase.
 api.post.mockResolvedValue({results:[{device_id:'peer',device_name:'ServerWorker',accepted:true,reason:'Request queued'},
  {device_id:'local',device_name:'Current worker',accepted:true,reason:'Already staged'}]});
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,phase:'available',version:'cccccccccccc'}]});
 await fireEvent.click(button);
 expect(api.post).toHaveBeenLastCalledWith('/settings/application-updates',{action:'check'});
 const next=await screen.findByRole('button',{name:'Download update'});
 expect(announcedStatus()).not.toContain('Refused');
});
it('counts a worker with a queued request it has not taken yet as preparing', async()=>{
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},{...peer,phase:'idle',version:null,request_pending:true}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Downloading update'});
 expect(button.getAttribute('aria-disabled')).toBe('true');
 expect(announcedStatus()).toContain('ServerWorker: Request queued; waiting for the updater');
 expect(screen.queryByRole('button',{name:'Update and restart'})).toBeNull();
});
it('ignores an idle message that claims an update is in progress', async()=>{
 api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'ready'},
  {...peer,phase:'idle',version:null,message:'Application update is running.'},
  {...peer,device_id:'desk',device_name:'Desk',phase:'idle',version:null,message:'Updated version is running.'}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Update and restart'});
 expect(announcedStatus()).toContain('ServerWorker: No update offered');
 expect(announcedStatus()).not.toContain('Application update is running');
 expect(announcedStatus()).toContain('Desk: Updated version is running.');
});

// #1623: a staged desktop offered restart while a peer that had not checked yet sat idle.
const desktopStaged = { ...worker, phase:'ready', version:'b'.repeat(12), running_version:'a'.repeat(40), checked_at: 2_000 };
const idlePeer = { ...worker, device_id:'peer', device_name:'ServerWorker', is_self:false, phase:'idle', version:null, running_version:'a'.repeat(40) };
it.each([
 ['never reported a check', { checked_at: null }, 'Download update'],
 ['checked before the update was found', { checked_at: 1_000 }, 'Download update'],
 ['checked after and found nothing', { checked_at: 3_000 }, 'Update and restart'],
 ['predates checked_at', {}, 'Update and restart'],
])('fallback: an idle peer that %s', async (_name, peer, action) => {
 api.get.mockResolvedValue({ ...state, update_all_workers:true, workers:[desktopStaged, { ...idlePeer, ...peer }] });
 render(DesktopUpdateButton);
 await screen.findByRole('button', { name: action });
});
it('uses the worker’s own role and label when the snapshot carries them', async () => {
 api.get.mockResolvedValue({ ...state, update_all_workers:true, workers:[
  { ...desktopStaged, role:'staged', label:'Staged, awaiting restart' },
  // The server's verdict wins even where the fallback would read it differently.
  { ...idlePeer, checked_at: 3_000, role:'available', label:'Not checked yet; will check and download' },
 ] });
 render(DesktopUpdateButton);
 const button = await screen.findByRole('button', { name: 'Download update' });
 expect(announcedStatus()).toContain('ServerWorker: Not checked yet; will check and download');
 await fireEvent.click(button);
 await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action:'download', ...to(['peer']) }));
});

// #1623: the sidebar's More menu offers a manual check through the button.
describe('manual check from the host', () => {
 const idle = { ...state, workers:[{ ...worker, phase:'idle', version:null }] };
 const canCheck = () => screen.getByTestId('can-check').textContent;
 it('tells the host a check makes sense only while updates are allowed', async () => {
  api.get.mockResolvedValue(idle);
  render(DesktopUpdateButtonHarness);
  await waitFor(() => expect(canCheck()).toBe('yes'));
  cleanup();
  api.get.mockResolvedValue({ ...idle, allow_updates:false });
  render(DesktopUpdateButtonHarness);
  await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2));
  expect(canCheck()).toBe('no');
 });
 it('never offers the check from an agent preview', async () => {
  updateAuth.current.status.preview_access = true;
  render(DesktopUpdateButtonHarness);
  await Promise.resolve();
  expect(canCheck()).toBe('no');
  expect(api.get).not.toHaveBeenCalled();
 });
 it('asks every worker in scope to check and says so', async () => {
  api.get.mockResolvedValue(idle);
  render(DesktopUpdateButtonHarness);
  await waitFor(() => expect(canCheck()).toBe('yes'));
  await fireEvent.click(screen.getByRole('button', { name:'Manual check' }));
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action:'check' }));
  expect(notice.info).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ title:'Checking for updates' }));
 });
 it('checks while a worker is downloading; only that worker declines', async () => {
  api.get.mockResolvedValue({ ...state, update_all_workers:true, workers:[{ ...worker, phase:'downloading', percent:40 }, { ...peer, phase:'idle', version:null }] });
  render(DesktopUpdateButtonHarness);
  await waitFor(() => expect(canCheck()).toBe('yes'));
  await fireEvent.click(screen.getByRole('button', { name:'Manual check' }));
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action:'check' }));
  expect(notice.info).not.toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ title:'Update in progress' }));
 });
});

// #1818: a restart refused because work is running says why at once.
const busyReceipt = {results:[{device_id:'local',device_name:'Current worker',accepted:false,reason:'Busy with running work: Fix login',
 busy:[{session_id:'s1',title:'Fix login',tasks:['Run tests']}]}]};
it('shows the reason, the running work and both actions when a restart is refused', async () => {
 api.get.mockResolvedValue({...state, workers:[{...worker,phase:'ready'}]});
 api.post.mockResolvedValue(busyReceipt);
 render(DesktopUpdateButton);
 await fireEvent.click(await screen.findByRole('button',{name:'Update and restart'}));
 const panel = await screen.findByRole('dialog',{name:'Work is still running'});
 expect(panel.textContent).toContain('Restart would stop it.');
 expect(panel.textContent).toContain('Fix login');
 expect(panel.textContent).toContain('Run tests');
 expect(notice.warning).toHaveBeenCalledWith(expect.stringContaining('Fix login (Run tests)'),
  expect.objectContaining({title:'Restart is waiting', action:expect.objectContaining({label:'Restart when work finishes'}),
   secondaryAction:expect.objectContaining({label:'Stop running work and restart'})}));
 api.post.mockResolvedValue({results:[{device_name:'Current worker',accepted:true,reason:'Restarts when running work finishes',deferred:true}]});
 await fireEvent.click(screen.getByRole('button',{name:'Restart when work finishes'}));
 expect(api.post).toHaveBeenLastCalledWith('/settings/application-updates',{action:'install',mode:'when_idle',...to(['local'])});
 await waitFor(()=>expect(notice.info).toHaveBeenCalledWith('Restarts when running work finishes.',expect.objectContaining({title:'Restart scheduled'})));
 expect(screen.queryByRole('dialog')).toBeNull();
});
it('stops the running work and restarts from the bell action', async () => {
 api.get.mockResolvedValue({...state, workers:[{...worker,phase:'ready'}]});
 api.post.mockResolvedValue(busyReceipt);
 render(DesktopUpdateButton);
 await fireEvent.click(await screen.findByRole('button',{name:'Update and restart'}));
 await waitFor(()=>expect(notice.warning).toHaveBeenCalled());
 api.post.mockResolvedValue({results:[{device_name:'Current worker',accepted:true,reason:'Stopping running work, then restarting'}]});
 notice.warning.mock.calls.at(-1)![1].secondaryAction.onClick();
 await waitFor(()=>expect(api.post).toHaveBeenLastCalledWith('/settings/application-updates',{action:'install',mode:'stop',...to(['local'])}));
});

// A failed desktop update that only the latest installer can finish says so,
// links the installer, and never retries in the app (remedy from update_workers.py).
const NO_BUILD='No healthy source build is available. Install the latest AI Shuffle installer to recover. Previous files and data have been retained.';
it.each([true,false])('offers the latest installer instead of a retry (data kept=%s)', async kept => {
 api.get.mockResolvedValue({...state, workers:[{...worker,phase:'error',version:null,error:NO_BUILD,role:'unknown',label:NO_BUILD,remedy:'installer',data_kept:kept}]});
 const open=vi.spyOn(window,'open').mockReturnValue(null);
 try {
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Update needs the latest installer'}));
  const panel=await screen.findByRole('dialog',{name:'Update needs the latest installer'});
  expect(panel.textContent).toContain('This update cannot finish inside the app.');
  expect(panel.textContent).toContain(NO_BUILD);
  expect(panel.textContent?.includes('Your data is kept as it was before the update.')).toBe(kept);
  const link=screen.getByRole('link',{name:'Download the latest installer'});
  expect(link.getAttribute('href')).toBe('https://hobbycoders.com/ai-shuffle/downloads');
  expect(link.getAttribute('target')).toBe('_blank');
  expect(api.post).not.toHaveBeenCalled();
  // The desktop's ready notification asks the shared control; it opens the same panel.
  await fireEvent.click(screen.getByRole('button',{name:'Not now'}));
  window.dispatchEvent(new Event('application-update-request'));
  await screen.findByRole('dialog',{name:'Update needs the latest installer'});
  expect(api.post).not.toHaveBeenCalled();
  expect(open).not.toHaveBeenCalled();
 } finally { open.mockRestore(); }
});
// A failed first start whose installer is not newer than the running version
// (remedy null from update_workers.py): no dead-end installer link, a retry instead.
const FAILED_START='This revision failed to start. Check again after a newer update. Previous files and data have been retained.';
it('offers a retry, not the installer, when the installer would reinstall the same version', async () => {
 api.get.mockResolvedValue({...state, workers:[{...worker,phase:'error',version:null,error:FAILED_START,role:'unknown',label:FAILED_START,remedy:null,data_kept:false}]});
 render(DesktopUpdateButton);
 const button=await screen.findByRole('button',{name:'Check for updates'});
 expect(announcedStatus()).toContain(FAILED_START);
 expect(screen.queryByRole('button',{name:'Update needs the latest installer'})).toBeNull();
 await fireEvent.click(button);
 await waitFor(()=>expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',{action:'check'}));
 expect(screen.queryByRole('link',{name:'Download the latest installer'})).toBeNull();
});

// #344: restart waiting state, aggregate outcome and not-sent receipts.
describe('restart waiting state', () => {
 const svc = {session_id:'s1',title:'Fix login',kind:'service',task_id:'t1',label:'npm run preview -- --port 5173',port:5173,
  started_at:'2026-10-21T13:02:00Z',live:true,liveness:'live',running_turn:false,turn_ended_at:'2026-10-21T13:10:00Z',
  stop_will_stop:true,monitor_serving_idle_seconds:0,idle_stop_at:null};
 const ready = {...worker,phase:'ready',staged_version:'abc123',monitor_serving_idle_seconds:0};
 it('opens what still runs instead of sending a restart that would be refused, then stops it on request', async () => {
  api.get.mockResolvedValue({...state,workers:[{...ready,install_state:'blocked',wait_reason:'running_work',blocked_by:[svc]}]});
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button',{name:'Ready; waiting for running work'});
  expect(announcedStatus()).toContain('Service npm run preview -- --port 5173 still running for Fix login on port 5173');
  await fireEvent.click(button);
  const panel = await screen.findByRole('dialog',{name:'Work is still running'});
  expect(panel.textContent).toContain('Downloaded and ready.');
  expect(panel.textContent).toContain('No known automatic stop time.');
  expect(api.post).not.toHaveBeenCalled();
  expect(screen.queryByRole('button',{name:/force/i})).toBeNull();
  api.post.mockResolvedValue({results:[{device_name:'Current worker',accepted:true,reason:'Stopping running work, then restarting'}]});
  await fireEvent.click(screen.getByRole('button',{name:'Stop running work and restart'}));
  expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',{action:'install',mode:'stop',...to(['local'])});
 });
 it('treats a queued restart as a delivery wait and sends nothing more', async () => {
  api.get.mockResolvedValue({...state,workers:[{...ready,install_state:'queued',wait_reason:'updater_acknowledgement',blocked_by:[]}]});
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button',{name:'Restart requested'});
  expect(announcedStatus()).toContain('Restart requested; waiting for the updater…');
  await fireEvent.click(button);
  expect(api.post).not.toHaveBeenCalled();
 });
 it('shows a scheduled restart with its expiry and cancels the schedule', async () => {
  api.get.mockResolvedValue({...state,workers:[{...ready,install_state:'waiting_for_idle',wait_reason:'running_work',blocked_by:[svc],restart_expires_at:1_800_000_000,deferred:true}]});
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Restarts when work finishes'}));
  const panel = await screen.findByRole('dialog',{name:'Restart scheduled'});
  expect(panel.textContent).toContain('Will restart when running work finishes.');
  expect(panel.textContent).toMatch(/Waits until .+ at most/);
  expect(screen.queryByRole('button',{name:'Restart when work finishes'})).toBeNull();
  await fireEvent.click(screen.getByRole('button',{name:'Cancel schedule'}));
  expect(api.post).toHaveBeenLastCalledWith('/settings/application-updates',{action:'cancel'});
 });
 it('never wears another offer’s notes on a staged build', async () => {
  api.get.mockResolvedValue({...state,workers:[{...ready,version:'b'.repeat(40),staged_version:'a'.repeat(40),install_state:'ready',release:'2.0.0',notes:'- Other offer'}]});
  render(DesktopUpdateButton);
  await fireEvent.focus(await screen.findByRole('button',{name:'Update and restart'}));
  expect(screen.getByRole('tooltip').querySelector('.release-notes')).toBeNull();
 });
});

describe('review fixes (#355)', () => {
 const svc = {session_id:'s1',title:'Fix login',kind:'service',task_id:'t1',label:'npm run preview -- --port 5173',port:5173,live:true,running_turn:false};
 const blockedSnap = {...state,workers:[{...worker,phase:'ready',staged_version:'abc123',install_state:'blocked',wait_reason:'running_work',blocked_by:[svc]}]};
 const stopped = {results:[{device_id:'local',device_name:'Current worker',accepted:true,reason:'Stopping running work, then restarting',install_state:'stopping'}]};
 it('the bell action cannot send a second stop before the next snapshot', async () => {
  api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready'}]});
  api.post.mockResolvedValue(busyReceipt);
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Update and restart'}));
  await waitFor(()=>expect(notice.warning).toHaveBeenCalled());
  await new Promise(r => setTimeout(r, 0));
  api.get.mockReturnValue(new Promise(() => {}));
  api.post.mockResolvedValue({results:[{device_name:'Current worker',accepted:true,reason:'Stopping running work, then restarting'}]});
  const stop = notice.warning.mock.calls.at(-1)![1].secondaryAction.onClick;
  stop();
  await waitFor(()=>expect(api.post).toHaveBeenCalledTimes(2));
  await new Promise(r => setTimeout(r, 0));
  stop();
  await new Promise(r => setTimeout(r, 0));
  expect(api.post).toHaveBeenCalledTimes(2);
 });
 const idleRetained = {...worker,phase:'idle',version:null,staged_version:'abc123',install_state:'unavailable',wait_reason:'updater_idle'};
 it('does not hide a newer offer behind the waiting panel', async () => {
  api.get.mockResolvedValue({...state,workers:[{...worker,phase:'available',version:'b'.repeat(40),install_state:'waiting_for_idle',wait_reason:'running_work',blocked_by:[svc],role:'available',label:'Update available; not downloaded'}]});
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Download update'}));
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',{action:'download',...to(['local'])});
 });
 it('never marks a worker with unknown blockers as verified', async () => {
  api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready',install_state:'blocked',wait_reason:'running_work',blocked_by:null}]});
  render(DesktopUpdateButton);
  await fireEvent.focus(await screen.findByRole('button',{name:'Ready; waiting for running work'}));
  expect(screen.getByRole('tooltip').querySelector('.verified')).toBeNull();
  expect(screen.getByRole('tooltip').textContent).toContain('Running work details are unavailable.');
 });
 it('formats this worker’s server epochs against its own clock', async () => {
  // Pin the browser clock to local noon (#867): near midnight the 60 s expiry
  // lands on the next day and is rightly shown with its date.
  vi.useFakeTimers({toFake:['Date']});
  vi.setSystemTime(new Date(2026,9,29,12,0,0));
  try {
   // The server is 1 h ahead of this browser: its 1 h-from-its-now expiry is "now" here.
   const serverNow = Date.now() / 1000 + 3600;
   api.get.mockResolvedValue({...state,server_time:serverNow,workers:[{...worker,is_self:true,phase:'ready',install_state:'waiting_for_idle',wait_reason:'running_work',
    blocked_by:[svc],restart_expires_at:serverNow + 60}]});
   render(DesktopUpdateButton);
   const button = await screen.findByRole('button',{name:'Restarts when work finishes'});
   const local = new Date(Date.now() + 60_000).toLocaleTimeString(undefined,{hour:'numeric',minute:'2-digit'});
   expect(announcedStatus()).toContain(`Waits until ${local} at most`);
  } finally { vi.useRealTimers(); }
 });
});

describe('check-first fleet (#361)', () => {
 const staged = {...worker,is_self:true,phase:'ready',staged_version:'abc123',install_state:'ready',role:'staged',label:'Staged, awaiting restart'};
 const idle = {...worker,device_id:'desk',device_name:'Desktop',is_self:false,phase:'idle',version:null,staged_version:'abc123',
  install_state:'unavailable',wait_reason:'updater_idle',role:'available',label:'Check for updates before restarting'};
 const mixed = {...state,update_all_workers:true,workers:[staged,idle]};
 const plan = {action:'check',ready:false,available:false,staged:1,held:'Check for updates needed on Desktop; nothing was installed'};
 const svc = {session_id:'s1',title:'Fix login',kind:'service',task_id:'t1',label:'npm run preview',port:5173,live:true,running_turn:false,stop_will_stop:true};
 it.each([['without',undefined],['with',plan]])('one staged and one idle-updater worker %s a server plan: the click checks, never installs', async (_, p) => {
  api.get.mockResolvedValue({...mixed,...(p ? {plan:p} : {})});
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button',{name:'Check for updates'});
  expect(screen.queryByRole('button',{name:'Update and restart'})).toBeNull();
  expect(announcedStatus()).toContain('All online workers: Restart waits for an update check on Desktop. Click to check for updates.');
  expect(announcedStatus()).toContain('Desktop: Check for updates before restarting');
  await fireEvent.click(button);
  await waitFor(()=>expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',{action:'check'}));
  expect(notice.info).toHaveBeenCalledWith(expect.any(String),expect.objectContaining({title:'Checking for updates'}));
 });
 it('shows the server’s held text when it sends a check instead of an install', async () => {
  // This view still thinks every worker is staged; the server knows better.
  api.get.mockResolvedValue({...mixed,workers:[staged,{...staged,device_id:'desk',device_name:'Desktop',is_self:false}]});
  api.post.mockResolvedValue({scope:'all',sent:'check',held:'Check for updates needed on Desktop; nothing was installed',
   results:[{device_id:'desk',device_name:'Desktop',accepted:true,reason:'Check queued'}]});
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Update and restart'}));
  await waitFor(()=>expect(notice.warning).toHaveBeenCalledWith('Check for updates needed on Desktop; nothing was installed. Checking for updates first.',
   expect.objectContaining({title:'Restart held'})));
  // Nothing restarts: never "waiting on startup".
  expect(screen.queryByRole('button',{name:'Waiting on all workers to finish startup'})).toBeNull();
  await waitFor(()=>expect(announcedStatus()).toContain('Last request: Check for updates needed on Desktop; nothing was installed'));
 });
 it('a restart waiting on running work offers the check, not stop or restart, while a worker must check first', async () => {
  api.get.mockResolvedValue({...mixed,workers:[{...staged,install_state:'blocked',wait_reason:'running_work',blocked_by:[svc]},idle],plan});
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Ready; waiting for running work'}));
  const dialog = screen.getByRole('dialog');
  expect(dialog.textContent).toContain('Restart waits for an update check on Desktop.');
  expect(screen.queryByRole('button',{name:'Stop running work and restart'})).toBeNull();
  expect(screen.queryByRole('button',{name:'Restart when work finishes'})).toBeNull();
  // Stop is not offered, so the service does not say what Stop would do.
  expect(dialog.textContent).not.toContain('Stopping running work stops it.');
  await fireEvent.click(screen.getByRole('button',{name:'Check for updates'}));
  await waitFor(()=>expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates',{action:'check'}));
 });
});

describe('aggregate outcome', () => {
 const skipped = {device_id:'local',device_name:'Current worker',status:'skipped',message:'Busy with running work: Fix login'};
 it('a legacy all-skipped error reads as a refusal too', async () => {
  api.get.mockResolvedValue({...state,workers:[{...worker,phase:'ready'}],operation:{id:'op',phase:'error',workers:[skipped]}});
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button',{name:'Update and restart'});
  expect(announcedStatus()).toContain('Restart was not started: Current worker: Busy with running work: Fix login.');
 });
 it('partial: names who was left behind and never celebrates', async () => {
  vi.useFakeTimers();
  try {
   api.get.mockResolvedValue({...state,update_all_workers:true,workers:[{...worker,phase:'idle',version:null}],server_time:1_000_030,
    operation:{id:'op',phase:'complete',outcome:'partial',completed_at:1_000_000,
     refused_workers:[{device_id:'local',device_name:'Current worker',reason:'Busy with running work: Fix login'}],
     workers:[{device_id:'peer',device_name:'Peer',status:'verified',message:'Updated and verified'},skipped]}});
   render(DesktopUpdateButton);await vi.advanceTimersByTimeAsync(0);
   expect(document.querySelector('.complete')).toBeNull();
   expect(notice.warning).toHaveBeenCalledWith('Update finished on some workers. Not restarted: Current worker: Busy with running work: Fix login.',expect.objectContaining({title:'Update finished on some workers'}));
   const button = screen.getByRole('button',{name:'Update finished on some workers'});
   expect(announcedStatus()).toContain('Update finished on some workers. Not restarted: Current worker');
   await vi.advanceTimersByTimeAsync(2500);
   expect(screen.queryByRole('button',{name:'Update complete'})).toBeNull();
   await fireEvent.click(button);
   const panel = screen.getByRole('dialog',{name:'Update finished on some workers'});
   expect(panel.textContent).toContain('Not restarted:');
   await fireEvent.click(screen.getByRole('button',{name:'Close'}));
   await vi.advanceTimersByTimeAsync(0);
   expect(screen.queryByRole('button')).toBeNull();
  } finally { cleanup();vi.useRealTimers(); }
 });
});

describe('only the workers that need it', () => {
 const work = [{ session_id: 's1', title: 'Fix login', kind: 'turn', live: true }];
 const current = { ...worker, device_name: 'Studio', phase: 'idle', version: null, checked_at: 5, role: 'excluded', label: 'Already up to date', install_state: 'idle', providers: [] };
 const behind = { ...worker, device_id: 'peer', device_name: 'Laptop', role: 'available', label: 'Update available; not downloaded', providers: [] };
 const claude = { provider: 'claude', name: 'Claude Code', installed_version: '2.1.3', latest_version: '2.1.9', state: 'available', message: null };
 const all = (...workers: object[]) => ({ allow_updates: true, update_all_workers: true, workers });
 const refresh = () => window.dispatchEvent(new Event('application-update-policy'));

 it('names the one outdated worker and folds the others into one line', async () => {
  api.get.mockResolvedValue(all(current, behind));
  render(DesktopUpdateButton);
  await fireEvent.focus(await screen.findByRole('button', { name: 'Download update' }));
  const tip = await screen.findByRole('tooltip');
  expect(tip.querySelectorAll('.worker-row')).toHaveLength(1);
  expect(tip.textContent).toContain('Up to date: Studio');
  expect(announcedStatus()).toMatch(/^Laptop: /);
 });

 it('never offers to stop work on a worker that had nothing to install', async () => {
  // The answer of an older worker: up to date, refused, and still listing its running work.
  api.get.mockResolvedValue(all({ ...current, blocked_by: work }, { ...behind, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart' }));
  api.post.mockResolvedValue({ results: [
   { device_id: 'local', device_name: 'Studio', accepted: false, reason: 'No staged update; current version left running', install_state: 'idle', blocked_by: work },
   { device_id: 'peer', device_name: 'Laptop', accepted: true, reason: 'Request queued' }] });
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button', { name: 'Update and restart' }));
  await waitFor(() => expect(api.post).toHaveBeenCalledOnce());
  await waitFor(() => expect(screen.queryByText(/Fix login/)).toBeNull());
  expect(screen.queryByRole('button', { name: /Stop/ })).toBeNull();
 });

 it('updates providers from the same button and says once how it ended', async () => {
  api.get.mockResolvedValue(all({ ...current, providers: [claude] }));
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button', { name: 'Update Claude Code' });
  await fireEvent.focus(button);
  expect((await screen.findByRole('tooltip')).textContent).toMatch(/Claude Code\s*2\.1\.3 → 2\.1\.9/);
  await fireEvent.click(button);
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action: 'update-providers', ...to([], ['local']) }));
  api.get.mockResolvedValue(all({ ...current, providers: [{ ...claude, state: 'updating' }] }));
  refresh();
  // The app's own download is the longer story while both run.
  api.get.mockResolvedValue(all({ ...current, providers: [{ ...claude, state: 'updating' }] }, { ...behind, phase: 'downloading', role: 'preparing', label: 'Building frontend…' }));
  refresh();
  expect(await screen.findByRole('button', { name: 'Downloading update' })).toBeTruthy();
  api.get.mockResolvedValue(all({ ...current, providers: [{ ...claude, state: 'updating' }] }));
  refresh();
  expect((await screen.findByRole('button', { name: 'Updating Claude Code…' })).getAttribute('aria-disabled')).toBe('true');
  api.get.mockResolvedValue(all({ ...current, providers: [{ ...claude, state: 'updated', message: 'Claude Code updated from 2.1.3 to 2.1.9.' }] }));
  refresh();
  await waitFor(() => expect(notice.success).toHaveBeenCalledExactlyOnceWith('Studio: Claude Code updated from 2.1.3 to 2.1.9.', expect.anything()));
  // It ends like an app update: a moment of "Update complete", then the button goes away.
  expect(screen.getByRole('button', { name: 'Update complete' })).toBeTruthy();
  expect(announcedStatus()).toContain('Studio: Already up to date');
  await waitFor(() => expect(screen.queryByRole('button')).toBeNull(), { timeout: 3500 });
 });

 it('never says it downloads an update for a provider update or a check', async () => {
  let answer = (_: unknown) => {};
  api.get.mockResolvedValue(all(current, { ...behind, phase: 'idle', role: 'excluded', label: 'Already up to date', providers: [claude] }));
  api.post.mockImplementation(() => new Promise(resolve => { answer = resolve; }));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button', { name: 'Update Claude Code' }));
  expect(screen.getByRole('button', { name: 'Updating Claude Code…' })).toBeTruthy();
  answer({ results: [] });
  cleanup();
  // A desktop worker names no version while it checks.
  api.get.mockResolvedValue(all({ ...current, phase: 'checking', role: 'preparing', label: 'Checking for updates…' }));
  render(DesktopUpdateButton);
  expect(await screen.findByRole('button', { name: 'Checking for updates' })).toBeTruthy();
 });

 it('names the workers a restart waits on when the others were not part of it', async () => {
  api.get.mockResolvedValue({ ...all(current, { ...behind, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart' }),
   operation: { id: 'i1', phase: 'waiting', workers: [{ device_id: 'peer', device_name: 'Laptop', status: 'waiting', message: 'Waiting for startup…' }] } });
  render(DesktopUpdateButton);
  expect(await screen.findByRole('button', { name: 'Waiting for Laptop to finish startup' })).toBeTruthy();
 });

 it('offers a failed provider update again and works while app updates are off', async () => {
  api.get.mockResolvedValue({ ...all({ ...current, providers: [{ ...claude, state: 'failed', message: 'Claude Code installation or update failed.' }] }, { ...current, device_id: 'peer', device_name: 'Laptop' }), allow_updates: false });
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button', { name: /Retry Claude Code update/ });
  expect(announcedStatus()).toMatch(/^Studio: Claude Code installation or update failed\. /);
  await fireEvent.click(button);
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action: 'update-providers', ...to([], ['local']) }));
 });

 it('updates a staged worker’s provider before its restart, even while work runs there', async () => {
  const staged = { ...behind, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart', install_state: 'blocked', wait_reason: 'running_work', blocked_by: work };
  api.get.mockResolvedValue(all(current, { ...staged, providers: [claude] }));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button', { name: 'Update Claude Code' }));
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action: 'update-providers', ...to([], ['peer']) }));
  expect(screen.queryByRole('button', { name: /Stop/ })).toBeNull();
 });

 it('downloads for another worker first when a staged one is busy', async () => {
  const staged = { ...behind, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart', install_state: 'blocked', wait_reason: 'running_work', blocked_by: work };
  api.get.mockResolvedValue(all({ ...current, phase: 'available', role: 'available', version: 'bbbb', label: 'Update available; not downloaded' }, staged));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button', { name: 'Download update' }));
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action: 'download', ...to(['local']) }));
  expect(screen.queryByRole('button', { name: /Stop|Restart when/ })).toBeNull();
 });

 it('retries only the provider from the installer panel, also with an update staged', async () => {
  api.get.mockResolvedValue(all({ ...current, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart', remedy: 'installer', installer_recommended: true, error: 'No restore point',
   providers: [{ ...claude, state: 'failed', message: 'Network down' }] }));
  render(DesktopUpdateButton);
  await waitFor(() => expect(screen.queryAllByRole('button').length).toBeGreaterThan(0));
  await fireEvent.click(screen.getAllByRole('button')[0]);
  await fireEvent.click(await screen.findByRole('button', { name: 'Update Claude Code' }));
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action: 'update-providers', ...to([], ['local']) }));
 });

 it('shows why a container update failed, with roles or without', async () => {
  const failed = { ...current, role: undefined, label: undefined, phase: 'error', error: 'Build failed', version: 'aaaa', running_version: 'aaaa', channel: 'nightly', checked_at: 12 };
  const found = { ...behind, role: undefined, label: undefined, phase: 'ready', version: 'bbbb', running_version: 'aaaa', channel: 'nightly', checked_at: 9 };
  api.get.mockResolvedValue(all(failed, found));
  render(DesktopUpdateButton);
  expect(await screen.findByRole('button', { name: 'Download update' })).toBeTruthy();
  expect(announcedStatus()).toContain('Build failed');
  api.get.mockResolvedValue(all(failed));
  refresh();
  expect(await screen.findByRole('button', { name: 'Check for updates' })).toBeTruthy();
  expect(announcedStatus()).toContain('Build failed');
 });

 it.each([
  ['a failed check', { phase: 'error', role: 'unknown', label: 'Feed unreachable', error: 'Feed unreachable', version: 'bbbb', running_version: 'bbbb' }, 'Feed unreachable'],
  ['no answer', { phase: 'unknown', supported: false, role: 'unknown', label: 'Status unavailable' }, 'Status unavailable']
 ])('offers a check, not a restart the server refuses, while %s holds it', async (_name, other, why) => {
  const staged = { ...behind, version: 'bbbb', running_version: 'aaaa', phase: 'ready', role: 'staged', label: 'Staged, awaiting restart', install_state: 'blocked', wait_reason: 'running_work', blocked_by: work };
  api.get.mockResolvedValue({ ...all({ ...current, ...other }, staged), plan: { action: 'check', ready: false, held: `Restart waits for Studio (${why}).` } });
  render(DesktopUpdateButton);
  await fireEvent.click((await screen.findAllByRole('button'))[0]);
  const panel = await screen.findByRole('dialog');
  expect(panel.textContent).toContain(`Restart waits for Studio (${why}).`);
  expect(screen.queryByRole('button', { name: /^Stop|^Restart when/ })).toBeNull();
  await fireEvent.click([...panel.querySelectorAll('button')].find(b => b.textContent === 'Check for updates')!);
  await waitFor(() => expect(api.post).toHaveBeenCalledExactlyOnceWith('/settings/application-updates', { action: 'check' }));
 });

 it('links the installer instead of a check that cannot help', async () => {
  const staged = { ...behind, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart', install_state: 'blocked', wait_reason: 'running_work', blocked_by: work };
  const old = { ...current, phase: 'error', role: 'unknown', label: 'Launcher too old', error: 'Launcher too old', remedy: 'installer' };
  api.get.mockResolvedValue({ ...all(old, staged), plan: { action: 'check', ready: false } });
  render(DesktopUpdateButton);
  await fireEvent.click((await screen.findAllByRole('button'))[0]);
  const panel = await screen.findByRole('dialog');
  expect([...panel.querySelectorAll('a.panel-primary')]).toHaveLength(1);
  expect([...panel.querySelectorAll('button')].map(b => b.textContent)).toEqual(['Close']);
  expect(api.post).not.toHaveBeenCalled();
 });

 it('says a scheduled restart still happens while another worker is unknown', async () => {
  const scheduled = { ...behind, phase: 'ready', role: 'staged', label: 'Restarts when work finishes', deferred: true, install_state: 'waiting_for_idle', wait_reason: 'running_work', blocked_by: work };
  api.get.mockResolvedValue({ ...all({ ...current, phase: 'unknown', supported: false, role: 'unknown', label: 'Status unavailable' }, scheduled), plan: { action: 'check', ready: false } });
  render(DesktopUpdateButton);
  const button = (await screen.findAllByRole('button'))[0];
  await fireEvent.focus(button);
  for (const said of [announcedStatus(), (await screen.findByRole('tooltip')).textContent]) {
   expect(said).toContain('The scheduled restart still happens when its work finishes.');
   expect(said).not.toContain('Restart waits for');
  }
  await fireEvent.click(button);
  const panel = await screen.findByRole('dialog');
  expect(panel.textContent).toContain('The scheduled restart still happens when its work finishes. Restarting sooner waits for Studio (Status unavailable).');
  expect(panel.textContent).not.toContain('Restart waits for');
  expect([...panel.querySelectorAll('button')].map(b => b.textContent)).toContain('Cancel schedule');
  expect(screen.queryByRole('button', { name: /^Stop/ })).toBeNull();
 });

 it('counts a container as current only once it read the feed', async () => {
  // An older server sends no roles; the container names its running version while idle.
  const container = { ...current, role: undefined, label: undefined, version: 'aaaa', running_version: 'aaaa', channel: 'nightly', checked_at: 5 };
  const found = { ...behind, role: undefined, label: undefined, phase: 'ready', version: 'bbbb', running_version: 'aaaa', channel: 'nightly', checked_at: 9 };
  api.get.mockResolvedValue(all(container, found));
  render(DesktopUpdateButton);
  await fireEvent.focus(await screen.findByRole('button', { name: 'Download update' }));
  expect((await screen.findByRole('tooltip')).textContent).toContain('Not checked yet; will check and download');
 });

 it('does not report a worker whose first status read is still on its way', async () => {
  api.get.mockResolvedValue(all({ ...current, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart' },
   { ...behind, phase: 'unknown', role: 'unknown', label: 'Checking worker status…', reading: true }));
  render(DesktopUpdateButton);
  await waitFor(() => expect(api.get).toHaveBeenCalled());
  await new Promise(done => setTimeout(done));
  expect(screen.queryByRole('button')).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
  api.get.mockResolvedValue(all({ ...current, phase: 'ready', role: 'staged', label: 'Staged, awaiting restart' }, { ...current, device_id: 'peer', device_name: 'Laptop' }));
  refresh();
  expect(await screen.findByRole('button', { name: 'Update and restart' })).toBeTruthy();
 });
});

it('stays busy after a click until a status read made after it lands', async () => {
 render(DesktopUpdateButton);
 const button = await screen.findByRole('button', { name: 'Download update' });
 // A read already on its way when the click happens answers with the state before it.
 let before!: (value: unknown) => void, after!: (value: unknown) => void;
 api.get.mockImplementationOnce(() => new Promise(done => { before = done; }))
  .mockImplementationOnce(() => new Promise(done => { after = done; }));
 window.dispatchEvent(new Event('application-update-policy'));
 await fireEvent.click(button);
 await waitFor(() => expect(api.post).toHaveBeenCalledOnce());
 before(state);
 await waitFor(() => expect(after).toBeTypeOf('function'));
 expect(button.getAttribute('aria-disabled')).toBe('true');
 after({ ...state, workers: [{ ...worker, phase: 'ready' }] });
 expect(await screen.findByRole('button', { name: 'Update and restart' })).toBeTruthy();
});

describe('a press acts on what was shown', () => {
 const claude = {provider:'claude',name:'Claude Code',installed_version:'2.1.3',latest_version:'2.1.9',state:'available',message:null};
 const self = {...worker,is_self:true,phase:'idle',version:null,checked_at:50};
 const b = {...self,is_self:false,device_id:'peer',device_name:'ServerWorker'};
 const staged = {phase:'ready',version:'bbbbbbbbbbbb',running_version:'a'.repeat(40)};
 const work = {install_state:'blocked',wait_reason:'running_work',staged_version:'bbbbbbbbbbbb',blocked_by:[{session_id:'s',title:'Fix login',kind:'turn',live:true}]};
 const snap = (...workers: unknown[]) => ({...state,update_all_workers:true,workers});
 const refused = {changed:true,sent:null,request_state:'not_sent',reason:'The workers changed. Nothing was sent.',results:[]};
 const posted = () => api.post.mock.calls.map(call => call[1]);

 it('only the provider updates, beside a worker whose check failed', async () => {
  api.get.mockResolvedValue(snap({...self,phase:'error',error:'Update check failed'},{...b,providers:[claude]}));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Update Claude Code'}));
  expect(posted()).toEqual([{action:'update-providers',targets:{app:[],providers:['peer']}}]);
 });
 it('never says it downloads an update meanwhile', async () => {
  api.get.mockResolvedValue(snap(self,{...b,providers:[claude]}));
  render(DesktopUpdateButton);
  let answer = (_: unknown) => {};
  api.post.mockResolvedValue({sent:'update-providers',results:[{device_id:'peer',device_name:'ServerWorker',accepted:true,reason:'Updating Claude Code',providers_only:true}]});
  const button = await screen.findByRole('button',{name:'Update Claude Code'});
  api.get.mockReturnValue(new Promise(resolve => { answer = resolve; }));
  await fireEvent.click(button);
  await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2));
  expect(button.getAttribute('aria-label')).toBe('Updating Claude Code…');
  answer(snap(self,{...b,providers:[claude]}));
 });
 it('sends the workers it showed, and shows the new list when the server says they changed', async () => {
  api.get.mockResolvedValue(snap({...self,...staged,...work},{...b,online:false,supported:false,phase:'unsupported'}));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Ready; waiting for running work'}));
  api.post.mockResolvedValue(refused);
  api.get.mockResolvedValue(snap({...self,...staged,...work},{...b,...staged}));
  await fireEvent.click(await screen.findByRole('button',{name:'Stop running work and restart'}));
  expect(posted()).toEqual([{action:'install',mode:'stop',targets:{app:['local'],providers:[]}}]);
  const panel = await screen.findByRole('dialog',{name:'Work is still running'});
  await waitFor(() => expect(panel.isConnected && panel.textContent || screen.getByRole('dialog').textContent).toContain('The workers changed. Nothing was sent.'));
  expect(screen.getByRole('dialog').textContent).toContain('Also restarts: ServerWorker');
  expect(screen.queryByRole('button',{name:/^Stopping/})).toBeNull();
  await fireEvent.click(screen.getByRole('button',{name:'Restart when work finishes'}));
  expect(posted()[1]).toEqual({action:'install',mode:'when_idle',targets:{app:['local','peer'],providers:[]}});
 });
 it('says so in the panel too when the new worker takes the restart choices away', async () => {
  api.get.mockResolvedValue(snap({...self,...staged,...work}));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Ready; waiting for running work'}));
  api.post.mockResolvedValue(refused);
  api.get.mockResolvedValue(snap({...self,...staged,...work},{...b,phase:'downloading',version:'bbbbbbbbbbbb',running_version:'a'.repeat(40)}));
  await fireEvent.click(await screen.findByRole('button',{name:'Stop running work and restart'}));
  await waitFor(() => expect(screen.getByRole('dialog').textContent).toContain('The workers changed. Nothing was sent.'));
  expect(screen.queryByRole('button',{name:'Stop running work and restart'})).toBeNull();
 });
 it('acts on the workers the notice named, also when it is pressed later', async () => {
  api.get.mockResolvedValue(snap({...self,...staged},{...b,...staged}));
  render(DesktopUpdateButton);
  api.post.mockResolvedValue({results:[{device_id:'peer',device_name:'ServerWorker',accepted:false,reason:'Busy',busy:[{session_id:'s',title:'Fix login',tasks:[]}]}]});
  await fireEvent.click(await screen.findByRole('button',{name:'Update and restart'}));
  await waitFor(() => expect(notice.warning).toHaveBeenCalled());
  const [,options] = notice.warning.mock.calls.at(-1)!;
  options.secondaryAction.onClick();
  await waitFor(() => expect(posted()).toHaveLength(2));
  expect(posted()[1]).toEqual({action:'install',mode:'stop',targets:{app:['peer'],providers:[]}});
 });
 it('says apart from the restart which workers only get a provider update', async () => {
  api.get.mockResolvedValue(snap({...self,...staged},{...b,providers:[claude]}));
  render(DesktopUpdateButton);
  const button = await screen.findByRole('button',{name:'Update and restart'});
  expect(announcedStatus()).toContain('Current worker: Update ready. Click to install and restart. Also updates Claude Code on ServerWorker, without a restart.');
  await fireEvent.click(button);
  expect(posted()).toEqual([{action:'install',targets:{app:['local'],providers:['peer']}}]);
 });
 it('from the desktop notice, restarts no worker this window had not listed', async () => {
  api.get.mockResolvedValue(snap({...self,...staged},{...b,online:false,supported:false,phase:'unsupported'}));
  render(DesktopUpdateButton);
  await screen.findByRole('button',{name:'Update and restart'});
  api.get.mockResolvedValue(snap({...self,...staged},{...b,...staged}));
  window.dispatchEvent(new Event('application-update-request'));
  await waitFor(() => expect(posted()).toEqual([{action:'install',targets:{app:['local'],providers:[]}}]));
 });
 const updated = {...claude,state:'updated'};
 it.each([
  ['whose provider update just ended is not restarted', {providers:[updated]}, {...staged,providers:[updated]}, [], []],
  ['listed for its provider update is not restarted', {providers:[claude]}, {...staged}, [], []],
  ['listed for its restart gets no provider update', {...staged}, {providers:[claude]}, [], []],
  ['listed for its download is not restarted', {...staged,phase:'available'}, {...staged}, [], []],
  ['listed for its restart is', {...staged}, {...staged}, ['peer'], []],
  ['listed for its provider update gets that', {providers:[claude]}, {providers:[claude]}, [], ['peer']]
 ])('from the desktop notice, a worker %s', async (_, then, now, app, providers) => {
  api.get.mockResolvedValue(snap({...self,...staged},{...b,...then}));
  render(DesktopUpdateButton);
  await screen.findByRole('button',{name:/^Update and restart$|^Download update$/});
  api.get.mockResolvedValue(snap({...self,...staged},{...b,...now}));
  window.dispatchEvent(new Event('application-update-request'));
  await waitFor(() => expect(posted()).toEqual([{action:'install',targets:{app:['local',...app],providers}}]));
 });
 const agy = {...claude,provider:'antigravity',name:'Antigravity',state:'failed',message:'Network down'};
 it('names every provider update the workers will run, the failed ones they try again too', async () => {
  api.get.mockResolvedValue(snap({...self,...staged},{...b,providers:[claude,agy]}));
  render(DesktopUpdateButton);
  await screen.findByRole('button',{name:'Update and restart'});
  expect(announcedStatus()).toContain('Also updates Claude Code and Antigravity on ServerWorker, without a restart.');
  cleanup();
  api.get.mockResolvedValue(snap(self,{...b,providers:[claude,agy]}));
  render(DesktopUpdateButton);
  await fireEvent.click(await screen.findByRole('button',{name:'Update Claude Code and Antigravity'}));
  expect(posted()).toEqual([{action:'update-providers',targets:{app:[],providers:['peer']}}]);
 });
 it('never calls a worker that gave no answer up to date', async () => {
  vi.useFakeTimers();
  try {
   api.get.mockResolvedValue(snap(self,b));
   const {component} = render(DesktopUpdateButton);
   await vi.advanceTimersByTimeAsync(0);
   api.post.mockResolvedValue({results:[{device_id:'peer',device_name:'ServerWorker',accepted:true,reason:'Request queued'},{device_id:'local',device_name:'Current worker',accepted:true,reason:'Request queued'}]});
   api.get.mockResolvedValue(snap({...self,checked_at:60},{...b,supported:false,phase:'unknown',reason:'Worker unavailable'}));
   await component.checkForUpdates();
   await vi.advanceTimersByTimeAsync(60_000);
   const said = [...notice.info.mock.calls,...notice.warning.mock.calls].map(call => call[0]).join(' ');
   expect(said).not.toMatch(/every included worker is up to date/i);
   expect(notice.warning).toHaveBeenCalledWith(expect.stringContaining('No answer from ServerWorker'),expect.anything());
  } finally { cleanup(); vi.useRealTimers(); }
 });
 it('names the one worker it waits for, also once that one no longer counts as online', async () => {
  const starting = {...operation,all_workers:true,workers:[{device_id:'peer',device_name:'ServerWorker',status:'waiting',message:'Waiting for startup…'},{device_id:'third',device_name:'Laptop',status:'skipped',message:'Busy'}]};
  api.get.mockResolvedValue({...snap(self,{...b,online:false,supported:false,phase:'unsupported'}),operation:starting});
  render(DesktopUpdateButton);
  expect(await screen.findByRole('button',{name:'Waiting for ServerWorker to finish startup'})).toBeTruthy();
 });
});
