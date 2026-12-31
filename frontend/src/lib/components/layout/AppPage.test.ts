/** Render the shared desktop/mobile bootstrap, with chrome and backend I/O isolated. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { createRawSnippet, tick } from 'svelte';
import { get, type Writable } from 'svelte/store';
import type { AppShellProps } from './app-shell';
import { _resetProseQuestions, proseQuestionSessions, rememberLeavingProseQuestion } from '$lib/stores/session/prose-questions';
import type { ViewType } from '$lib/stores/layout.svelte';
type ActiveView = { type: ViewType; sessionId?: string | null };

const mocks = vi.hoisted(() => ({
 init: vi.fn(), newChat: vi.fn(), resolveComposerDefaultsAfterCatalog: vi.fn(), destroy: vi.fn(), reconcileSessionMode: vi.fn(), reconcileDraftAgent: vi.fn(),
 load: vi.fn(), openFeaturePage: vi.fn(), openChat: vi.fn(), openSession: vi.fn(), initGlobalStt: vi.fn(),
 openSettingsAddress: vi.fn(), getOwnerAgent: vi.fn(), listOpen: vi.fn(),
}));
vi.mock('$lib/stores/auth.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { isAuthenticated: writable(true), isAdmin: writable(true), auth: writable({ status: null }) };
});
vi.mock('$lib/stores/active-session', async () => {
 const { writable } = await import('svelte/store');
 return { activeSession: { ...writable({ sessionId: null, draft: '', project: null }), ...mocks }, backgroundPermissions: writable(new Map()), streamingSessions: writable(new Map()) };
});
vi.mock('$lib/stores/app-data.svelte', async () => {
 const { writable } = await import('svelte/store');
 return {
  profiles: writable([]), projects: writable([]), sessions: writable([]), sessionsTagFilter: writable(null), clusterProjects: writable([]), projectCatalogReady: writable(false), clusterCatalogIncomplete: writable(false),
  appData: { current: { profiles: [], profilesLoaded: true, sessions: [] }, loadProfiles: mocks.load, loadSessions: mocks.load,
   loadProjects: mocks.load, loadClusterProjects: mocks.load, loadApiUserSessions: mocks.load, listOpenApiUserSession: mocks.listOpen },
 };
});
vi.mock('$lib/stores/layout.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { activeView: writable(null), sidebarCollapsed: writable(false), sidebarOverlay: writable(false),
  layout: { openFeaturePage: mocks.openFeaturePage, openChat: mocks.openChat, setSidebarCollapsed: vi.fn() } };
});
vi.mock('$lib/stores/sessionMode.svelte', () => ({ appMode: { current: 'code', set: vi.fn() } }));
vi.mock('$lib/services/session-navigation', () => ({ openSession: mocks.openSession, openSessionFromList: mocks.openSession, visitSession: mocks.openSession, followChatHistory: vi.fn() }));
vi.mock('$lib/navigation/overlay-history.svelte', () => ({ installOverlayHistory: () => () => {}, openSettingsAddress: mocks.openSettingsAddress }));
vi.mock('$lib/services/keyboard', () => ({ NOT_HANDLED: Symbol('not-handled'), registerShortcut: vi.fn(() => ({ unregister: vi.fn() })) }));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));
vi.mock('$lib/services/resource-sync', () => ({ resourceSync: { invalidate: vi.fn(), subscribe: vi.fn(() => () => {}) } }));
vi.mock('$lib/services/globalStt', () => ({ initGlobalStt: mocks.initGlobalStt }));
vi.mock('$lib/api/client', () => ({ getTags: vi.fn().mockResolvedValue([]) }));
vi.mock('$lib/api/owner-agent', () => ({ getOwnerAgent: mocks.getOwnerAgent, startOwnerAgent: vi.fn(), retireOwnerAgent: vi.fn() }));
// These are unrelated shell peripherals. The production AppPage lifecycle and
// its actual shell callback wiring below remain mounted and exercised.
vi.mock('$lib/components/voice/VoiceIsland.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/KeyboardShortcutsModal.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/ImportSessionModal.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/TagManager.svelte', () => ({ default: () => ({}) }));
vi.mock('$lib/components/SpotlightSearch.svelte', () => ({ default: () => ({}) }));
import AppPage from './AppPage.svelte';
import { needsYou, needsYouElsewhere } from '$lib/stores/needs-you.svelte';
import { registerShortcut } from '$lib/services/keyboard';
import { activeView, layout, sidebarCollapsed, sidebarOverlay } from '$lib/stores/layout.svelte';
import { activeSession } from '$lib/stores/active-session';
import { isAdmin } from '$lib/stores/auth.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { sessions as sessionList } from '$lib/stores/app-data.svelte';
import { backgroundPermissions, streamingSessions } from '$lib/stores/active-session';
const active = activeSession as unknown as Writable<{ sessionId: string | null; draft: string; project: null }>;
const admin = isAdmin as unknown as Writable<boolean>;
const views = activeView as unknown as Writable<ActiveView | null>;
const collapsed = sidebarCollapsed as unknown as Writable<boolean>;
const overlay = sidebarOverlay as unknown as Writable<boolean>;
const shell = createRawSnippet<[AppShellProps]>(props => ({
 render: () => '<div><button>New conversation</button><button>Open chat B</button></div>',
 setup: element => {
  const [fresh, pick] = element.querySelectorAll('button');
  fresh.onclick = () => props().onNewSession();
  // A pick from the sidebar or the phone drawer.
  pick.onclick = () => props().onOpenSession('chat-b');
 },
}));
const boot = async () => { render(AppPage, { shell }); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce()); };
const emptyView: ActiveView = { type: 'session', sessionId: null };
beforeEach(() => {
 vi.clearAllMocks(); window.history.replaceState({}, '', '/'); mocks.getOwnerAgent.mockResolvedValue(null);
 admin.set(true); active.set({ sessionId: null, draft: '', project: null }); views.set(emptyView);
 collapsed.set(false); overlay.set(false);
 mocks.init.mockResolvedValue(undefined); mocks.load.mockResolvedValue(undefined);
 mocks.initGlobalStt.mockReturnValue(vi.fn()); mocks.reconcileSessionMode.mockReturnValue('code');
 mocks.newChat.mockImplementation(() => active.set({ sessionId: null, draft: '', project: null }));
 mocks.openChat.mockImplementation(id => views.set({ type: 'session', sessionId: id }));
 mocks.openFeaturePage.mockImplementation(type => views.set({ type }));
 mocks.openSession.mockImplementation(id => { views.set({ type: 'session', sessionId: id }); active.set({ sessionId: id, draft: '', project: null }); });
});
afterEach(() => { cleanup(); vi.unstubAllEnvs(); platform.set('desktop'); });

describe('AppPage initial landing', () => {
 // #371 step 5: the Assistant landing is gone; an empty start is the new-session composer.
 it('lands an owner with no layout snapshot on the new-session composer', async () => {
  views.set(null); await boot();
  expect(mocks.newChat).toHaveBeenCalledOnce(); expect(mocks.openChat).toHaveBeenCalledWith(null);
  expect(mocks.openFeaturePage).not.toHaveBeenCalled(); expect(get(activeView)).toEqual(emptyView);
 });
 // #975: opening the phone drawer is not a New conversation navigation.
 it('keeps a drawer opened during bootstrap, but still closes it for explicit New conversation', async () => {
  let release!: () => void;
  mocks.load.mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  views.set(null); overlay.set(true); collapsed.set(true);
  render(AppPage, { shell });
  await waitFor(() => expect(mocks.load).toHaveBeenCalled());
  collapsed.set(false); await tick();
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.newChat).toHaveBeenCalledOnce();
  expect(get(activeView)).toEqual(emptyView);
  expect(layout.setSidebarCollapsed).not.toHaveBeenCalled();

  await fireEvent.click(screen.getByRole('button', { name: 'New conversation' }));
  expect(layout.setSidebarCollapsed).toHaveBeenCalledExactlyOnceWith(true);
  expect(mocks.newChat).toHaveBeenCalledTimes(2);
  // The explicit navigation follows on rAF: settle it before the next test.
  await waitFor(() => expect(mocks.openChat).toHaveBeenCalledTimes(2));
 });
 it('treats serialized empty Tiptap content as empty, not a meaningful draft', async () => {
  views.set(null);
  active.set({ sessionId: null, draft: JSON.stringify({ type: 'doc', content: [{ type: 'paragraph' }] }), project: null });
  await boot(); expect(mocks.newChat).toHaveBeenCalledOnce(); expect(mocks.openFeaturePage).not.toHaveBeenCalled();
 });
 it.each(['Finish my question', JSON.stringify({ type: 'doc', content: [{ type: 'paragraph', content: [{ type: 'fileChip', attrs: { name: 'notes.txt' } }] }] })])('preserves meaningful composer content', async draft => {
  active.set({ sessionId: null, draft, project: null }); await boot();
  expect(mocks.openFeaturePage).not.toHaveBeenCalled(); expect(mocks.newChat).not.toHaveBeenCalled();
  expect(get(active).draft).toBe(draft);
 });
 it('preserves a draft even when the layout snapshot is missing', async () => {
  views.set(null); active.set({ sessionId: null, draft: 'Keep this thought', project: null });
  await boot(); expect(mocks.openChat).toHaveBeenCalledWith(null);
  expect(mocks.newChat).not.toHaveBeenCalled(); expect(get(active).draft).toBe('Keep this thought');
 });
 // An API user's older chat is in neither list, however it was opened.
 it('looks up the row of the restored chat and of each chat opened later, once', async () => {
  views.set({ type: 'session', sessionId: 'work' }); active.set({ sessionId: 'work', draft: '', project: null });
  await boot(); await waitFor(() => expect(mocks.listOpen).toHaveBeenCalledOnce());
  active.set({ sessionId: 'work', draft: 'typing', project: null }); await tick();
  expect(mocks.listOpen).toHaveBeenCalledOnce();
  active.set({ sessionId: 'older', draft: '', project: null }); await tick();
  expect(mocks.listOpen).toHaveBeenCalledTimes(2);
 });
 it('preserves an already selected work session', async () => {
  views.set({ type: 'session', sessionId: 'work' }); active.set({ sessionId: 'work', draft: '', project: null });
  await boot(); expect(mocks.openFeaturePage).not.toHaveBeenCalled(); expect(mocks.openChat).not.toHaveBeenCalled();
  expect(get(activeView)).toEqual({ type: 'session', sessionId: 'work' });
 });
 it('restores work when no layout view is saved', async () => {
  views.set(null); active.set({ sessionId: 'work', draft: '', project: null }); await boot();
  expect(mocks.openChat).toHaveBeenCalledWith('work'); expect(mocks.openFeaturePage).not.toHaveBeenCalled();
 });
 it('still clears a stale restored transcript when no first send claimed boot', async () => {
  active.set({ sessionId: 'old-work', draft: '', project: null, messages: [{ role: 'user', content: 'old message' }] } as never);
  await boot();
  expect(mocks.newChat).toHaveBeenCalledOnce();
  expect(get(activeView)).toEqual(emptyView);
  expect(get(active).sessionId).toBeNull();
 });
 // #1636: until this settles, the composer shows New Chat while a send goes to
 // the old session, then the late newChat wipes it from view.
 it('settles explicit new-chat intent before the startup loads finish', async () => {
  let release!: () => void; mocks.load.mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  active.set({ sessionId: 'old-work', draft: '', project: null }); render(AppPage, { shell });
  await waitFor(() => expect(mocks.newChat).toHaveBeenCalledOnce());
  expect(mocks.load).toHaveBeenCalled(); expect(mocks.initGlobalStt).not.toHaveBeenCalled();
  // A send during the loads creates a session; finishing startup keeps it.
  active.set({ sessionId: 'sent-during-load', draft: '', project: null });
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.newChat).toHaveBeenCalledOnce(); expect(mocks.openFeaturePage).not.toHaveBeenCalled();
  expect(get(active).sessionId).toBe('sent-during-load');
  // The remembered project and branch resolve against the loaded catalog.
  expect(mocks.resolveComposerDefaultsAfterCatalog).toHaveBeenCalledOnce();
 });
 // #811: a returning visit (the layout saved New Chat, nothing restored) whose
 // first message is typed and sent while the loads run. The reconcile took the
 // chat that send created for a stale backend session and closed it: the chat
 // existed (sidebar) but the page went back to an empty New Chat.
 it('keeps the chat a send created during the startup loads when the layout saved New Chat', async () => {
  let release!: () => void; mocks.load.mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  render(AppPage, { shell });
  await waitFor(() => expect(mocks.load).toHaveBeenCalled());
  active.set({ sessionId: 'sent-during-load', draft: '', project: null });
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.newChat).not.toHaveBeenCalled();
  expect(get(active).sessionId).toBe('sent-during-load');
  // The layout follows the created chat, so a reload reopens it.
  await waitFor(() => expect(get(activeView)).toEqual({ type: 'session', sessionId: 'sent-during-load' }));
 });
 it('keeps a first send still creating its chat when the startup loads end (no layout snapshot)', async () => {
  let release!: () => void; mocks.load.mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  views.set(null); render(AppPage, { shell });
  await waitFor(() => expect(mocks.load).toHaveBeenCalled());
  // The send cleared the draft and shows its message; the session id is not back yet.
  active.set({ sessionId: null, draft: '', project: null, messages: [{ role: 'user' }] } as never);
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.newChat).not.toHaveBeenCalled(); expect(mocks.openChat).toHaveBeenCalledWith(null);
  expect((get(active) as unknown as { messages: unknown[] }).messages).toHaveLength(1);
 });
 // #1636 review: the composer holds a send until the catalog answers, so the
 // catalog starts loading alongside init instead of after it.
 it('starts all independent bootstrap reads alongside init without reconciling early', async () => {
  let finishInit!: () => void; mocks.init.mockReturnValue(new Promise<void>(resolve => { finishInit = resolve; }));
  render(AppPage, { shell });
  await waitFor(() => expect(mocks.load).toHaveBeenCalledTimes(5));
  expect(mocks.reconcileDraftAgent).not.toHaveBeenCalled();
  expect(mocks.resolveComposerDefaultsAfterCatalog).not.toHaveBeenCalled();
  finishInit(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.resolveComposerDefaultsAfterCatalog).toHaveBeenCalledOnce();
  expect(mocks.reconcileDraftAgent).toHaveBeenCalledOnce();
 });
 it('does not replace another feature destination', async () => {
  views.set({ type: 'profile' }); await boot();
  expect(mocks.openFeaturePage).not.toHaveBeenCalled(); expect(get(activeView)?.type).toBe('profile');
 });
 it('lands non-owners on the same composer', async () => {
  admin.set(false); await boot(); expect(mocks.openFeaturePage).not.toHaveBeenCalled();
  expect(get(activeView)).toEqual(emptyView);
 });
 it('does not override New conversation clicked while startup data is loading', async () => {
  let release!: () => void; mocks.init.mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  render(AppPage, { shell }); await fireEvent.click(screen.getByRole('button', { name: 'New conversation' }));
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.openFeaturePage).not.toHaveBeenCalled(); expect(get(activeView)?.type).toBe('session');
 });
 // #1859: Ctrl+N pressed while the page was on screen and one load still ran was dropped.
 it('opens a new chat for Ctrl+N pressed while the startup loads run', async () => {
  let release!: () => void; mocks.load.mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  views.set({ type: 'settings' }); window.history.replaceState({}, '', '/?settings=memory');
  const page = render(AppPage, { shell });
  await waitFor(() => expect(registerShortcut).toHaveBeenCalled());
  vi.mocked(registerShortcut).mock.calls.find(([shortcut]) => shortcut.id === 'new-chat')![0].action();
  expect(mocks.newChat).toHaveBeenCalledOnce(); expect(get(activeView)).toEqual(emptyView);
  release(); await waitFor(() => expect(mocks.openSettingsAddress).toHaveBeenCalledExactlyOnceWith('?settings=memory', true));
  expect(mocks.newChat).toHaveBeenCalledOnce(); expect(get(activeView)).toEqual(emptyView);
  const registered = vi.mocked(registerShortcut).mock.results.map(result => result.value.unregister);
  page.unmount();
  for (const unregister of registered) expect(unregister).toHaveBeenCalledOnce();
 });
 // Signed out while the page still started: its keys and listeners would win over the next page's.
 it.each(['init', 'load'] as const)('starts nothing more once it is gone while %s is pending', async pending => {
  let release!: () => void; mocks[pending].mockReturnValue(new Promise<void>(resolve => { release = resolve; }));
  const added = vi.spyOn(window, 'addEventListener'), removed = vi.spyOn(window, 'removeEventListener'), onDocument = vi.spyOn(document, 'addEventListener');
  try {
   const page = render(AppPage, { shell });
   await waitFor(() => expect(pending === 'init' ? mocks.init : registerShortcut).toHaveBeenCalled());
   const traversal = added.mock.calls.filter(([type]) => type === 'popstate');
   expect(traversal).toHaveLength(1);
   page.unmount(); expect(removed).toHaveBeenCalledWith('popstate', traversal[0][1]);
   added.mockClear(); onDocument.mockClear(); vi.mocked(registerShortcut).mockClear();
   release(); await new Promise(resolve => setTimeout(resolve));
   window.dispatchEvent(new CustomEvent('open-session', { detail: { sessionId: 'agent-chat' } }));
   expect(mocks.openSession).not.toHaveBeenCalled(); expect(registerShortcut).not.toHaveBeenCalled();
   expect(added).not.toHaveBeenCalled(); expect(onDocument).not.toHaveBeenCalled();
   expect(mocks.initGlobalStt).not.toHaveBeenCalled(); expect(mocks.openSettingsAddress).not.toHaveBeenCalled();
  } finally { added.mockRestore(); removed.mockRestore(); onDocument.mockRestore(); }
 });
 it('lets explicit session deep-links take priority', async () => {
  mocks.init.mockImplementation(async (opts?: { deepLinkSessionId?: string }) => {
   if (opts?.deepLinkSessionId) active.set({ sessionId: opts.deepLinkSessionId, draft: '', project: null });
  });
  window.history.replaceState({}, '', '/?session=notification-task'); await boot();
  expect(mocks.init).toHaveBeenCalledWith({ deepLinkSessionId: 'notification-task' });
  // The linked chat has been open since init: boot reopens it, which is not
  // navigation and so does not call off a send waiting on it (#1350).
  expect(mocks.openSession).toHaveBeenCalledWith('notification-task', undefined, { reopen: true });
  // No feature page is mounted first (its requests would race the deep link).
  expect(mocks.openFeaturePage).not.toHaveBeenCalled();
  expect(get(activeView)).toEqual({ type: 'session', sessionId: 'notification-task' });
  expect(window.location.search).toBe('');
  // A chat link outranks a Settings address: Settings opens on nothing.
  await waitFor(() => expect(mocks.openSettingsAddress).toHaveBeenCalledWith('', false));
 });
 it('a chat picked from the sidebar while the app loaded outranks the Settings address', async () => {
  let release!: () => void;
  mocks.init.mockImplementation(() => new Promise<void>(resolve => { release = resolve; }));
  window.history.replaceState({}, '', '/?settings=memory');
  const view = render(AppPage, { shell });
  await waitFor(() => expect(mocks.init).toHaveBeenCalled());
  await fireEvent.click(view.getByRole('button', { name: 'Open chat B' }));
  expect(mocks.openSession).toHaveBeenCalledWith('chat-b');
  release(); await waitFor(() => expect(mocks.openSettingsAddress).toHaveBeenCalledWith('?settings=memory', true));
  expect(mocks.openSettingsAddress).not.toHaveBeenCalledWith('?settings=memory', false);
 });
 it('shows the linked chat from the first frame, never the chat the tab had open (#1923)', async () => {
  // The tab was last on chat A; the link names chat B.
  views.set({ type: 'session', sessionId: 'chat-a' });
  let release!: () => void;
  mocks.init.mockImplementation((opts?: { deepLinkSessionId?: string }) => {
   if (opts?.deepLinkSessionId) active.set({ sessionId: opts.deepLinkSessionId, draft: '', project: null });
   return new Promise<void>(resolve => { release = resolve; });
  });
  window.history.replaceState({}, '', '/?session=chat-b');
  render(AppPage, { shell });
  // Before init (and the first loads) settle, the view and the store are on B.
  await waitFor(() => expect(mocks.init).toHaveBeenCalledWith({ deepLinkSessionId: 'chat-b' }));
  expect(get(activeView)).toEqual({ type: 'session', sessionId: 'chat-b' });
  expect(get(active).sessionId).toBe('chat-b');
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.openSession).toHaveBeenCalledWith('chat-b', undefined, { reopen: true });
  expect(mocks.openSession.mock.calls.map(call => call[0])).not.toContain('chat-a');
 });
 it('does not pull the user back to the link once they left it while it loaded', async () => {
  let release!: () => void;
  mocks.init.mockImplementation((opts?: { deepLinkSessionId?: string }) => {
   if (opts?.deepLinkSessionId) active.set({ sessionId: opts.deepLinkSessionId, draft: '', project: null });
   return new Promise<void>(resolve => { release = resolve; });
  });
  window.history.replaceState({}, '', '/?session=gone-id');
  render(AppPage, { shell });
  await waitFor(() => expect(mocks.init).toHaveBeenCalled());
  // The link answered 404 (store fell back to a new chat), or the user moved on.
  active.set({ sessionId: null, draft: '', project: null });
  release(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.openSession).not.toHaveBeenCalled();
  expect(mocks.openFeaturePage).not.toHaveBeenCalled();
  expect(window.location.search).toBe('');
 });
});

// Spec §5: the tab title carries the one "Needs you" count, the open
// session's own prompts and prose question included.
describe('AppPage tab title', () => {
 const list = sessionList as unknown as Writable<unknown[]>;
 const attention = backgroundPermissions as unknown as Writable<Map<string, { count: number; kind: string }>>;
 const streaming = streamingSessions as unknown as Writable<Map<string, unknown>>;
 const asked = [{ id: 'u1', role: 'user', content: 'Deploy it' }, { id: 'a1', role: 'assistant', type: 'text', content: 'Staging too, or prod only?' }];
 afterEach(() => { list.set([]); attention.set(new Map()); streaming.set(new Map()); _resetProseQuestions(); });

 it('drops a remembered prose question when a list refresh shows a later user message (#2249)', async () => {
  const rev = (seq: number) => ({ last_user_message_seq: seq, last_user_message_epoch: 'evt-1' });
  const positioned = asked.map((m, i) => ({ ...m, seq: 4 + i, epoch: 'evt-1' }));
  list.set([{ id: 'work', status: 'active', ...rev(4) }, { id: 'other', status: 'active' }]);
  views.set({ type: 'session', sessionId: 'other' });
  active.set({ sessionId: 'other', messages: [], draft: '', project: null, pendingPermissions: [], pendingQuestions: [] } as never);
  rememberLeavingProseQuestion('work', positioned as never, rev(4));
  await boot();
  await waitFor(() => expect(document.title).toBe('(1) AI Shuffle'));
  // Working time and a revision at or before the question are not an answer.
  list.set([{ id: 'work', status: 'active', ...rev(5), work_started_at: '2026-10-11T10:01:00Z' }, { id: 'other', status: 'active' }]);
  await tick();
  expect(document.title).toBe('(1) AI Shuffle');
  // Answered from another device: the refreshed row carries a later seq.
  list.set([{ id: 'work', status: 'active', ...rev(6) }, { id: 'other', status: 'active' }]);
  await waitFor(() => expect(document.title).toBe('AI Shuffle'));
  expect(get(proseQuestionSessions).has('work')).toBe(false);
 });

 it('works the waiting list out only for the phone shell', async () => {
  list.set([{ id: 'asks', status: 'active', is_active: true }]);
  attention.set(new Map([['asks', { count: 1, kind: 'question' }]]));
  await boot();
  await waitFor(() => expect(document.title).toBe('(1) AI Shuffle'));
  expect(needsYou.ids).toEqual([]);
 });

 it('leaves out a chat whose remembered question a new, queued or stopped turn has passed, as the drawer does', async () => {
  platform.set('mobile');
  const row = (id: string, more: object = {}) => ({ id, status: 'active', is_active: true, ...more });
  const rows = [row('waits'), row('runs'), row('queued', { start_queued: true }), row('stopped', { last_turn_stopped: true })];
  list.set(rows);
  for (const { id } of rows) rememberLeavingProseQuestion(id, asked as never);
  streaming.set(new Map([['runs', {}]]));
  await boot();
  await waitFor(() => expect(needsYou.ids).toEqual(['waits']));
 });

 it('counts a waiting chat from the moment its snooze runs out, before the server wakes it', async () => {
  platform.set('mobile');
  list.set([{ id: 'late', status: 'active', is_active: false, snoozed_until: new Date(Date.now() + 400).toISOString(), last_turn_failed: true },
   { id: 'later', status: 'active', is_active: false, snoozed_until: new Date(Date.now() + 3_600_000).toISOString(), last_turn_failed: true }]);
  await boot();
  await waitFor(() => expect(needsYou.failed).toEqual(['late']), { timeout: 2000 });
 });

 it('names the waiting chats for the phone shell, without the settled or the open one', async () => {
  platform.set('mobile');
  list.set([{ id: 'asks', status: 'active', is_active: true }, { id: 'settled', status: 'active', is_active: false }, { id: 'quiet', status: 'active', is_active: true }]);
  attention.set(new Map([['asks', { count: 2, kind: 'question' }], ['settled', { count: 1, kind: 'permission' }]]));
  await boot();
  await waitFor(() => expect(needsYou.ids).toEqual(['asks']));
  expect(needsYouElsewhere('quiet')).toEqual(['asks']);
  expect(needsYouElsewhere('asks')).toEqual([]);
  attention.set(new Map());
  await waitFor(() => expect(needsYou.ids).toEqual([]));
 });

 it('names a failed chat with the waiting ones, as the sidebar lane does, and leaves the title to prompts', async () => {
  platform.set('mobile');
  const row = (id: string, more: object = {}) => ({ id, status: 'active', is_active: true, ...more });
  list.set([row('failed', { last_turn_failed: true }), row('asks'), row('retrying', { last_turn_failed: true }),
   row('settled', { last_turn_failed: true, is_active: false }), row('hidden', { last_turn_failed: true, hidden: true })]);
  attention.set(new Map([['asks', { count: 1, kind: 'question' }]]));
  streaming.set(new Map([['retrying', {}]]));
  await boot();
  await waitFor(() => expect(needsYou.ids).toEqual(['asks', 'failed']));
  expect(needsYou.failed).toEqual(['failed']);
  expect(document.title).toBe('(1) AI Shuffle');
  streaming.set(new Map());
  await waitFor(() => expect(needsYou.failed).toEqual(['failed', 'retrying']));
 });

 it('counts the agent once while its row says Needs you, whatever waits there', async () => {
  const agent = { id: 'agent-1', name: 'Agent', conversation_session_id: 'conv', home_device_id: null, status: 'idle', waiting_count: 0, needs_reply: false };
  const told = async (change: object, title: string) => {
   mocks.getOwnerAgent.mockResolvedValue({ ...agent, ...change });
   document.dispatchEvent(new Event('visibilitychange'));
   await waitFor(() => expect(document.title).toBe(title));
  };
  mocks.getOwnerAgent.mockResolvedValue({ ...agent, waiting_count: 3 });
  list.set([{ id: 'conv', status: 'active' }, { id: 'other', status: 'active' }]);
  await boot();
  await waitFor(() => expect(document.title).toBe('(1) AI Shuffle'));  // One agent, not three actions.
  // A question card beside the actions, and two of them: still one.
  attention.set(new Map([['conv', { count: 2, kind: 'question' }]])); await tick();
  expect(document.title).toBe('(1) AI Shuffle');
  await told({}, '(1) AI Shuffle');
  attention.set(new Map([['other', { count: 2, kind: 'question' }]]));  // An ordinary chat counts as before.
  await waitFor(() => expect(document.title).toBe('(2) AI Shuffle'));
  await told({ needs_reply: true }, '(3) AI Shuffle');
  await told({}, '(2) AI Shuffle');
  attention.set(new Map());
  await waitFor(() => expect(document.title).toBe('AI Shuffle'));
  // Not in this list yet: the row, and so the title, go by the agent alone.
  list.set([]);
  await told({ waiting_count: 1 }, '(1) AI Shuffle');
 });
});

describe('AppPage memory health answer (#1042)', () => {
 // Signing out swaps AppPage for the sign-in gate, so the forgetting must
 // happen as the page goes, not in an effect that would see signed-out state.
 it('forgets the owner answer when the page unmounts (sign-out) and when owner rights go', async () => {
  const { memoryHealth } = await import('$lib/stores/memory-health.svelte');
  const reset = vi.spyOn(memoryHealth, 'reset');
  try {
   const view = render(AppPage, { shell });
   await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
   expect(reset).not.toHaveBeenCalled();
   admin.set(false); await tick();
   expect(reset).toHaveBeenCalledOnce();
   admin.set(true); await tick();
   expect(reset).toHaveBeenCalledOnce();
   view.unmount();
   expect(reset).toHaveBeenCalledTimes(2);
  } finally {
   reset.mockRestore();
  }
 });

 // #2261: the agent's pending actions hold email bodies and recipients.
 it('forgets the agent’s actions with the agent on sign-out and when owner rights go', async () => {
  const { agentActions } = await import('$lib/stores/agentActions.svelte');
  const reset = vi.spyOn(agentActions, 'reset');
  try {
   const view = render(AppPage, { shell });
   await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
   expect(reset).not.toHaveBeenCalled();
   admin.set(false); await tick();
   expect(reset).toHaveBeenCalledOnce();
   admin.set(true); await tick();
   view.unmount();
   expect(reset).toHaveBeenCalledTimes(2);
  } finally {
   reset.mockRestore();
  }
 });
});

describe('AppPage open-session event', () => {
 // The Android app sends this for a notification tapped during a call, when it cannot reload the page.
 const open = (detail: unknown) => window.dispatchEvent(new CustomEvent('open-session', { detail }));
 const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
 // A tap while the startup loads run (#1859).
 const duringLoads = async (address: string) => {
  let load!: () => void; mocks.load.mockReturnValue(new Promise<void>(resolve => { load = resolve; }));
  window.history.replaceState({}, '', address);
  render(AppPage, { shell }); await waitFor(() => expect(registerShortcut).toHaveBeenCalled());
  return load;
 };
 it('keeps an already open chat over the Settings address the app loaded on', async () => {
  views.set({ type: 'session', sessionId: 'agent-chat' }); active.set({ sessionId: 'agent-chat', draft: '', project: null });
  const load = await duringLoads('/?settings=memory');
  open({ sessionId: 'agent-chat' });
  load(); await waitFor(() => expect(mocks.openSettingsAddress).toHaveBeenCalledExactlyOnceWith('?settings=memory', true));
  expect(mocks.openSession).not.toHaveBeenCalled();
 });
 it('still finishes a link to the same chat', async () => {
  active.set({ sessionId: 'agent-chat', draft: '', project: null });
  const load = await duringLoads('/?session=agent-chat');
  open({ sessionId: 'agent-chat' });
  load(); await waitFor(() => expect(mocks.initGlobalStt).toHaveBeenCalledOnce());
  expect(mocks.openSession).toHaveBeenCalledExactlyOnceWith('agent-chat', undefined, { reopen: true });
 });
 it('shows the named post, once the chat is open and also when it already was', async () => {
  const { pendingFocus } = await import('$lib/stores/deep-link-focus');
  const chatAtFocus: unknown[] = [];
  const stop = pendingFocus.subscribe(focus => { if (focus) chatAtFocus.push([focus.postId, get(active).sessionId]); });
  try {
   await boot();
   open({ sessionId: 'agent-chat', focus: 'task-progress:t.1' }); await frame();
   expect(mocks.openSession).toHaveBeenCalledExactlyOnceWith('agent-chat');
   open({ sessionId: 'agent-chat', focus: 'post-2' }); await frame();
   expect(mocks.openSession).toHaveBeenCalledOnce();
   expect(chatAtFocus).toEqual([['task-progress:t.1', 'agent-chat'], ['post-2', 'agent-chat']]);
   open({ sessionId: 'chat-b', focus: '<post>' }); open({ sessionId: 'chat-b' }); await frame();
   expect(mocks.openSession).toHaveBeenLastCalledWith('chat-b');
   expect(chatAtFocus).toHaveLength(2);
  } finally { stop(); pendingFocus.set(null); }
 });
});
