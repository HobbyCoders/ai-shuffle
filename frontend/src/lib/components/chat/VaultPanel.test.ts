import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, fireEvent, within } from '@testing-library/svelte';
import { tick } from 'svelte';
const m = vi.hoisted(() => {
 const api = { get: vi.fn(), post: vi.fn(), delete: vi.fn(), patch: vi.fn(),
  // The session check reads /live metadata; it answers with the row the test set up.
  getShared: vi.fn(async (url: string) => ({ session_meta: { is_remote: false, device_name: null, ...(await api.get(url)) } })) };
 return api;
});
vi.mock('$lib/api/client', () => ({ api: m, getErrorMessage: (e: {detail?: string}) => e.detail ?? 'Unavailable' }));
const accessAuth = vi.hoisted(() => {
 type Status = Record<string, unknown>;
 const listeners = new Set<(state: {status: Status}) => void>();
 const store = {
  current: {status: {preview_access: false} as Status},
  subscribe(fn: (state: {status: Status}) => void) { listeners.add(fn); fn(store.current); return () => { listeners.delete(fn); }; },
  set(status: Status) { store.current = {status}; listeners.forEach(fn => fn(store.current)); },
 };
 return store;
});
vi.mock('$lib/stores/auth.svelte', () => ({auth: accessAuth}));
const settingsNav = vi.hoisted(() => ({openSettings: vi.fn()}));
vi.mock('$lib/settings/navigation.svelte', () => settingsNav);
import VaultPanel from './VaultPanel.svelte';
import VaultTrigger from '../../test-stubs/VaultTrigger.svelte';
import { get } from 'svelte/store';
import { vaultPending, vaultSummary } from '$lib/stores/vault';
import { openHeaderDropdown } from '$lib/stores/header-dropdowns';
import { resourceSync } from '$lib/services/resource-sync';
const empty = () => ({ requests: [], actions: [], grants: [], saved_connections: [], vault_available: false });
let snapshot: ReturnType<typeof empty> | Record<string, unknown>;
const accessCalls = () => m.get.mock.calls.filter(([url]) => url.startsWith('/vault/sessions/'));
const flush = async () => { await vi.advanceTimersByTimeAsync(0); await tick(); };
function hidden(value: boolean) {
 Object.defineProperty(document, 'hidden', { configurable: true, value });
 document.dispatchEvent(new Event('visibilitychange'));
}
beforeEach(() => {
 vi.useFakeTimers(); vi.clearAllMocks(); hidden(false); snapshot = empty(); accessAuth.current = {status: {preview_access: false}};
 m.get.mockImplementation(async (url: string) => url.startsWith('/sessions/') ? { mode: 'code' } : snapshot);
 m.post.mockResolvedValue({}); m.delete.mockResolvedValue({});
 m.patch.mockResolvedValue({updated: true, revoked: 0, host_key_cleared: false});
});
afterEach(() => { cleanup(); resourceSync.clear(); vi.useRealTimers(); });
// The panel and the button that opens it, as ChatView mounts them.
const mount = (props: {sessionId: string}) => { render(VaultTrigger); return render(VaultPanel, props); };
const trigger = () => screen.getByRole('button', {name: /^Vault/});
const openAccess = () => fireEvent.click(trigger());
const panel = () => screen.queryByRole('dialog', {name: 'Vault'});
/** The waiting requests and approvals, inline above the composer. */
const lane = () => screen.queryByRole('group', {name: 'Vault: waiting for you'});

