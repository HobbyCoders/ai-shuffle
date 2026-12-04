import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
const mocks = vi.hoisted(() => ({ get: vi.fn(), sessions: vi.fn() }));
vi.mock('$lib/api/client', () => ({ api: { get: mocks.get } }));
vi.mock('$lib/api/sessions', () => ({ searchSessionsPaginated: mocks.sessions }));
// The Terminal page is listed only when the worker's terminal probe says yes.
const terminalTargets = vi.hoisted(() => vi.fn());
vi.mock('$lib/api/terminals', async (importOriginal) => {
 const actual = await importOriginal<typeof import('$lib/api/terminals')>();
 return { ...actual, terminalsApi: { ...actual.terminalsApi, targets: terminalTargets } };
});
import { terminals } from '$lib/stores/terminals.svelte';
import { TerminalApiError } from '$lib/api/terminals';
import SpotlightSearch from './SpotlightSearch.svelte';

const props = () => ({ visible: true, sessions: [], onClose: vi.fn(), onSelectSession: vi.fn(),
 onSelectAgent: vi.fn(), onNewChat: vi.fn(), onOpenSettings: vi.fn(), onOpenFeature: vi.fn() });
async function search(query: string) {
 await fireEvent.input(screen.getByRole('textbox'), { target: { value: query } });
 await vi.advanceTimersByTimeAsync(260);
 await tick();
}
beforeEach(() => {
 vi.useFakeTimers();
 Element.prototype.scrollIntoView = vi.fn();
 mocks.get.mockReset().mockImplementation(async (path: string) => {
  if (path === '/agents') return [{ id: 'agent', name: 'Orchid agent' }];
  if (path === '/mcp/servers') return [{ name: 'Orchid MCP', scope: 'user', env: { SECRET: 'never-render' } }];
  if (path === '/plugins/installed') return [{ id: 'plugin', name: 'Orchid plugin' }];
  if (path.startsWith('/notes?')) return [{ id: 'note', title: 'Orchid note', content: 'Saved orchid details' }];
  if (path.startsWith('/documentation/')) return { results: [{ category: 'features', slug: 'orchid', title: 'Orchid guide', snippets: ['Orchid help'] }] };
  return [];
 });
 terminals.reset();
 terminalTargets.mockReset().mockRejectedValue(new TerminalApiError('Only the owner can use terminals.', 403, 'http_403'));
 mocks.sessions.mockReset().mockResolvedValue({ items: [{ id: 'session', title: 'Unrelated title', match_type: 'content', match_snippet: 'Assistant discussed orchid' }] });
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('universal search', () => {
 it('reaches chat matches past the first twenty without duplicates', async () => {
  mocks.sessions.mockImplementation(async (_q, { offset }) => ({
   items: Array.from({ length: offset ? 5 : 20 }, (_, i) => ({ id: `chat-${offset + i}`, title: `History ${offset + i}` })),
   total: 25, offset, limit: 20, has_more: offset === 0
  }));
  const p = props(); render(SpotlightSearch, { props: p }); await search('history');
  expect(screen.queryByText('History 24')).toBeNull();
  await fireEvent.click(screen.getByRole('button', { name: 'More chat results' }));
  await tick();
  expect(screen.getAllByText('History 0')).toHaveLength(1);
  expect(screen.queryByRole('button', { name: 'More chat results' })).toBeNull();
  await fireEvent.click(screen.getByText('History 24'));
  expect(p.onSelectSession).toHaveBeenCalledWith(expect.objectContaining({ id: 'chat-24' }));
 });

 it('ends a repeated continuation page instead of offering an endless no-op', async () => {
  mocks.sessions.mockImplementation(async (_q, { offset }) => ({
   items: [{ id: 'chat-0', title: 'Repeated history' }], total: 100, offset, limit: 20, has_more: true
  }));
  render(SpotlightSearch, { props: props() }); await search('history');
  const more = screen.getByRole('button', { name: 'More chat results' });
  more.focus();
  expect(await fireEvent.keyDown(more, { key: 'Enter' })).toBe(true);
  await fireEvent.click(more); await tick();
  expect(screen.getAllByText('Repeated history')).toHaveLength(1);
  expect(screen.queryByRole('button', { name: 'More chat results' })).toBeNull();
 });

 it('starts without hardcoded sessions or agents and keeps quick actions', () => {
  render(SpotlightSearch, { props: props() });
  expect(screen.queryByRole('region', { name: 'Chats' })).toBeNull();
  expect(screen.queryByRole('region', { name: 'Agents' })).toBeNull();
  expect(screen.getByText('New conversation')).toBeTruthy();
  expect(mocks.get).not.toHaveBeenCalled();
 });
 it('groups only matching results and opens content-only sessions', async () => {
  const p = props(); render(SpotlightSearch, { props: p });
  await search('orchid');
  for (const name of ['Chats', 'Agents', 'MCP servers', 'Plugins', 'Notes', 'Documentation'])
   expect(screen.getByRole('region', { name })).toBeTruthy();
  expect(screen.queryByRole('region', { name: 'Hooks' })).toBeNull();
  expect(screen.queryByText('never-render')).toBeNull();
  await fireEvent.click(screen.getByText('Unrelated title'));
  expect(p.onSelectSession).toHaveBeenCalledWith(expect.objectContaining({ id: 'session' }));
 });
 it('keeps backend highlight snippets readable without rendering marker HTML', async () => {
  mocks.sessions.mockResolvedValue({ items: [{ id: 'old-session', title: 'Historical result',
   match_type: 'content', match_snippet: 'Earlier <b>orchid</b> and **orchid** <img src=x onerror=alert(1)>' }] });
  const p = props(); render(SpotlightSearch, { props: p }); await search('orchid');
  const result = screen.getByText('Historical result').closest('button')!;
  // Plain text: the marks, the Markdown and the HTML all go.
  expect(result.textContent).toContain('Earlier orchid and orchid');
  expect(result.querySelector('b, img, script')).toBeNull();
  expect(result.textContent).not.toContain('**');
  expect(result.textContent).not.toContain('<img');
  await fireEvent.click(result);
  expect(p.onSelectSession).toHaveBeenCalledWith(expect.objectContaining({ id: 'old-session' }));
 });
 it('debounces and searches all sessions, not just the current project', async () => {
  render(SpotlightSearch, { props: { ...props(), currentProjectId: 'project' } });
  for (const value of ['o', 'or', 'orchid']) await fireEvent.input(screen.getByRole('textbox'), { target: { value } });
  await vi.advanceTimersByTimeAsync(260);
  expect(mocks.sessions).toHaveBeenCalledExactlyOnceWith('orchid', { limit: 20, offset: 0, adminOnly: true });
 });
 it('keeps keyboard indices aligned across dynamic groups', async () => {
  const p = props(); render(SpotlightSearch, { props: p }); await search('orchid');
  await fireEvent.keyDown(window, { key: 'ArrowDown' });
  await fireEvent.keyDown(window, { key: 'Enter' });
  expect(p.onSelectAgent).toHaveBeenCalledWith('agent');
 });
 it('Enter on a Tab-focused result leaves activation to that button, not the arrow selection', async () => {
  const p = props(); render(SpotlightSearch, { props: p }); await search('orchid');
  const note = screen.getByText('Orchid note').closest('button')!;
  note.focus();
  const notPrevented = await fireEvent.keyDown(note, { key: 'Enter' });
  expect(notPrevented).toBe(true);
  expect(p.onSelectSession).not.toHaveBeenCalled();
 });
 it('returns focus to the opener when the palette closes', async () => {
  const opener = document.createElement('button'); document.body.appendChild(opener); opener.focus();
  const p = props(); const view = render(SpotlightSearch, { props: p }); await tick(); await Promise.resolve();
  expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Search everything' }));
  await view.rerender({ ...p, visible: false }); await tick();
  expect(document.activeElement).toBe(opener);
  opener.remove();
 });
 it('opens the selected note and doc, not just their list', async () => {
  const p = props(); render(SpotlightSearch, { props: p }); await search('orchid');
  await fireEvent.click(screen.getByText('Orchid note'));
  expect(p.onOpenFeature).toHaveBeenCalledWith('notes', 'note');
  await fireEvent.click(screen.getByText('Orchid guide'));
  expect(p.onOpenFeature).toHaveBeenCalledWith('docs', 'features/orchid');
 });
 it('does not let an old request repopulate a cleared query', async () => {
  let resolve!: (result: unknown) => void;
  mocks.sessions.mockReturnValueOnce(new Promise(r => { resolve = r; }));
  render(SpotlightSearch, { props: props() }); await search('orchid'); await search('');
  resolve({ items: [{ id: 'old', title: 'Stale result' }] }); await tick(); await vi.advanceTimersByTimeAsync(1);
  expect(screen.queryByText('Stale result')).toBeNull();
 });
 it('invalidates an old result during the next debounce window', async () => {
  let resolve!: (result: unknown) => void;
  mocks.sessions.mockReturnValueOnce(new Promise(r => { resolve = r; }));
  render(SpotlightSearch, { props: props() }); await search('old');
  await fireEvent.input(screen.getByRole('textbox'), { target: { value: 'new' } });
  resolve({ items: [{ id: 'old', title: 'Stale result' }] }); await tick(); await vi.advanceTimersByTimeAsync(1);
  expect(screen.queryByText('Stale result')).toBeNull();
 });
 it('reports partial failures while keeping successful sources', async () => {
  mocks.sessions.mockRejectedValue(new Error('offline'));
  render(SpotlightSearch, { props: props() }); await search('orchid');
  expect(screen.getByText('Orchid note')).toBeTruthy();
  expect(screen.getByText('Could not search: Chats. Try again.')).toBeTruthy();
 });
 it('refreshes configuration on reopen', async () => {
  const p = props(); const view = render(SpotlightSearch, { props: p }); await search('orchid');
  await search('other');
  expect(mocks.get.mock.calls.filter(([path]) => path === '/agents')).toHaveLength(1);
  await view.rerender({ ...p, visible: false }); await view.rerender(p); await search('orchid');
  expect(mocks.get.mock.calls.filter(([path]) => path === '/agents')).toHaveLength(2);
 });
 // Results that answer later go below the rows already shown, and the status
 // line they replace sits below too, so nothing on screen moves (#1600).
 it('adds slower results below the local rows without moving them', async () => {
  let resolve!: (result: unknown) => void;
  mocks.sessions.mockReturnValueOnce(new Promise(r => { resolve = r; }));
  render(SpotlightSearch, { props: props() }); await search('new');
  const action = screen.getByText('New conversation').closest('button')!;
  const status = screen.getByRole('status');
  expect(status.textContent).toBe('Searching…');
  expect(action.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  resolve({ items: [{ id: 'chat', title: 'A new chat' }] }); await vi.advanceTimersByTimeAsync(1); await tick();
  const chat = screen.getByText('A new chat');
  expect(screen.getByText('New conversation').closest('button')).toBe(action);
  expect(action.compareDocumentPosition(chat) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(action.getAttribute('data-index')).toBe('0');
 });
 it('lists the Terminal page only when this viewer may open shells', async () => {
  terminalTargets.mockResolvedValue({ worker: { id: 'w', name: 'ServerWorker', platform: 'linux' }, supported: true,
   unsupported_reason: null, targets: [], shells: [{ name: 'bash', default: true }], default_shell: 'bash',
   default_folder: { path: '/workspace', source: 'workspace' }, limit: 8, open: 0 });
  const p = props(); render(SpotlightSearch, { props: p });
  await terminals.ensureCapability(); await search('terminal');
  expect(terminalTargets).toHaveBeenCalledWith(null);
  await fireEvent.click(screen.getByText('Terminal'));
  expect(p.onOpenFeature).toHaveBeenCalledWith('terminal', undefined);
 });
 it('leaves the Terminal page out for a refused viewer', async () => {
  render(SpotlightSearch, { props: props() });
  await terminals.ensureCapability(); await search('terminal');
  expect(terminals.capability.status).toBe('denied');
  expect(screen.queryByText('Terminal')).toBeNull();
 });
});

describe('settings in search', () => {
 it('lists matching settings first and opens the exact row', async () => {
  const onOpenSetting = vi.fn();
  const p = { ...props(), onOpenSetting };
  // The palette loads the settings index on open; warm the module cache.
  await import('$lib/settings/search');
  render(SpotlightSearch, { props: p });
  await vi.waitFor(async () => { await search('time zone'); expect(screen.getByRole('region', { name: 'Settings' })).toBeTruthy(); }, { timeout: 5000 });
  const first = screen.getByRole('region', { name: 'Settings' }).querySelector('button')!;
  expect(first.textContent).toContain('Time zone');
  // The first row overall, so Enter opens it.
  expect(first.getAttribute('data-index')).toBe('0');
  await fireEvent.keyDown(window, { key: 'Enter' });
  expect(onOpenSetting).toHaveBeenCalledWith({ category: 'general', anchor: 'general.timezone' });
  expect(p.onClose).toHaveBeenCalled();
 });
 it('shows Hooks once: one Settings row, no App pages twin, no "Hooks, Hooks"', async () => {
  const p = { ...props(), onOpenSetting: vi.fn() };
  await import('$lib/settings/search');
  render(SpotlightSearch, { props: p });
  await vi.waitFor(async () => { await search('hooks'); expect(screen.getByRole('region', { name: 'Settings' })).toBeTruthy(); }, { timeout: 5000 });
  const rows = [...document.querySelectorAll('.spotlight-item')].map(row => row.textContent ?? '');
  expect(rows.filter(text => text.trim().startsWith('Hooks'))).toHaveLength(1);
  expect(rows.join('\n')).not.toContain('Hooks, Hooks');
  expect(screen.queryByRole('region', { name: 'App pages' })?.textContent ?? '').not.toContain('Hooks');
 });
 it('leaves settings out when the page cannot open one', async () => {
  render(SpotlightSearch, { props: props() });
  await search('time zone');
  expect(screen.queryByRole('region', { name: 'Settings' })).toBeNull();
 });
});
