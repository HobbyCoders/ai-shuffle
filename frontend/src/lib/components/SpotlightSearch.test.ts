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
  expect(screen.getByRole('heading', { name: 'Chats 20+' })).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'More chat results' }));
  await tick();
  expect(screen.getAllByText('History 0')).toHaveLength(1);
  expect(screen.queryByRole('button', { name: 'More chat results' })).toBeNull();
  expect(screen.getByRole('heading', { name: 'Chats 25' })).toBeTruthy();
  await fireEvent.click(screen.getByText('History 24'));
  expect(p.onSelectSession).toHaveBeenCalledWith(expect.objectContaining({ id: 'chat-24' }));
 });
 describe('a chat search still under way', () => {
  const answers = new Map<string, (value: unknown) => void>();
  const signals: AbortSignal[] = [];
  beforeEach(() => {
   answers.clear(); signals.length = 0;
   mocks.sessions.mockImplementation((query, { signal }) => new Promise((resolve, reject) => {
    answers.set(query, resolve); signals.push(signal);
    signal.addEventListener('abort', () => reject(new DOMException('The operation was aborted.', 'AbortError')));
   }));
  });
  const page = (title: string, more = false) => ({ items: [{ id: title, title }], total: 2, offset: 0, limit: 20, has_more: more });

  it('is stopped by the next letter, before the pause that starts the new one', async () => {
   render(SpotlightSearch, { props: props() });
   await search('zeb');
   await fireEvent.input(screen.getByRole('textbox'), { target: { value: 'zebra' } });
   expect(signals.map(signal => signal.aborted)).toEqual([true]);
   await vi.advanceTimersByTimeAsync(260);
   answers.get('zeb')!(page('Old answer'));
   answers.get('zebra')!(page('New answer'));
   await vi.advanceTimersByTimeAsync(1);
   expect(signals.map(signal => signal.aborted)).toEqual([true, false]);
   expect(screen.getByText('New answer')).toBeTruthy();
   expect(screen.queryByText('Old answer')).toBeNull();
   expect(screen.queryByText(/Could not search/)).toBeNull();
  });
  it.each([
   ['clearing the text', () => fireEvent.input(screen.getByRole('textbox'), { target: { value: '' } })],
   ['closing the search', (rerender: (p: object) => Promise<void>) => rerender({ visible: false })]
  ])('is stopped by %s, without an error', async (_name, act) => {
   const { rerender } = render(SpotlightSearch, { props: props() });
   await search('zebra');
   await act(rerender);
   await vi.advanceTimersByTimeAsync(300);
   expect(signals.map(signal => signal.aborted)).toEqual([true]);
   expect(screen.queryByText(/Could not search/)).toBeNull();
  });
  it('is stopped while it loads more, without an error', async () => {
   render(SpotlightSearch, { props: props() });
   await search('zebra');
   answers.get('zebra')!(page('First page', true));
   await vi.advanceTimersByTimeAsync(1);
   await fireEvent.click(screen.getByRole('button', { name: 'More chat results' }));
   await fireEvent.input(screen.getByRole('textbox'), { target: { value: 'zebras' } });
   expect(signals.at(-1)!.aborted).toBe(true);
   await vi.advanceTimersByTimeAsync(1);
   expect(screen.queryByText(/Could not search/)).toBeNull();
  });
 });
 it.each([
  ['fails', () => Promise.reject(Object.assign(new Error('Gateway timeout'), { status: 504 }))],
  ['is answered without a page', () => Promise.resolve(undefined)] // 204: the server saw the client leave
 ])('does not call it "no results" when the chat search %s', async (_name, answer) => {
  mocks.get.mockImplementation(async (path: string) => path.startsWith('/documentation/') ? { results: [] } : []);
  mocks.sessions.mockImplementation(answer);
  render(SpotlightSearch, { props: props() });
  await search('qzx');
  expect(screen.getByRole('status').textContent).toBe('Could not search: Chats. Try again.');
  expect(screen.queryByText('No results found.')).toBeNull();
  mocks.sessions.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 20, has_more: false });
  await search('qzxy');
  expect(screen.getByText('No results found.')).toBeTruthy();
  expect(screen.queryByText(/Could not search/)).toBeNull();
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
 it('leaves the Terminal page out for a refused viewer', async () => {
  render(SpotlightSearch, { props: props() });
  await terminals.ensureCapability(); await search('terminal');
  expect(terminals.capability.status).toBe('denied');
  expect(screen.queryByText('Terminal')).toBeNull();
 });
});