describe('Vault panel above the composer', () => {
 // #1807: a request raised while the chat is open shows IN the chat, and the
 // session is marked as needing the owner, without opening any panel.
 it('shows a request raised in the open chat above the composer and marks the session', async () => {
  mount({sessionId: 's1'});
  await flush();
  expect(lane()).toBeNull();
  snapshot = {...empty(), requests: [{id: 'r1', kind: 'machine', purpose: 'Check the container logs', expires_at: 9999999999}]};
  resourceSync.invalidate(['vault:s1']); await vi.advanceTimersByTimeAsync(100); await tick();
  // Answered in place: the form is there without opening anything.
  expect(lane()!.textContent).toContain('Check the container logs');
  expect(within(lane()!).getByLabelText('Address')).toBeTruthy();
  expect(get(vaultPending).get('s1')).toBe(1);
  expect(panel()).toBeNull();
  // The button's click reaches the window too; it must not close what it opened.
  await openAccess();
  expect(panel()).toBeTruthy();
  expect(trigger().getAttribute('aria-expanded')).toBe('true');
  // The panel lists access; the request stays in the lane, not copied into it.
  expect(within(panel()!).queryByLabelText('Address')).toBeNull();
  snapshot = empty();
  resourceSync.invalidate(['vault:s1']); await vi.advanceTimersByTimeAsync(100); await tick();
  expect(lane()).toBeNull();
  expect(get(vaultPending).has('s1')).toBe(false);
  // Nothing left to show: the panel and its button go away together.
  expect(panel()).toBeNull();
  expect(screen.queryByRole('button', {name: /^Vault/})).toBeNull();
  expect(get(openHeaderDropdown)).toBeNull();
 });
 it('keeps what is typed into an inline request while the panel opens and closes', async () => {
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
  snapshot = {...empty(), requests: [{id:'r1',kind:'machine',purpose:'Check the logs',expires_at:9999999999}]};
  mount({sessionId:'s1'}); await flush();
  await fireEvent.input(screen.getByLabelText('Address'), {target:{value:'10.0.0.2'}});
  await fireEvent.input(screen.getByLabelText('Password'), {target:{value:'test-only-password'}});
  await openAccess(); await flush();
  await fireEvent.click(within(panel()!).getByRole('button', {name:'Close Vault'})); await flush();
  expect((screen.getByLabelText('Password') as HTMLInputElement).value).toBe('test-only-password');
  expect((screen.getByLabelText('Address') as HTMLInputElement).value).toBe('10.0.0.2');
  // The request ending takes the form, and what was typed, with it.
  snapshot = empty();
  resourceSync.invalidate(['vault:s1']); await vi.advanceTimersByTimeAsync(100); await tick();
  expect(screen.queryByLabelText('Password')).toBeNull();
  expect(m.post).not.toHaveBeenCalled();
 });
});

describe('the phone shell, where requests open in the sheet', () => {
 beforeEach(() => { vi.stubEnv('VITE_SHUFFLE_SHELL', 'mobile'); });
 afterEach(() => { vi.unstubAllEnvs(); });
 it('resumes a service setup after the sheet closes without keeping its token or consent', async () => {
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
  snapshot = {...empty(), requests: [{id:'r1',kind:'service',purpose:'Read inventory',expires_at:9999999999,service_provider:'cloudflare',suggested_url:'https://api.cloudflare.com/client/v4'}]};
  mount({sessionId:'s1'}); await flush();
  await openAccess();
  await fireEvent.click(screen.getByRole('button', {name:'Continue to setup'}));
  await fireEvent.click(screen.getByRole('button', {name:'I have a token'}));
  await fireEvent.input(screen.getByLabelText('API key or token'), {target:{value:'test-only-private-token'}});
  await fireEvent.click(screen.getByRole('checkbox', {name:/I approve access/}));
  await fireEvent.click(screen.getByRole('button', {name:'Close Vault'}));
  await flush();
  await openAccess();
  expect((screen.getByLabelText('API key or token') as HTMLInputElement).value).toBe('');
  expect((screen.getByRole('checkbox', {name:/I approve access/}) as HTMLInputElement).checked).toBe(false);
  expect(screen.getByText('https://api.cloudflare.com/client/v4')).toBeTruthy();
  expect(m.post).not.toHaveBeenCalled();
 });
 it('clears a typed SSH password, private key and passphrase whenever the sheet closes', async () => {
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
  snapshot = {...empty(), requests: [{id:'r1',kind:'machine',purpose:'Check the logs',expires_at:9999999999}]};
  mount({sessionId:'s1'}); await flush();
  await openAccess(); await flush();
  await fireEvent.input(screen.getByLabelText('Address'), {target:{value:'10.0.0.2'}});
  await fireEvent.input(screen.getByLabelText('Password'), {target:{value:'test-only-password'}});
  await fireEvent.click(document.body); await flush();
  expect(panel()).toBeNull();
  await openAccess(); await flush();
  expect((screen.getByLabelText('Password') as HTMLInputElement).value).toBe('');
  // Non-secret connection details stay so the owner can carry on.
  expect((screen.getByLabelText('Address') as HTMLInputElement).value).toBe('10.0.0.2');
  await fireEvent.click(screen.getByRole('button', {name:'Use a private key or check the host key'}));
  await fireEvent.click(screen.getByRole('checkbox', {name:/Sign in with a private key/}));
  await fireEvent.input(screen.getByLabelText('Private key'), {target:{value:'test-only-key'}});
  await fireEvent.input(screen.getByLabelText('Key passphrase'), {target:{value:'test-only-passphrase'}});
  await fireEvent.keyDown(document.body, {key:'Escape'}); await flush();
  await openAccess(); await flush();
  expect((screen.getByLabelText('Private key') as HTMLTextAreaElement).value).toBe('');
  expect((screen.getByLabelText('Key passphrase') as HTMLInputElement).value).toBe('');
  expect(m.post).not.toHaveBeenCalled();
 });
});

