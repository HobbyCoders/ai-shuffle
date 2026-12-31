
import { cleanup, render } from '@testing-library/svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync } from 'svelte';
import { writable } from 'svelte/store';
import type { ComposerSheetProps } from '../composer-shell';
import MobileComposerControlsSheet from './MobileComposerControlsSheet.svelte';
import '$lib/test-stubs/composer-dom';
import { activeSession, streamingSessions } from '$lib/stores/active-session';
import { apiUserSessions, sessions } from '$lib/stores/app-data.svelte';
import { swarms } from '$lib/stores/swarms';

// Exercise the actual portaled sheet; unrelated pages/menus do not produce
// model capabilities. Preference reconciliation is exercised by the phone
// journey, not these mocks; the original CI transition's producer is unproven.
vi.mock('$lib/stores/active-session', () => ({
 activeSession: writable({ sessionId: null, messages: [] as unknown[], activeTasks: [] as unknown[] }),
 streamingSessions: writable(new Set<string>())
}));
vi.mock('$lib/stores/app-data.svelte', () => ({ sessions: writable<unknown[]>([]), apiUserSessions: writable<unknown[]>([]) }));
vi.mock('$lib/stores/swarms', () => ({ swarms: writable({ bySession: {}, errors: {} }) }));
vi.mock('$lib/stores/watches', () => ({ watches: { ...writable({ list: [], preferredWorkerId: null }), track: () => () => {} } }));
vi.mock('$app/navigation', () => ({ pushState: () => { throw new Error('No router in this component test'); } }));
vi.mock('$lib/components/chat/ContextPillBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/ContextUsageBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/settings/ModelPickerPanel.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

afterEach(cleanup);
function props(overrides: Partial<ComposerSheetProps> = {}): ComposerSheetProps {
 return {
  open: true, onClose: vi.fn(), modelOptions: [], modelValue: 'sonnet', modelLabel: 'Sonnet', onModelSelect: vi.fn(),
  contextChoice: 'standard', onContextChoiceSelect: vi.fn(),
  permissionOptions: [{ value: 'default', label: 'Ask', description: 'Ask first' }],
  permissionValue: 'default', onPermissionSelect: vi.fn(), ...overrides
 };
}

describe('a phone sheet keeps keyboard focus while open (#1407)', () => {
 const panel = () => document.querySelector<HTMLElement>('.mcp')!;
 const tab = (shiftKey = false) => {
  const event = new KeyboardEvent('keydown', { key: 'Tab', shiftKey, bubbles: true, cancelable: true });
  (document.activeElement as HTMLElement).dispatchEvent(event);
  return event.defaultPrevented;
 };
 const tabbable = () => [...panel().querySelectorAll<HTMLElement>('button:not([disabled]), [role="radio"], input:not([disabled])')]
  .filter(el => el.getAttribute('tabindex') !== '-1' && !el.closest('[inert], [hidden]'));

 it('wraps Shift+Tab from the first control to the last, and Tab from the last to the first', () => {
  render(MobileComposerControlsSheet, props({ sheet: 'permissions' }));
  const els = tabbable();
  expect(els.length).toBeGreaterThan(1);
  els[0].focus();
  expect(tab(true)).toBe(true);
  expect(panel().contains(document.activeElement)).toBe(true);
  expect(document.activeElement).not.toBe(els[0]);
  const last = document.activeElement as HTMLElement;
  expect(tab()).toBe(true);
  expect(document.activeElement).toBe(els[0]);
  // Between controls the browser moves focus as usual.
  last.focus();
  els[0].focus();
  expect(tab()).toBe(false);
 });

 it('does not hold Tab while closed', () => {
  render(MobileComposerControlsSheet, props({ open: false }));
  const close = panel().querySelector<HTMLElement>('.phone-sheet-btn.close')!;
  const event = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true });
  close.dispatchEvent(event);
  expect(event.defaultPrevented).toBe(false);
 });
});

describe('the running count the sheet reports to the composer', () => {
 it('counts a chat this one started as running work, beside its tasks', () => {
  const started = {
   id: 'm1', role: 'assistant', content: '', type: 'tool_use', toolName: 'mcp__fluid_bundled__mcp__builtins__StartSession',
   toolInput: { title: 'Clean worktrees' }, toolStatus: 'complete', toolResult: JSON.stringify({ session_id: 'chat-a' })
  };
  (activeSession as unknown as { set: (v: unknown) => void }).set({ sessionId: 's1', messages: [started], activeTasks: [] });
  (streamingSessions as unknown as { set: (v: unknown) => void }).set(new Set(['chat-a']));
  const onTasksChange = vi.fn();
  render(MobileComposerControlsSheet, props({ onTasksChange }));
  // The Tasks tool shows the count and reads the label out.
  expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 1, label: '1 task running: 1 chat' });
 });

 it("offers the list for a chat's own wake-up without counting it as running", () => {
  const set = (store: unknown, value: unknown) => (store as { set: (v: unknown) => void }).set(value);
  set(activeSession, { sessionId: 's1', messages: [], activeTasks: [] });
  set(streamingSessions, new Set());
  set(sessions, [{ id: 's1', has_running_tasks: true, next_wake_at: '2027-01-01T15:00:00+00:00' }]);
  const onTasksChange = vi.fn();
  render(MobileComposerControlsSheet, props({ onTasksChange }));
  expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 0, label: expect.stringMatching(/^Scheduled wake-up: Wakes /) });
  // A key's chat, opened from Settings, is not in the sidebar's list.
  set(sessions, []);
  flushSync();
  expect(onTasksChange).not.toHaveBeenLastCalledWith(expect.objectContaining({ label: expect.stringMatching(/wake-up/) }));
  set(apiUserSessions, [{ id: 's1', has_running_tasks: true, next_wake_at: '2027-01-01T15:00:00+00:00' }]);
  flushSync();
  expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 0, label: expect.stringMatching(/^Scheduled wake-up: Wakes /) });
  set(apiUserSessions, []);
 });

 it('counts a swarm once, as the list shows it, beside a started chat', () => {
  const started = {
   id: 'm1', role: 'assistant', content: '', type: 'tool_use', toolName: 'mcp__fluid_bundled__mcp__builtins__StartSession',
   toolInput: { title: 'Clean worktrees' }, toolStatus: 'complete', toolResult: JSON.stringify({ session_id: 'chat-a' })
  };
  const running = (id: string) => ({ id, subject: id, status: 'running', kind: 'agent', summary: null, toolUseId: null, startedAt: null, updatedAt: null });
  (activeSession as unknown as { set: (v: unknown) => void }).set({ sessionId: 's1', messages: [started], activeTasks: [running('swarm_1'), running('m1')] });
  (streamingSessions as unknown as { set: (v: unknown) => void }).set(new Set(['chat-a']));
  (swarms as unknown as { set: (v: unknown) => void }).set({
   bySession: { s1: { swarm_1: { id: 'swarm_1', session_id: 's1', title: 'Review', status: 'running', created_at: '', updated_at: '',
    tasks: [{ id: 'code', title: 'Code', agent: 'general-purpose', depends_on: [], status: 'running', task_id: 'm1' }] } } },
   errors: {}
  });
  const onTasksChange = vi.fn();
  render(MobileComposerControlsSheet, props({ onTasksChange }));
  expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 2, label: '2 tasks running: 1 agent · 1 chat' });
 });
});
