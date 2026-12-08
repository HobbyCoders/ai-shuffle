import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
import ComposerContextLine from './ComposerContextLine.svelte';
import { activeSession } from '$lib/stores/active-session';
import { projects, sessions } from '$lib/stores/app-data.svelte';
import { vaultSummary } from '$lib/stores/vault';
import { workerInstalls } from '$lib/stores/worker-presence';
vi.mock('$lib/stores/active-session', () => ({ activeSession: writable({}) }));
vi.mock('$lib/stores/app-data.svelte', () => ({ projects: writable([]), clusterProjects: writable([]), profiles: writable([{ id: 'agent', name: 'Agent' }]), sessions: writable([]) }));
vi.mock('$lib/stores/git.svelte', () => ({ gitStatus: writable(null) }));
vi.mock('$lib/stores/worker-presence', () => ({ workerInstalls: writable([{ is_self: true, device_name: 'Connected worker' }]), refreshWorkerPresence: vi.fn() }));
const session = activeSession as unknown as ReturnType<typeof writable<any>>;
const rows = sessions as unknown as ReturnType<typeof writable<any[]>>;
const projectRows = projects as unknown as ReturnType<typeof writable<any[]>>;
const installs = workerInstalls as unknown as ReturnType<typeof writable<any[]>>;
afterEach(cleanup);
beforeEach(() => {
 installs.set([{ is_self: true, device_name: 'Connected worker' }]);
 rows.set([]);
 projectRows.set([]);
 vaultSummary.set(null);
 session.set({ sessionId: 'saved', profile: 'agent', ownerDeviceName: 'Owner worker', deviceIntent: { name: 'Stale intent' } });
});
describe('phone context ownership', () => {
 it('names the existing chat owner instead of the connected worker or draft intent', () => {
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('group', { name: 'Chat context: Agent · Owner worker' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Runs on: Owner worker' })).toBeTruthy();
 });
 it('prefers the current server summary after an ownership move', () => {
  rows.set([{ id: 'saved', device_name: 'Moved owner' }]);
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('button', { name: 'Runs on: Moved owner' })).toBeTruthy();
 });
 it('calls a chat on this worker what the header calls it, not its container id', () => {
  installs.set([{ is_self: true, device_name: 'abcdef012345' }]);
  rows.set([{ id: 'saved', device_name: 'abcdef012345' }]);
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('button', { name: 'Runs on: Local' })).toBeTruthy();
  cleanup();
  // A rename reaches the refreshed row before the cached install list.
  rows.set([{ id: 'saved', device_name: 'Studio', is_remote: false }]);
  installs.set([{ is_self: true, device_name: 'Build box' }]);
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('button', { name: 'Runs on: Studio' })).toBeTruthy();
 });
 it('keeps a container-id owner on another worker distinct', () => {
  installs.set([{ is_self: true, device_name: 'abcdef012345' }]);
  rows.set([{ id: 'saved', device_name: '0123456789ab', is_remote: true }]);
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('button', { name: 'Runs on: Worker 0123' })).toBeTruthy();
  cleanup();
  // The row's remote flag wins over a host name both workers happen to share.
  rows.set([{ id: 'saved', device_name: 'abcdef012345', is_remote: true }]);
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('button', { name: 'Runs on: Worker abcd' })).toBeTruthy();
 });
 it('reserves device intent for an unsent chat', () => {
  session.set({ sessionId: null, profile: 'agent', deviceIntent: { name: 'Picked worker' } });
  render(ComposerContextLine, { newChat: true, sheetOpen: false, onOpen: vi.fn() });
  expect(screen.getByRole('button', { name: 'Runs on: Picked worker' })).toBeTruthy();
 });
});
describe('phone context line tools', () => {
 const vault = (over: Record<string, unknown> = {}) => ({ sessionId: 'saved', pending: 0, active: 0, saved: 1, error: false, manageable: true, panelId: 'vault-panel', open: vi.fn(), toggle: vi.fn(), ...over });
 it('puts the tool buttons first, the names in the middle and Setup last', () => {
  vaultSummary.set(vault() as any);
  const { container } = render(ComposerContextLine, {
   newChat: false, sheetOpen: false, onOpen: vi.fn(), onOpenSheet: vi.fn(), onBrowserToggle: vi.fn(),
   terminal: { open: false, toggle: vi.fn(), preload: vi.fn(), disabledReason: null }, tasks: { shown: true, running: 2, label: '2 tasks running: 2 shells' }
  });
  const order = [...container.querySelectorAll('button')].map((b) => b.dataset.tool ?? b.dataset.row ?? (b.hasAttribute('data-controls-trigger') ? 'setup' : '?'));
  expect(order).toEqual(['tasks', 'browser', 'terminal', 'vault', 'agent', 'worker', 'setup']);
  expect(screen.getByRole('group', { name: 'Chat tools' })).toBeTruthy();
 });
 it('toggles the browser and the terminal in one tap and shows which is open', async () => {
  const onBrowserToggle = vi.fn();
  const toggle = vi.fn();
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn(), onBrowserToggle, browserOpen: true, terminal: { open: false, toggle, preload: vi.fn(), disabledReason: 'No terminal on this worker' } });
  const browser = screen.getByRole('button', { name: 'Toggle live browser view' });
  const terminal = screen.getByRole('button', { name: 'Toggle terminal' });
  expect(browser.getAttribute('aria-pressed')).toBe('true');
  expect(terminal.getAttribute('aria-pressed')).toBe('false');
  expect(document.getElementById(terminal.getAttribute('aria-describedby')!)?.textContent).toBe('No terminal on this worker');
  await fireEvent.click(browser);
  await fireEvent.click(terminal);
  expect(onBrowserToggle).toHaveBeenCalledTimes(1);
  expect(toggle).toHaveBeenCalledTimes(1);
 });
 it('shows the Vault only when its panel has something, and opens it', async () => {
  const { container } = render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn() });
  expect(container.querySelector('[data-tool="vault"]')).toBeNull();
  const summary = vault({ pending: 2 });
  vaultSummary.set(summary as any);
  const button = await screen.findByRole('button', { name: 'Vault: 2 waiting for you' });
  await fireEvent.click(button);
  expect(summary.open).toHaveBeenCalledTimes(1);
  cleanup();
  // Like the desktop chip: not on a new chat.
  const fresh = render(ComposerContextLine, { newChat: true, sheetOpen: false, onOpen: vi.fn() });
  expect(fresh.container.querySelector('[data-tool="vault"]')).toBeNull();
 });
 it('opens the task list from Tasks and Setup from Setup', async () => {
  const onOpenSheet = vi.fn();
  render(ComposerContextLine, { newChat: false, sheetOpen: false, onOpen: vi.fn(), onOpenSheet, tasks: { shown: true, running: 1, label: '1 task running: 1 shell' } });
  await fireEvent.click(screen.getByRole('button', { name: '1 task running: 1 shell. Open the list' }));
  await fireEvent.click(screen.getByRole('button', { name: /^Setup: Agent/ }));
  expect(onOpenSheet.mock.calls).toEqual([['tasks'], ['setup']]);
 });
 it('marks a chat under way icons only, but not a new chat or one Send waits on', () => {
  const line = (props: Record<string, unknown>) => {
   const { container } = render(ComposerContextLine, { sheetOpen: false, onOpen: vi.fn(), onOpenSheet: vi.fn(), ...props } as any);
   const iconsOnly = container.querySelector('.composer-context-line')!.classList.contains('ccl-icons-only');
   cleanup();
   return iconsOnly;
  };
  expect(line({ newChat: false })).toBe(true);
  expect(line({ newChat: true })).toBe(false);
  session.set({ sessionId: 'saved', profile: null });
  expect(line({ newChat: false, agentNeeded: 'Choose an agent to send' })).toBe(false);
 });
 it('has no tool group when the chat has no tools', () => {
  render(ComposerContextLine, { newChat: true, sheetOpen: false, onOpen: vi.fn(), onOpenSheet: vi.fn() });
  expect(screen.queryByRole('group', { name: 'Chat tools' })).toBeNull();
 });
});