describe('vault recovery and live invalidations', () => {
 it('does not poll owner-only access or render errors in a session preview', async () => {
  accessAuth.current.status.preview_access = true;
  mount({sessionId: 'preview'}); await flush();
  resourceSync.invalidate(['sessions', 'vault:preview']);
  await vi.advanceTimersByTimeAsync(600_000); hidden(true); hidden(false); await flush();
  expect(m.get).not.toHaveBeenCalled();
  expect(screen.queryByRole('alert')).toBeNull();
 });
 it.each(['code', 'chat', 'voice', null])('shows a remote %s session\'s owner-side requests through this worker', async (mode) => {
  m.get.mockImplementation(async (url: string) => url.startsWith('/sessions/') ? {mode, is_remote: true, device_name: 'Owner PC'} : snapshot);
  snapshot = {...empty(), vault_available: true,
   requests: [{id: 'r1', kind: 'folder', purpose: 'Read the notes', expires_at: 9999999999}],
   saved_connections: [{id: 'c1', label: 'NAS', target: 'root@10.0.0.2:22', fingerprint: '', kind: 'machine'}]};
  mount({sessionId: 'remote'}); await flush();
  expect(accessCalls().map(([url]) => url)).toEqual(['/vault/sessions/remote']);
  await fireEvent.click(trigger());
  expect(screen.getByText('Folder on Owner PC')).toBeTruthy();
  expect(screen.getByText(/Encrypted on Owner PC/)).toBeTruthy();
  // The owner's change notice arrives as a scoped invalidation on this worker.
  resourceSync.invalidate(['vault:remote']); await vi.advanceTimersByTimeAsync(100);
  expect(accessCalls()).toHaveLength(2);
 });
 it('rechecks where access lives when a session moves between devices', async () => {
  let remote = true;
  m.get.mockImplementation(async (url: string) => url.startsWith('/sessions/') ? {mode: 'code', is_remote: remote, device_name: remote ? 'Owner PC' : null} : snapshot);
  snapshot = {...empty(), vault_available: true, saved_connections: [{id: 'c1', label: 'NAS', target: 'root@10.0.0.2:22', fingerprint: ''}]};
  mount({sessionId: 's1'}); await flush();
  expect(accessCalls()).toHaveLength(1);
  expect(screen.getByText(/Encrypted on Owner PC/)).toBeTruthy();
  remote = false;
  snapshot = {...empty(), grants:[{id:'g1',label:'Local folder',kind:'folder',target:'folder',expires_at:9999999999,writable:false}]};
  resourceSync.invalidate(['sessions']); await vi.advanceTimersByTimeAsync(100); await tick();
  expect(accessCalls()).toHaveLength(2);
  expect(screen.getByText('Local folder')).toBeTruthy();
  expect(screen.queryByText(/Encrypted on Owner PC/)).toBeNull();
  remote = true;
  snapshot = empty();
  resourceSync.invalidate(['sessions']); await vi.advanceTimersByTimeAsync(100); await tick();
  expect(accessCalls()).toHaveLength(3);
  expect(screen.queryByText('Local folder')).toBeNull();
 });
 it('shows an API request approval with its method, path and body, and the service grant scope', async () => {
  snapshot = {...empty(),
   grants: [{id: 'g1', label: 'Inventory', kind: 'service', target: 'https://api.example.com/v1', expires_at: 9999999999, writable: true, fingerprint: ''}],
   actions: [{id: 'a1', grant_id: 'g1', operation: 'http', arguments: {method: 'POST', path: '/items', body: '{"n":1}', content_type: 'application/json'}, expires_at: 9999999999}]};
  mount({sessionId: 's1'}); await flush();
  const card = within(lane()!).getByRole('region', {name: 'One-time approval'});
  expect(within(card).getByText('Send this to Inventory?')).toBeTruthy();
  expect(within(card).getByText('Once, to https://api.example.com/v1')).toBeTruthy();
  expect(within(card).getByRole('button', {name: 'Send once'})).toBeTruthy();
  const pre = card.querySelector('pre.pa-mono')!;
  expect(pre.textContent).toBe('POST /items\napplication/json\n\n{"n":1}');
  expect(within(card).getByText(/sent with the sign-in attached; the agent never sees the token or password/)).toBeTruthy();
  await fireEvent.click(trigger());
  expect(within(panel()!).getByText(/HTTPS API · changes follow session permission mode/)).toBeTruthy();
  await fireEvent.click(within(card).getByRole('button', {name: 'Deny'})); await flush();
  expect(m.post).toHaveBeenCalledWith('/vault/sessions/s1/actions/a1', {allow: false});
 });
 it('does not fetch private state for an unsupported persisted mode', async () => {
  m.get.mockResolvedValue({mode:'unsupported'});
  render(VaultPanel,{sessionId:'s1'}); await flush();
  await vi.advanceTimersByTimeAsync(300_000);
  expect(m.get).toHaveBeenCalledTimes(1); expect(accessCalls()).toHaveLength(0);
 });
 it('stops on persistent denial and retries on reconnect without bypassing authorization', async () => {
  m.get.mockImplementation(async (url: string) => {
   if (url.startsWith('/sessions/')) return { mode: 'chat' };
   throw { status: 403, detail: 'Denied' };
  });
  mount({sessionId: 's1'}); await flush();
  await fireEvent.click(trigger());
  expect(screen.getByRole('alert').textContent).toBe('Denied');
  await vi.advanceTimersByTimeAsync(3_600_000); expect(accessCalls()).toHaveLength(1);
  m.get.mockResolvedValue(empty());
  window.dispatchEvent(new Event('online')); await vi.advanceTimersByTimeAsync(100); await tick();
  expect(accessCalls()).toHaveLength(2);
  expect(screen.queryByRole('alert')).toBeNull();
 });
});

