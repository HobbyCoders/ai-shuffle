import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import type { Writable } from 'svelte/store';
const mocks = vi.hoisted(() => ({ getVoiceComputerControl: vi.fn(), isVoiceEnabled: vi.fn(), startCallForSession: vi.fn(), startSessionWithoutPrompt: vi.fn(), confirmCallReplacement: vi.fn(), banner: vi.fn(() => 'banner-id'), dismissLive: vi.fn() }));
vi.mock('$lib/stores/notifications', () => ({ notify: { banner: mocks.banner, dismissLive: mocks.dismissLive } }));
vi.mock('$lib/api/voice', () => ({ getVoiceComputerControl: mocks.getVoiceComputerControl, isVoiceEnabled: mocks.isVoiceEnabled }));
vi.mock('$lib/stores/active-session', async () => ({ activeSession: Object.assign((await import('svelte/store')).writable({}), { startSessionWithoutPrompt: mocks.startSessionWithoutPrompt }) }));
vi.mock('$lib/stores/app-data.svelte', async () => ({ sessions: (await import('svelte/store')).writable([]) }));
vi.mock('$lib/stores/worker-presence', async importOriginal => ({
 ...await importOriginal<typeof import('$lib/stores/worker-presence')>(),
 workerInstalls: (await import('svelte/store')).readable([{ id: 'self', legacy_instance_id: 'legacy', is_self: true }])
}));
vi.mock('$lib/services/voiceCall', async () => ({ startCallForSession: mocks.startCallForSession, confirmCallReplacement: mocks.confirmCallReplacement, voiceCallState: (await import('svelte/store')).writable({ status: 'idle' }), isCallSurfaceActive: () => false }));
import { activeSession } from '$lib/stores/active-session';
import { sessions } from '$lib/stores/app-data.svelte';
import VoiceCallButton from './VoiceCallButton.svelte';
type State = { sessionId: string | null; mode: string; isStreaming: boolean; isCreatingWorktree?: boolean; deviceIntent?: { id: string; name: string } | null; activeTasks: { status: string }[]; pendingPermissions: unknown[]; pendingQuestions: unknown[] };
const active = activeSession as unknown as Writable<State>;
const rows = sessions as unknown as Writable<Record<string, unknown>[]>;
const ready: State = { sessionId: 'home', mode: 'code', isStreaming: false, activeTasks: [], pendingPermissions: [], pendingQuestions: [] };
const callButton = () => screen.findByRole('button', { name: 'Start a call in this conversation' });
beforeEach(() => { vi.clearAllMocks(); mocks.isVoiceEnabled.mockResolvedValue(true); mocks.confirmCallReplacement.mockResolvedValue(true); active.set(ready); rows.set([]); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
describe('Control computer', () => {
 const action = () => screen.getByRole('button', { name: 'Control computer' });
 const waitForAction = () => screen.findByRole('button', { name: 'Control computer' });
 beforeEach(() => { mocks.getVoiceComputerControl.mockResolvedValue({ local_windows: true, available: true }); });
 it('keeps Control hidden during the visibility probe and outside local Windows without blocking Talk', async () => {
  let finish!: (value: { local_windows: boolean }) => void;
  mocks.getVoiceComputerControl.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  render(VoiceCallButton, { variant: 'circle' });
  await callButton();
  expect(screen.queryByRole('button', { name: 'Control computer' })).toBeNull();
  finish({ local_windows: false });
  await fireEvent.click(await callButton());
  expect(screen.queryByRole('button', { name: 'Control computer' })).toBeNull();
  expect(mocks.startCallForSession).toHaveBeenCalledWith('home', { attach: true });
 });
 it.each([
  { sessionId: 'home', mode: 'chat', runner: null },
  { sessionId: 'project', mode: 'code', runner: null },
  { sessionId: null, mode: 'chat', runner: null },
  { sessionId: null, mode: 'chat', runner: 'self' },
  { sessionId: null, mode: 'code', runner: 'legacy' }
 ])('one press checks eligibility and starts control ($mode, $sessionId, $runner)', async ({ sessionId, mode, runner }) => {
  active.set({ ...ready, sessionId, mode, deviceIntent: runner ? { id: runner, name: 'Local' } : null });
  mocks.getVoiceComputerControl.mockResolvedValue({ available: true, reason: '' });
  mocks.startSessionWithoutPrompt.mockResolvedValue('new');
  render(VoiceCallButton, { variant: 'circle' });
  await vi.waitFor(() => expect(action().title).toMatch(/microphone.*across apps.*End the call/));
  expect(action().querySelector('svg')).not.toBeNull();
  expect(action().textContent?.trim()).toBe('');
  expect(action().title).toMatch(/^Control computer/);
  expect(mocks.getVoiceComputerControl).toHaveBeenCalledOnce();
  await fireEvent.click(action());
  await vi.waitFor(() => expect(mocks.startCallForSession).toHaveBeenCalledWith(sessionId ?? 'new', { attach: true, computerControl: true }));
  expect(mocks.getVoiceComputerControl).toHaveBeenCalledTimes(2);
  expect(mocks.startSessionWithoutPrompt).toHaveBeenCalledTimes(sessionId ? 0 : 1);
 });
 it('explains unsupported workers without creating a chat, and checks again on retry', async () => {
  active.set({ ...ready, sessionId: null });
  mocks.getVoiceComputerControl.mockRejectedValueOnce({ status: 404 }).mockRejectedValueOnce({ status: 404 }).mockResolvedValueOnce({ available: false, reason: 'Windows only' });
  render(VoiceCallButton, { variant: 'circle' });
  for (const reason of ['PC control is unavailable on this worker.', 'Windows only']) {
   await fireEvent.click(await waitForAction());
   await vi.waitFor(() => expect(mocks.banner).toHaveBeenCalledWith(reason, expect.anything()));
  }
  expect(mocks.startSessionWithoutPrompt).not.toHaveBeenCalled();
  expect(mocks.startCallForSession).not.toHaveBeenCalled();
 });
 it.each([
  { enabled: false, sessionId: null, reason: /Settings > Voice/ },
  { enabled: false, sessionId: 'home', reason: /Settings > Voice/ },
  { enabled: true, sessionId: null, reason: /running on this PC/ },
  { enabled: true, sessionId: 'home', reason: /running on this PC/ }
 ])('stays visible and explains disabled voice or a peer runner ($enabled, $sessionId)', async ({ enabled, sessionId, reason }) => {
  mocks.isVoiceEnabled.mockResolvedValue(enabled);
  active.set({ ...ready, sessionId, deviceIntent: enabled ? { id: 'peer', name: 'Other' } : null });
  rows.set([{ id: 'home', is_remote: enabled }]);
  render(VoiceCallButton, { variant: 'circle' });
  await fireEvent.click(await waitForAction());
  await vi.waitFor(() => expect(mocks.banner).toHaveBeenCalledWith(expect.stringMatching(reason), expect.anything()));
  expect(action().getAttribute('aria-disabled')).toBe('true');
  expect(mocks.getVoiceComputerControl).toHaveBeenCalledOnce();
  expect(mocks.startSessionWithoutPrompt).not.toHaveBeenCalled();
  expect(mocks.startCallForSession).not.toHaveBeenCalled();
 });
 it('does not transfer a pending check to another chat or the plain Talk button', async () => {
  let finish!: (value: { available: boolean }) => void;
  render(VoiceCallButton, { variant: 'circle' });
  await waitForAction();
  mocks.getVoiceComputerControl.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  await fireEvent.click(action());
  await vi.waitFor(() => expect(mocks.getVoiceComputerControl).toHaveBeenCalledTimes(2));
  active.set({ ...ready, sessionId: 'other' });
  finish({ available: true });
  await vi.waitFor(() => expect(action().hasAttribute('disabled')).toBe(false));
  expect(mocks.startCallForSession).not.toHaveBeenCalled();
  await fireEvent.click(await callButton());
  expect(mocks.startCallForSession).toHaveBeenCalledWith('other', { attach: true });
 });
});
describe('call action on a conversation', () => {
 it('does not use stale archive metadata as a read-only call gate', async () => {
  rows.set([{ id: 'home', status: 'archived', is_active: false }]);
  render(VoiceCallButton);
  await fireEvent.click(await callButton());
  expect(mocks.startCallForSession).toHaveBeenCalledWith('home', { attach: true });
 });
 it.each([
  ['hidden', { hidden: true }],
  ['subagent', { parent_session_id: 'parent' }],
 ])('stays hidden on a %s conversation', async (_label, row) => {
  rows.set([{ id: 'home', status: 'active' }]); render(VoiceCallButton);
  await callButton();
  rows.set([{ id: 'home', status: 'active', ...row }]);
  await vi.waitFor(() => expect(screen.queryByRole('button')).toBeNull());
 });
});
describe('a conversation another worker runs (#700)', () => {
 it('takes a call that runs here and forwards to that worker', async () => {
  rows.set([{ id: 'home', status: 'active', is_remote: true, controllable: true, device_name: 'Office PC' }]);
  render(VoiceCallButton);
  const button = await callButton() as HTMLButtonElement;
  expect(button.disabled).toBe(false);
  expect(button.title).toBe('Start a call in this conversation');
  await fireEvent.click(button);
  expect(mocks.startCallForSession).toHaveBeenCalledWith('home', { attach: true });
 });
 it('names the offline worker instead of calling into nothing', async () => {
  rows.set([{ id: 'home', status: 'active', is_remote: true, controllable: false, device_name: 'Office PC' }]);
  render(VoiceCallButton);
  const button = await callButton() as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  expect(button.title).toMatch(/Office PC is offline/);
  await fireEvent.click(button);
  expect(mocks.startCallForSession).not.toHaveBeenCalled();
 });
});
describe('every conversation takes a call at any time', () => {
 it.each([
  ['streaming', { isStreaming: true }, []],
  ['running background tasks', { activeTasks: [{ status: 'running' }] }, []],
  ['waiting on a permission prompt', { pendingPermissions: [{ request_id: 'p' }] }, []],
  ['waiting on a question', { pendingQuestions: [{ request_id: 'q' }] }, []],
  ['reporting running tasks on its row', {}, [{ id: 'home', status: 'active', has_running_tasks: true }]],
  ['parked on background work', {}, [{ id: 'home', status: 'active', parked_task_kind: 'agent' }]],
 ])('stays enabled while %s', async (_label, state, sessionRows) => {
  active.set({ ...ready, ...state }); rows.set(sessionRows); render(VoiceCallButton);
  const button = await callButton() as HTMLButtonElement;
  expect(button.disabled).toBe(false);
  expect(button.getAttribute('aria-disabled')).toBeNull();
  expect(button.title).toBe('Start a call in this conversation');
  await fireEvent.click(button);
  expect(mocks.startCallForSession).toHaveBeenCalledWith('home', { attach: true });
 });
});
describe('call button on the new-session composer (#1616)', () => {
 const fresh: State = { ...ready, sessionId: null, isCreatingWorktree: false, deviceIntent: null };
 const freshButton = () => screen.findByRole('button', { name: 'Start a call in a new conversation' });
 it.each(['code', 'chat'])('is offered in the %s lane and creates the conversation, then calls it', async mode => {
  mocks.startSessionWithoutPrompt.mockResolvedValue('created');
  active.set({ ...fresh, mode }); render(VoiceCallButton);
  const button = await freshButton() as HTMLButtonElement;
  expect(button.disabled).toBe(false);
  await fireEvent.click(button);
  await vi.waitFor(() => expect(mocks.startCallForSession).toHaveBeenCalledWith('created', { attach: true }));
  expect(mocks.startSessionWithoutPrompt).toHaveBeenCalledTimes(1);
  // A call running elsewhere is settled before anything is created.
  expect(mocks.confirmCallReplacement).toHaveBeenCalledWith(null);
  expect(mocks.confirmCallReplacement.mock.invocationCallOrder[0])
   .toBeLessThan(mocks.startSessionWithoutPrompt.mock.invocationCallOrder[0]);
 });
 it('starts no call when the session could not be created', async () => {
  mocks.startSessionWithoutPrompt.mockResolvedValue(null);
  active.set(fresh); render(VoiceCallButton);
  const button = await freshButton() as HTMLButtonElement;
  await fireEvent.click(button);
  await vi.waitFor(() => expect(button.disabled).toBe(false));
  expect(mocks.startSessionWithoutPrompt).toHaveBeenCalledTimes(1);
  expect(mocks.startCallForSession).not.toHaveBeenCalled();
 });
 it('shows a start the call controller refused on the page', async () => {
  mocks.startSessionWithoutPrompt.mockResolvedValue('created');
  mocks.startCallForSession.mockRejectedValueOnce(new Error('End the current voice call before starting another.'));
  const logged = vi.spyOn(console, 'error').mockImplementation(() => {});
  active.set(fresh); render(VoiceCallButton);
  const button = await freshButton() as HTMLButtonElement;
  await fireEvent.click(button);
  await vi.waitFor(() => expect(mocks.banner).toHaveBeenCalledWith(
   'End the current voice call before starting another.',
   expect.objectContaining({ severity: 'error', persist: true, session_id: 'created' })));
  await vi.waitFor(() => expect(button.disabled).toBe(false));
  logged.mockRestore();
 });
 it('creates nothing when the user keeps the call already running', async () => {
  mocks.confirmCallReplacement.mockResolvedValue(false);
  active.set(fresh); render(VoiceCallButton);
  const button = await freshButton() as HTMLButtonElement;
  await fireEvent.click(button);
  await vi.waitFor(() => expect(button.disabled).toBe(false));
  expect(mocks.confirmCallReplacement).toHaveBeenCalled();
  expect(mocks.startSessionWithoutPrompt).not.toHaveBeenCalled();
  expect(mocks.startCallForSession).not.toHaveBeenCalled();
 });
 it('a double press creates one session and starts one call', async () => {
  let finish!: (id: string) => void;
  mocks.startSessionWithoutPrompt.mockReturnValue(new Promise<string>(resolve => { finish = resolve; }));
  active.set(fresh); render(VoiceCallButton);
  const button = await freshButton();
  await fireEvent.click(button);
  await fireEvent.click(button);
  await vi.waitFor(() => expect(mocks.startSessionWithoutPrompt).toHaveBeenCalledTimes(1));
  finish('created');
  await vi.waitFor(() => expect(mocks.startCallForSession).toHaveBeenCalledTimes(1));
 });
 it('creates the conversation on the picked runner, then calls it (#700)', async () => {
  mocks.startSessionWithoutPrompt.mockResolvedValue('created');
  active.set({ ...fresh, deviceIntent: { id: 'worker-1', name: 'Studio PC' } }); render(VoiceCallButton);
  const button = await freshButton() as HTMLButtonElement;
  expect(button.disabled).toBe(false);
  expect(button.title).toBe('Start a call in a new conversation');
  await fireEvent.click(button);
  await vi.waitFor(() => expect(mocks.startCallForSession).toHaveBeenCalledWith('created', { attach: true }));
 });
 it.each([
  ['a first message is already creating the session', { isStreaming: true }, /once this session is created/],
  ['a worktree is being set up', { isCreatingWorktree: true }, /once this session is created/],
 ])('is disabled with a reason when %s', async (_label, state, reason) => {
  active.set({ ...fresh, ...state }); render(VoiceCallButton);
  const button = await freshButton() as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  expect(button.title).toMatch(reason);
  await fireEvent.click(button);
  expect(mocks.startSessionWithoutPrompt).not.toHaveBeenCalled();
 });
});
