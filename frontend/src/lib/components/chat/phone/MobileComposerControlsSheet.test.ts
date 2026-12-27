
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { writable } from 'svelte/store';
import type { ComposerSheetProps } from '../composer-shell';
import { EFFORT_OPTIONS, UNKNOWN_EFFORT } from '$lib/constants/model-effort';
import MobileComposerControlsSheet from './MobileComposerControlsSheet.svelte';
import '$lib/test-stubs/composer-dom';
import { activeSession, streamingSessions } from '$lib/stores/active-session';
import { swarms } from '$lib/stores/swarms';

// Exercise the actual portaled sheet; unrelated pages/menus do not produce
// model capabilities. Preference reconciliation is exercised by the phone
// journey, not these mocks; the original CI transition's producer is unproven.
vi.mock('$lib/stores/active-session', () => ({
 activeSession: writable({ sessionId: null, messages: [] as unknown[], activeTasks: [] as unknown[] }),
 streamingSessions: writable(new Set<string>())
}));
vi.mock('$lib/stores/app-data.svelte', () => ({ sessions: writable<unknown[]>([]) }));
vi.mock('$lib/stores/swarms', () => ({ swarms: writable({ bySession: {}, errors: {} }) }));
vi.mock('$lib/stores/watches', () => ({ watches: { ...writable({ list: [], preferredWorkerId: null }), track: () => () => {} } }));
vi.mock('$app/navigation', () => ({ pushState: () => { throw new Error('No router in this component test'); } }));
vi.mock('$lib/components/chat/ContextPillBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/ContextUsageBar.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/chat/RunningTasksList.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/components/settings/ModelPickerPanel.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));

afterEach(cleanup);
const adjustable = EFFORT_OPTIONS.filter(o => ['low', 'medium', 'high'].includes(o.value));
function props(overrides: Partial<ComposerSheetProps> = {}): ComposerSheetProps {
 return {
  open: true, onClose: vi.fn(), modelOptions: [], modelValue: 'sonnet', modelLabel: 'Sonnet', onModelSelect: vi.fn(),
  contextChoice: 'standard', onContextChoiceSelect: vi.fn(), effortOptions: adjustable, effortValue: null,
  effortKnown: true, effortDefaultValue: 'high', onEffortSelect: vi.fn(),
  permissionOptions: [{ value: 'default', label: 'Ask', description: 'Ask first' }],
  permissionValue: 'default', onPermissionSelect: vi.fn(), ...overrides
 };
}
const effortRow = () => document.querySelector<HTMLElement>('.mcp [data-row="effort"]');

describe('phone effort slot across late capability changes', () => {
 it('keeps a pinned unknown value visible but never offers unreported levels', () => {
  render(MobileComposerControlsSheet, props({ sheet: 'setup', effortKnown: false, effortOptions: [], effortValue: 'ultra', effortExplanation: UNKNOWN_EFFORT }));
  expect(effortRow()?.dataset.effortPinned).toBe('ultra');
  expect(effortRow()?.textContent).toBe('Effort: ultra');
  expect(screen.queryByRole('radio', { name: 'Ultra' })).toBeNull();
 });
});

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
  render(MobileComposerControlsSheet, props({ sheet: 'setup' }));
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

describe('the swipe for More belongs to the first page', () => {
 const swipe = async (target: Element, dy: number) => {
  for (const [type, y] of [['touchstart', 400], ['touchmove', 400 + dy / 2], ['touchmove', 400 + dy], ['touchend', 400 + dy]] as const) {
   const event = new Event(type, { bubbles: true, cancelable: true });
   Object.assign(event, { touches: type === 'touchend' ? [] : [{ identifier: 1, clientX: 100, clientY: y, target }] });
   target.dispatchEvent(event);
  }
  await tick();
 };
 const page = (name: string) => document.querySelector<HTMLElement>(`.mcp-page[data-page="${name}"] .mcp-scroll`)!;
 const more = () => document.querySelector<HTMLElement>('.mcp .phone-menu-more')!;

 it('leaves Setup’s More as it was while a page covers it', async () => {
  const onClose = vi.fn();
  render(MobileComposerControlsSheet, props({ sheet: 'setup', onClose }));
  await tick();
  await swipe(page('main'), -80);
  expect(more().getAttribute('aria-expanded')).toBe('true');
  const opener = document.querySelector<HTMLElement>('.mcp [data-row="usage"]')!;
  await fireEvent.click(opener);
  expect(page('usage').parentElement!.classList.contains('active')).toBe(true);

  await swipe(page('usage'), 200);
  expect(more().getAttribute('aria-expanded')).toBe('true');
  expect(opener.isConnected).toBe(true);
  await fireEvent.click(screen.getByRole('button', { name: 'Back to Setup' }));
  await tick();
  expect(document.activeElement).toBe(opener);

  // Back on the first page the swipe closes More, never the sheet; and a page
  // over a closed More does not open it.
  await swipe(page('main'), 200);
  expect(more().getAttribute('aria-expanded')).toBe('false');
  await fireEvent.click(document.querySelector<HTMLElement>('.mcp [data-model-in-use]')!);
  await swipe(page('model'), -80);
  expect(more().getAttribute('aria-expanded')).toBe('false');
  expect(onClose).not.toHaveBeenCalled();
 });
});

describe('the running count the sheet reports to the context line', () => {
 it('counts a chat this one started as running work, beside its tasks', () => {
  const started = {
   id: 'm1', role: 'assistant', content: '', type: 'tool_use', toolName: 'mcp__fluid_bundled__mcp__builtins__StartSession',
   toolInput: { title: 'Clean worktrees' }, toolStatus: 'complete', toolResult: JSON.stringify({ session_id: 'chat-a' })
  };
  (activeSession as unknown as { set: (v: unknown) => void }).set({ sessionId: 's1', messages: [started], activeTasks: [] });
  (streamingSessions as unknown as { set: (v: unknown) => void }).set(new Set(['chat-a']));
  const onTasksChange = vi.fn();
  render(MobileComposerControlsSheet, props({ onTasksChange }));
  // The context line's Tasks button shows the count and reads the label out.
  expect(onTasksChange).toHaveBeenLastCalledWith({ shown: true, running: 1, label: '1 task running: 1 chat' });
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