describe('a subagent’s Vault in its main chat', () => {
 const fromChild = {session_id: 'child', subagent: 'Review PR #1837'};
 it('labels who asks and sends every answer to the subagent’s session', async () => {
  snapshot = {...empty(),
   requests: [{id: 'r1', kind: 'machine', purpose: 'Check the CI runner', expires_at: 9999999999, ...fromChild}],
   grants: [{id: 'g1', label: 'Runner', kind: 'machine', target: 'ci@10.0.0.9:22', expires_at: 9999999999, writable: true, ...fromChild}],
   actions: [{id: 'a1', grant_id: 'g1', operation: 'command', arguments: {command: 'uptime'}, expires_at: 9999999999, ...fromChild}]};
  mount({sessionId: 'main'});
  await flush();
  // Above the composer: the subagent is named on each waiting item.
  const waiting = lane()!;
  expect(within(waiting).getAllByText((_, el) => el?.classList.contains('pa-from') ?? false)).toHaveLength(2);
  expect(waiting.textContent).toContain('Asked by subagent Review PR #1837');
  expect(get(vaultPending).get('main')).toBe(2);
  expect(get(vaultSummary)!.items!.map(item => item.subagent)).toEqual(['Review PR #1837', 'Review PR #1837']);
  await fireEvent.click(within(waiting).getByRole('button', {name: 'Run once'})); await flush();
  expect(m.post).toHaveBeenCalledWith('/vault/sessions/child/actions/a1', {allow: true});
  await fireEvent.click(within(lane()!).getByRole('button', {name: 'Decline'})); await flush();
  expect(m.delete).toHaveBeenCalledWith('/vault/sessions/child/requests/r1');
  await openAccess(); await flush();
  expect(panel()!.textContent).toContain('Subagent Review PR #1837 · Remote commands');
  await fireEvent.click(within(panel()!).getByRole('button', {name: 'Revoke Runner'}));
  await fireEvent.click(within(panel()!).getByRole('button', {name: 'Revoke'})); await flush();
  expect(m.delete).toHaveBeenCalledWith('/vault/sessions/child/grants/g1');
  // Nothing was sent to the main chat's own endpoints.
  expect([...m.post.mock.calls, ...m.delete.mock.calls].some(([url]) => String(url).startsWith('/vault/sessions/main/'))).toBe(false);
 });
});

