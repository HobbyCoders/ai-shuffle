import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { page } from '$app/state';
import { writable, type Writable } from 'svelte/store';
vi.mock('$app/navigation', () => ({ pushState: vi.fn(), goto: vi.fn() }));
vi.mock('$lib/services/watch-resources', () => ({ watchResources: vi.fn() }));
vi.mock('$lib/stores/app-data.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { projects: writable([]), sessions: writable([]), clusterProjects: writable([]), projectCatalogReady: writable(true), clusterCatalogIncomplete: writable(false), appData: { deleteProject: vi.fn(), updateProject: vi.fn() } };
});
vi.mock('$lib/stores/projects-overview', async () => {
 const { writable } = await import('svelte/store');
 return { projectsOverview: writable([]), projectsOverviewSupported: writable(false), loadProjectsOverview: vi.fn().mockResolvedValue(undefined), patchOverviewWorker: vi.fn() };
});
vi.mock('$lib/stores/worker-presence', async () => {
 const { writable } = await import('svelte/store');
 return { workerInstalls: writable(null), refreshWorkerPresence: vi.fn().mockResolvedValue([]) };
});
vi.mock('$lib/stores/layout.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { activeView: writable({ type: 'project' }), layout: { current: { sidebarOverlay: true, sidebarWidth: 320 }, setSidebarCollapsed: vi.fn() } };
});
vi.mock('$lib/stores/auth.svelte', async () => ({ isAdmin: (await import('svelte/store')).writable(true) }));
vi.mock('$lib/api/git', () => ({ getGitStatus: vi.fn().mockResolvedValue({ is_git_repo: true }) }));
vi.mock('$lib/components/git/InitRepoModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/stores/groups.svelte', async () => {
 const { writable } = await import('svelte/store');
 return { groups: Object.assign(writable({ projects: { groups: [], assignments: {} } }), { createGroup: vi.fn(), assignToGroup: vi.fn(), removeFromGroup: vi.fn(), deleteGroup: vi.fn() }) };
});
// A stub that records its props, so a test can read the worker table's project and answer for it.
vi.mock('./ProjectWorkersTab.svelte', async () => {
 const Empty = (await import('$lib/test-stubs/EmptyRouteDependency.svelte')).default as unknown as (...args: unknown[]) => unknown;
 return { default: vi.fn((...args: unknown[]) => Empty(...args)) };
});
vi.mock('./ProjectMcpTab.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('./ProjectAgentsTab.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('./ProjectHooksTab.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('./ProjectMemoryTab.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
vi.mock('$lib/api/project-workers', async (importOriginal) => ({ ...(await importOriginal<typeof import('$lib/api/project-workers')>()), getProjectRemovalPreview: vi.fn(), changeProjectRepository: vi.fn() }));
vi.mock('$lib/components/AddProjectModal.svelte', () => import('$lib/test-stubs/EmptyRouteDependency.svelte'));
import ProjectCard from './ProjectCard.svelte';
import ProjectWorkersTab from './ProjectWorkersTab.svelte';
import { appData, projects, sessions } from '$lib/stores/app-data.svelte';
import { backgroundPermissions } from '$lib/stores/active-session';
import { groups as groupsStore } from '$lib/stores/groups.svelte';
import { activeView } from '$lib/stores/layout.svelte';
import { platform } from '$lib/stores/platform.svelte';
import { projectsOverview, projectsOverviewSupported } from '$lib/stores/projects-overview';
const list = projects as unknown as Writable<any[]>;
const chats = sessions as unknown as Writable<any[]>;
const view = activeView as unknown as Writable<any>;
const overview = projectsOverview as Writable<any[]>;
const supported = projectsOverviewSupported as Writable<boolean>;
const groupState = groupsStore as unknown as Writable<any>;
/** Open the Settings tab and return its content. */
const openSettings = async () => {
 await fireEvent.click(screen.getByRole('tab', { name: 'Settings' }));
 return document.querySelector('[data-ui-project-settings]') as HTMLElement;
};
beforeEach(() => {
 platform.set('desktop'); page.state = {};
 vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
 vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
 Object.defineProperty(window, 'innerWidth', { value: 1440, configurable: true });
 chats.set([]); backgroundPermissions.set(new Map());
 list.set([{ id: 'one', name: 'One', path: '/one', session_count: 2 }, { id: 'two', name: 'Two', path: '/two' }]);
 view.set({ type: 'project' }); overview.set([]); supported.set(false);
 groupState.set({ projects: { groups: [], assignments: {} } });
});
afterEach(() => { cleanup(); platform.set('desktop'); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
/** Open one project from the list; nothing is open until someone asks for it. */
const open = async (name: string) => {
 await tick();
 await fireEvent.click(screen.getByRole('button', { name: new RegExp(`^Open ${name}`) }));
 await screen.findByRole('heading', { level: 2, name });
};
describe('Projects master/detail', () => {
 it('lists the projects with what is going on in each, and opens nothing by itself', async () => {
  chats.set([
   { id: 'a', title: 'Waits', project_id: 'one', is_active: true, status: 'idle', updated_at: '2026-01-01T00:00:00Z' },
   { id: 'b', title: 'Stopped', project_id: 'one', is_active: true, status: 'idle', last_turn_failed: true, updated_at: '2026-01-01T00:00:00Z' }
  ]);
  backgroundPermissions.set(new Map([['a', { questions: 0, count: 1, kind: 'permission' as const }]]));
  const { container } = render(ProjectCard);
  await tick();
  expect(screen.getByRole('heading', { level: 1, name: 'Projects' })).toBeTruthy();
  expect(container.querySelector('.page-name p')?.textContent).toBe('2 projects');
  expect(screen.queryByRole('heading', { level: 2 })).toBeNull();
  expect(screen.getByRole('button', { name: 'Open One' }).querySelector('.note')?.textContent).toBe('2 need you');
  expect(screen.getByRole('button', { name: 'Open Two' }).querySelector('.note')?.textContent).toBe('Nothing running');
  await open('One');
  expect(screen.getByRole('tab', { name: 'Chats' }).getAttribute('aria-selected')).toBe('true');
  expect(screen.getByRole('button', { name: /Stopped/ })).toBeTruthy();
  // The list stays beside it, and its name leads back (ViewShell.test.ts).
  expect(screen.getByRole('button', { name: 'Back to the Projects list' })).toBeTruthy();
 });
 it('puts the project that needs you first, and the rest keep their order', async () => {
  render(ProjectCard);
  await tick();
  const names = () => screen.getAllByRole('button', { name: /^Open / }).map((b) => b.getAttribute('aria-label'));
  expect(names()).toEqual(['Open One', 'Open Two']);
  chats.set([{ id: 'a', title: 'Waits', project_id: 'two', is_active: true, status: 'idle', updated_at: '2026-01-01T00:00:00Z' }]);
  backgroundPermissions.set(new Map([['a', { questions: 0, count: 1, kind: 'permission' as const }]]));
  await tick();
  expect(names()).toEqual(['Open Two', 'Open One']);
 });
 it('discards A’s dirty name when switching to B, but preserves same-project refreshes', async () => {
  render(ProjectCard);
  await open('One');
  await openSettings();
  const name = screen.getByPlaceholderText('Project name');
  await fireEvent.input(name, { target: { value: 'Unsaved A' } });
  list.set([{ id: 'one', name: 'Refreshed A', path: '/refreshed-a' }, { id: 'two', name: 'Two', path: '/two' }]);
  await tick();
  expect(screen.getByDisplayValue('Unsaved A')).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Open Two' }));
  // A project opens on its first tab, not on the one the last project was left on.
  expect(screen.getByRole('tab', { name: 'Settings' }).getAttribute('aria-selected')).toBe('false');
  await openSettings();
  expect((screen.getByPlaceholderText('Project name') as HTMLInputElement).value).toBe('Two');
  await fireEvent.input(screen.getByPlaceholderText('Project name'), { target: { value: 'Saved B' } });
  await fireEvent.keyDown(screen.getByPlaceholderText('Project name'), { key: 'Enter' });
  expect(appData.updateProject).toHaveBeenCalledWith('two', { name: 'Saved B' });
  expect(appData.updateProject).not.toHaveBeenCalledWith('two', { name: 'Unsaved A' });
 });
 it('honours a deep link after project data arrives, including on phone', async () => {
  platform.set('mobile'); list.set([]); view.set({ type: 'project', itemId: 'two' });
  render(ProjectCard); await tick();
  list.set([{ id: 'two', name: 'Two', path: '/two' }]);
  expect(await screen.findByRole('heading', { level: 2, name: 'Two' })).toBeTruthy();
 });
 it('opens remote projects on Workers, says how to set them up here, and keeps here/all filtering', async () => {
  supported.set(true);
  overview.set([{ project_v2_id: 'remote', local_project_id: null, name: 'Remote', kind: 'git', remote: 'github.com/example/remote', workers: [
   { install_id: 'self', device_name: 'Here', is_self: true, online: true, state: 'missing' },
   { install_id: 'peer', device_name: 'Peer', is_self: false, online: true, state: 'ready' }
  ] }]);
  render(ProjectCard);
  await open('Remote');
  expect(screen.getByRole('tab', { name: /^Workers/ }).getAttribute('aria-selected')).toBe('true');
  expect(screen.getByRole('tab', { name: /^Workers/ }).textContent).toContain('1 missing');
  expect(screen.queryByRole('tab', { name: 'General' })).toBeNull();
  // The Workers tab says it once (ProjectWorkersTab.test); Resources offers the setup too.
  await fireEvent.click(screen.getByRole('tab', { name: 'Resources' }));
  expect(screen.getByText(/Remote isn't on Here yet/)).toBeTruthy();
  await fireEvent.click(screen.getByRole('button', { name: 'Set up here' }));
  expect(screen.getByRole('tab', { name: /^Workers/ }).getAttribute('aria-selected')).toBe('true');
  // The chat starts where the project is: Peer.
  expect(screen.getByRole('button', { name: 'New chat on Peer' })).toBeTruthy();
  // One plain line under the name: where it comes from, not a row of chips.
  expect(document.querySelector('[data-ui-project-subtitle]')?.textContent).toBe('example/remote · 0 chats');
  expect(screen.queryByRole('button', { name: /^Repository/ })).toBeNull();
  expect(screen.queryByRole('heading', { name: 'Danger zone' })).toBeNull();
  await fireEvent.click(screen.getByRole('button', { name: 'On Here' }));
  expect(screen.queryByRole('button', { name: 'Open Remote (not on Here)' })).toBeNull();
  await fireEvent.click(screen.getByRole('button', { name: 'All workers' }));
  expect(screen.getByRole('button', { name: 'Open Remote (not on Here)' })).toBeTruthy();
 });
 it('changes a second local checkout of one origin in the Settings tab, never through the first one’s workers', async () => {
  supported.set(true);
  // One and Two are both clones of github.com/example/one on this worker; the
  // overview lists the logical project once, under One.
  overview.set([{ project_v2_id: 'pv2-one', local_project_id: 'one', name: 'One', kind: 'git', remote: 'github.com/example/one', workers: [
   { install_id: 'self', device_name: 'Here', is_self: true, online: true, state: 'ready' }
  ] }]);
  vi.mocked(appData.updateProject).mockClear().mockResolvedValue(undefined as never);
  const workersTab = vi.mocked(ProjectWorkersTab as unknown as (...args: unknown[]) => unknown);
  workersTab.mockClear();
  render(ProjectCard);
  await open('One');
  await fireEvent.click(screen.getByRole('tab', { name: /^Workers/ }));
  expect((workersTab.mock.calls.at(-1)![1] as { expectLocalId?: string | null }).expectLocalId).toBeNull();
  await open('Two');
  await fireEvent.click(screen.getByRole('tab', { name: /^Workers/ }));
  const props = workersTab.mock.calls.at(-1)![1] as { projectRef: unknown; expectLocalId?: string | null; onUnavailable?: () => void };
  expect(props.projectRef).toEqual({ project_id: 'two' });
  // The worker list must name Two; the stub answers as the real tab does for One's list.
  expect(props.expectLocalId).toBe('two');
  props.onUnavailable?.();
  await tick();
  expect(screen.queryByRole('tab', { name: /^Workers/ })).toBeNull();
  const drawer = await openSettings();
  await fireEvent.click(within(drawer).getByRole('button', { name: 'Change folder' }));
  await fireEvent.input(within(drawer).getByLabelText(/^New folder on/), { target: { value: '/workspace/example/two-moved' } });
  await fireEvent.click(within(drawer).getByRole('button', { name: 'Save folder' }));
  expect(appData.updateProject).toHaveBeenCalledWith('two', { path: '/workspace/example/two-moved' });
  expect(appData.updateProject).not.toHaveBeenCalledWith('one', expect.anything());
 });
 it('closes the detail of a project with no copy here once it leaves the list (a failed first clone)', async () => {
  supported.set(true); list.set([]);
  overview.set([{ project_v2_id: 'cloning', local_project_id: null, name: 'New clone', kind: 'git', remote: 'example/new-clone', workers: [
   { install_id: 'self', device_name: 'Here', is_self: true, online: true, state: 'setting_up' }
  ] }]);
  render(ProjectCard);
  await open('New clone');
  overview.set([]);
  await waitFor(() => expect(screen.queryByRole('heading', { level: 2, name: 'New clone' })).toBeNull());
 });
});