// Only a mirrored chat edits saved sign-ins in the panel: they live on the
// device it runs on, which this worker's Settings cannot reach. A local chat
// links to Settings › Vault instead (covered above).
describe('editing a saved sign-in of a mirrored chat inline', () => {
 const machine = {id: 'c'.repeat(32), label: 'NAS', kind: 'machine', target: 'root@10.0.0.2:22', fingerprint: 'SHA256:' + 'a'.repeat(43),
  host: '10.0.0.2', port: 22, username: 'root', uses_key: false};
 const service = {id: 'd'.repeat(32), label: 'Home API', kind: 'service', target: 'https://10.0.0.5/api', fingerprint: '',
  writable: false, auth_header: 'Authorization', auth_scheme: 'Bearer'};
 const endpoint = (id: string) => `/vault/sessions/s1/saved/${id}`;
 const row = (label: string) => screen.getByRole('list', {name: 'Saved sign-ins'}).querySelectorAll('li')[
  [...screen.getByRole('list', {name: 'Saved sign-ins'}).querySelectorAll('li')].findIndex(li => li.textContent?.includes(label))] as HTMLElement;
 async function openEditor(label: string) {
  mount({sessionId: 's1'}); await flush();
  await openAccess(); await flush();
  await fireEvent.click(screen.getByRole('button', {name: `Edit ${label}`})); await flush();
  return within(row(label));
 }
 // What each PATCH carried when it was sent: the component blanks typed
 // secrets in the request body as soon as the request settles.
 let sent: Record<string, unknown>[] = [];
 let reply: () => Promise<unknown> = async () => ({updated: true, revoked: 0, host_key_cleared: false});
 const lastSent = () => sent[sent.length - 1];
 beforeEach(() => {
  sent = [];
  reply = async () => ({updated: true, revoked: 0, host_key_cleared: false});
  m.patch.mockImplementation(async (_path: string, body: Record<string, unknown>) => { sent.push({...body}); return reply(); });
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
  snapshot = {...empty(), vault_available: true, saved_connections: [machine, service]};
  m.get.mockImplementation(async (url: string) => url.startsWith('/sessions/') ? {mode: 'code', is_remote: true, device_name: 'Owner PC'} : snapshot);
 });
 it('expands the row into a form with the details but never a secret, and sends only what changed', async () => {
  const form = await openEditor('NAS');
  // Inline in the same row of the same panel, not a nested dialog.
  expect(screen.getAllByRole('dialog')).toHaveLength(1);
  expect(within(row('NAS')).getByRole('form', {name: 'Edit NAS'})).toBeTruthy();
  expect(within(row('NAS')).queryByRole('button', {name: 'Remove NAS'})).toBeNull();
  expect(screen.getByText('Saved sign-ins on Owner PC')).toBeTruthy();
  // This worker's Settings manages them as well: saved sign-ins sync.
  expect(screen.getByRole('button', {name: 'Manage saved sign-ins in Settings › Vault'})).toBeTruthy();
  expect((form.getByLabelText('Name') as HTMLInputElement).value).toBe('NAS');
  expect((form.getByLabelText('Address') as HTMLInputElement).value).toBe('10.0.0.2');
  expect((form.getByLabelText('Port') as HTMLInputElement).value).toBe('22');
  expect((form.getByLabelText('Username') as HTMLInputElement).value).toBe('root');
  const password = form.getByLabelText('Password') as HTMLInputElement;
  expect(password.value).toBe('');
  expect(password.placeholder).toBe('Unchanged');
  expect(password.required).toBe(false);
  expect((form.getByLabelText('Host-key fingerprint') as HTMLInputElement).value).toBe('');
  // The other saved row keeps its own actions.
  expect(screen.getByRole('button', {name: 'Edit Home API'})).toBeTruthy();
  await fireEvent.input(form.getByLabelText('Port'), {target: {value: '2222'}});
  expect(form.getByText(/clears the pinned host key/)).toBeTruthy();
  reply = async () => ({updated: true, revoked: 1, host_key_cleared: true});
  await fireEvent.submit(form.getByRole('form', {name: 'Edit NAS'})); await flush();
  // A blank password keeps the stored one: it is not sent at all.
  expect(m.patch.mock.calls[0][0]).toBe(endpoint(machine.id));
  expect(lastSent()).toEqual({port: 2222});
  expect(screen.queryByRole('form', {name: 'Edit NAS'})).toBeNull();
  const notice = screen.getByRole('status');
  expect(notice.textContent).toContain('1 active grant using it was revoked');
  expect(notice.textContent).toContain('host key is checked and saved again');
 });
 it('sends a typed password once, clears it, and shows a refusal inline', async () => {
  const form = await openEditor('NAS');
  reply = async () => { throw {status: 400, detail: 'Enter a POSIX username: letters, digits, dot, dash or underscore.'}; };
  await fireEvent.input(form.getByLabelText('Username'), {target: {value: 'bad name'}});
  await fireEvent.input(form.getByLabelText('Password'), {target: {value: 'test-only-new-password'}});
  await fireEvent.submit(form.getByRole('form', {name: 'Edit NAS'})); await flush();
  expect(lastSent()).toEqual({username: 'bad name', password: 'test-only-new-password'});
  // The request body itself no longer holds the password once it settled.
  expect(m.patch.mock.calls[0][1]).toEqual({username: 'bad name', password: ''});
  // Still open with the error in the row; the typed secret is gone.
  expect(form.getByRole('alert').textContent).toContain('POSIX username');
  expect((form.getByLabelText('Password') as HTMLInputElement).value).toBe('');
  expect((form.getByLabelText('Username') as HTMLInputElement).value).toBe('bad name');
  expect(JSON.stringify(sent)).not.toContain('Unchanged');
 });
 it('switching to a private key requires the key and drops the password', async () => {
  const form = await openEditor('NAS');
  await fireEvent.click(form.getByRole('button', {name: /Use a private key instead/}));
  expect(form.queryByLabelText('Password')).toBeNull();
  expect((form.getByLabelText('Private key') as HTMLTextAreaElement).required).toBe(true);
  await fireEvent.input(form.getByLabelText('Private key'), {target: {value: 'test-only-key'}});
  await fireEvent.submit(form.getByRole('form', {name: 'Edit NAS'})); await flush();
  expect(lastSent()).toEqual({private_key: 'test-only-key'});
 });
 it('cancel and closing the panel send nothing and drop typed secrets', async () => {
  let form = await openEditor('NAS');
  await fireEvent.input(form.getByLabelText('Password'), {target: {value: 'test-only-password'}});
  await fireEvent.click(form.getByRole('button', {name: 'Cancel'})); await flush();
  expect(screen.queryByRole('form', {name: 'Edit NAS'})).toBeNull();
  await fireEvent.click(screen.getByRole('button', {name: 'Edit NAS'})); await flush();
  form = within(row('NAS'));
  expect((form.getByLabelText('Password') as HTMLInputElement).value).toBe('');
  await fireEvent.input(form.getByLabelText('Password'), {target: {value: 'test-only-password'}});
  await fireEvent.keyDown(document.body, {key: 'Escape'}); await flush();
  await openAccess(); await flush();
  expect(screen.queryByRole('form', {name: 'Edit NAS'})).toBeNull();
  await fireEvent.click(screen.getByRole('button', {name: 'Edit NAS'})); await flush();
  expect((within(row('NAS')).getByLabelText('Password') as HTMLInputElement).value).toBe('');
  // Saving with nothing changed closes without a request.
  await fireEvent.submit(screen.getByRole('form', {name: 'Edit NAS'})); await flush();
  expect(screen.queryByRole('form', {name: 'Edit NAS'})).toBeNull();
  expect(m.patch).not.toHaveBeenCalled();
 });
 it('edits a service: a blank token keeps the stored one, a typed one replaces it', async () => {
  const form = await openEditor('Home API');
  expect((form.getByLabelText('Service address') as HTMLInputElement).value).toBe('https://10.0.0.5/api');
  expect((form.getByLabelText('Credential header') as HTMLInputElement).value).toBe('Authorization');
  const token = form.getByLabelText('API key or token') as HTMLInputElement;
  expect(token.value).toBe('');
  expect(token.placeholder).toBe('Unchanged');
  await fireEvent.click(form.getByRole('checkbox', {name: /Allow changes/}));
  await fireEvent.submit(form.getByRole('form', {name: 'Edit Home API'})); await flush();
  expect(m.patch.mock.calls[0][0]).toBe(endpoint(service.id));
  expect(lastSent()).toEqual({writable: true});
  await fireEvent.click(screen.getByRole('button', {name: 'Edit Home API'})); await flush();
  const again = within(row('Home API'));
  await fireEvent.input(again.getByLabelText('API key or token'), {target: {value: 'test-only-token'}});
  await fireEvent.submit(again.getByRole('form', {name: 'Edit Home API'})); await flush();
  expect(lastSent()).toEqual({secret: 'test-only-token'});
 });
 it('edits a username and password service as an account, never through the token header settings', async () => {
  snapshot = {...snapshot, saved_connections: [machine, {...service, auth_scheme: 'Basic', username: 'admin'}]};
  const form = await openEditor('Home API');
  expect(form.queryByLabelText('Credential header')).toBeNull();
  expect(form.queryByLabelText('Scheme')).toBeNull();
  expect(form.queryByLabelText('API key or token')).toBeNull();
  expect((form.getByLabelText('Username') as HTMLInputElement).value).toBe('admin');
  const password = form.getByLabelText('Password') as HTMLInputElement;
  expect(password.value).toBe('');
  expect(password.placeholder).toBe('Unchanged');
  await fireEvent.input(form.getByLabelText('Username'), {target: {value: 'operator'}});
  await fireEvent.input(password, {target: {value: 'test only pass'}});
  await fireEvent.submit(form.getByRole('form', {name: 'Edit Home API'})); await flush();
  // The scheme is not resent: the worker keeps Basic and encodes the pair itself.
  expect(lastSent()).toEqual({username: 'operator', secret: 'test only pass'});
  expect(m.patch.mock.calls[0][1].secret).toBe('');
 });
 it('refuses to take private details outside a secure context', async () => {
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: false });
  const form = await openEditor('NAS');
  expect(form.getByRole('alert').textContent).toContain("Open the desktop app, the Android app signed in to the worker's HobbyCoders account, or this worker's remote access address");
  expect((form.getByLabelText('Password') as HTMLInputElement).disabled).toBe(true);
  expect((form.getByRole('button', {name: 'Save changes'}) as HTMLButtonElement).disabled).toBe(true);
 });
});
