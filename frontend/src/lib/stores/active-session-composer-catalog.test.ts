import { beforeEach, expect, it, vi } from 'vitest';
const mocks = vi.hoisted(() => ({
 adapters: new Map<string, { apply(value: unknown): void }>(),
 prefixes: new Map<string, any>(),
 catalog: { projects: [] as {id: string}[], clusterProjects: [] as Record<string, unknown>[], profiles: [], sessions: [] },
 catalogLoaded: false,
 catalogIncomplete: false,
}));
vi.mock('$lib/services/preferences', () => ({ preferenceSync: {
 register: (key: string, adapter: { apply(value: unknown): void }) => mocks.adapters.set(key, adapter),
 save: vi.fn(), registerPrefix: (key:string, factory:any) => mocks.prefixes.set(key,factory), reconnect: vi.fn(async () => {}),
} }));
vi.mock('./app-data.svelte', () => ({ appData: { get current() { return mocks.catalog; }, get projectCatalogLoaded() { return mocks.catalogLoaded; }, get clusterCatalogIncomplete() { return mocks.catalogIncomplete; } } }));
vi.mock('./git.svelte', () => ({git:{get current() { return {projectId:'local-clone', hydrated:true, stale:false, status:{is_git_repo:true}}; }, subscribe:vi.fn()}}));
vi.mock('./session/ws-connection', () => ({ createWsConnection: () => ({
 connect: vi.fn(), disconnect: vi.fn(), send: vi.fn(), isConnected: () => false,
 resetLastMessageTime: vi.fn(), resetReconnectAttempts: vi.fn(), destroy: vi.fn(),
}) }));
let active: (typeof import('./active-session'))['activeSession'];
const linked = { project_v2_id: 'repo', local_project_id: 'local-clone', remote_only: false, origin:'https://example.com/repo' };
beforeEach(async () => {
 vi.resetModules(); localStorage.clear(); sessionStorage.clear(); mocks.adapters.clear();
 mocks.catalog.projects = []; mocks.catalog.clusterProjects = []; mocks.catalogLoaded = false; mocks.catalogIncomplete = false;
 active = (await import('./active-session')).activeSession;
 Object.assign(active.current, { mode: 'code', sessionId: null, draft: '', worktreeBranch: '' });
});
// A compose holding a project by its shared id only (picked or restored before
// this worker's catalog answered) while the account's defaults arrive. The
// owner's remembered project itself is never applied to a compose.
async function receiveDefaults(projectId = 'foreign-clone') {
 Object.assign(active.current, { project: '', projectV2Id: 'repo' });
 mocks.prefixes.get('composer.projectWorktree.')('composer.projectWorktree.shared%3Arepo').apply({intent:'worktree', checkout:{ kind: 'branch', projectId, projectV2Id: 'repo',
  branch: 'topic/remote', baseBranch: 'develop', createNew: true }});
 mocks.adapters.get('composer.model')!.apply('sonnet');
 mocks.adapters.get('composer.modelEfforts')!.apply({sonnet:'max'});
 await Promise.resolve();
}
it.each(['local-first', 'cluster-first'])('defers a branch until both catalog halves resolve the local project (%s)', async order => {
 await receiveDefaults();
 expect(active.current).toMatchObject({ project: '', projectV2Id: 'repo', worktreeBranch: '', modelOverride: 'sonnet', effortLevelOverride: 'max' });
 if (order === 'local-first') mocks.catalog.projects = [{ id: 'local-clone' }];
 else mocks.catalog.clusterProjects = [linked];
 active.applyComposerDefaults();
 expect(active.current.worktreeBranch).toBe('');
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [linked];
 active.applyComposerDefaults();
 expect(active.current).toMatchObject({ project: 'local-clone', projectV2Id: 'repo',
  worktreeBranch: 'topic/remote', worktreeBaseBranch: 'develop', worktreeCreateNewBranch: true,
  modelOverride: 'sonnet', effortLevelOverride: 'max' });
});
it('restores a known remote-only project branch without requiring a local clone', async () => {
 await receiveDefaults('');
 expect(active.current.worktreeBranch).toBe('');
 mocks.catalog.clusterProjects = [{ project_v2_id: 'repo', local_project_id: null, remote_only: true, origin:'https://example.com/repo' }];
 active.applyComposerDefaults();
 expect(active.current).toMatchObject({ project: '', projectV2Id: 'repo', worktreeBranch: 'topic/remote' });
});
it.each(['draft', 'branch'])('preserves a local %s staged while catalogs are loading', async kind => {
 await receiveDefaults();
 if (kind === 'draft') active.setDraft('Do not reroute this draft');
 else active.setCheckout({kind:'branch',branch:'topic/mine'});
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [linked];
 active.applyComposerDefaults();
 expect(active.current.project).toBe('');
 expect(kind === 'draft' ? active.current.draft : active.current.worktreeBranch)
  .toBe(kind === 'draft' ? 'Do not reroute this draft' : 'topic/mine');
});
// #1636 review: a send held for the catalog must leave on the remembered
// branch, not an auto-named one, even when text was typed while it loaded.
it('never moves an idle compose onto a project picked on another device', async () => {
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [linked]; mocks.catalogLoaded = true;
 Object.assign(active.current, { mode: 'chat', project: '', projectV2Id: null });
 mocks.adapters.get('composer.project')!.apply({ projectId: 'foreign-clone', projectV2Id: 'repo' });
 await Promise.resolve();
 active.resolveComposerDefaultsAfterCatalog();
 expect(active.current).toMatchObject({ mode: 'chat', project: '', projectV2Id: null, worktreeBranch: '' });
 expect(active.composerAwaitingProjectCatalog).toBe(false);
});
// #434: a new session whose project was deleted (here, or on another tab or
// worker) must not keep sending into it, even under a typed draft.
it.each([
 ['local', { projectId: 'local-clone', projectV2Id: 'repo' }],
 ['remote-only', { projectId: '', projectV2Id: 'repo' }],
])('drops a deleted %s project from a new session', async (_kind, pick) => {
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [linked]; mocks.catalogLoaded = true;
 active.setProject(pick.projectId, pick.projectV2Id);
 active.setDraft('typed for the old project');
 expect(active.current).toMatchObject({ project: pick.projectId, projectV2Id: 'repo' });

 mocks.catalog.projects = []; mocks.catalog.clusterProjects = [];
 active.dropMissingProject();

 expect(active.current).toMatchObject({ project: '', projectV2Id: null, draft: 'typed for the old project' });
});
// A remote-only project's sole owner answered too slowly: the catalog that
// omits it is marked incomplete and proves nothing, so the binding stays.
it('keeps a remote-only project a partial cluster catalog leaves out', async () => {
 const remote = { project_v2_id: 'repo', local_project_id: null, remote_only: true, origin:'https://example.com/repo' };
 mocks.catalog.clusterProjects = [remote]; mocks.catalogLoaded = true;
 active.setProject('', 'repo');
 active.setDraft('for the remote project');

 mocks.catalog.clusterProjects = []; mocks.catalogIncomplete = true;
 active.dropMissingProject();
 expect(active.current).toMatchObject({ project: '', projectV2Id: 'repo', draft: 'for the remote project' });

 mocks.catalogIncomplete = false; // A complete answer that still omits it does.
 active.dropMissingProject();
 expect(active.current).toMatchObject({ project: '', projectV2Id: null, draft: 'for the remote project' });
});
// The same, idle: live sync's `projects` tick runs applyComposerDefaults()
// before dropMissingProject(), and an empty composer takes those defaults.
it('keeps an idle remote-only pick through a live-sync tick on a partial catalog', async () => {
 const remote = { project_v2_id: 'repo', local_project_id: null, remote_only: true, origin:'https://example.com/repo' };
 const tick = () => { active.applyComposerDefaults(); active.dropMissingProject(); };
 mocks.catalog.clusterProjects = [remote]; mocks.catalogLoaded = true;
 active.setProject('', 'repo', { user: true });
 expect(active.current).toMatchObject({ mode: 'code', project: '', projectV2Id: 'repo', draft: '' });

 mocks.catalog.clusterProjects = []; mocks.catalogIncomplete = true;
 tick();
 expect(active.current).toMatchObject({ mode: 'code', project: '', projectV2Id: 'repo', draft: '' });

 mocks.catalog.clusterProjects = [remote]; mocks.catalogIncomplete = false; // The owner answers again.
 tick();
 expect(active.current).toMatchObject({ mode: 'code', project: '', projectV2Id: 'repo' });

 mocks.catalog.clusterProjects = []; // A complete answer without it: gone.
 tick();
 expect(active.current).toMatchObject({ mode: 'chat', project: '', projectV2Id: null });
});
// The exception is for shared-only picks: a restored local project this worker's
// own `/projects` no longer lists is gone even while an unrelated peer times
// out. Boot resolves the catalog without calling dropMissingProject().
it('drops a restored local pick whose project is gone, even on a partial catalog', async () => {
 Object.assign(active.current, { mode: 'code', project: 'local-clone', projectV2Id: 'repo' });
 active.applyComposerDefaults();
 expect(active.current).toMatchObject({ mode: 'code', project: 'local-clone', projectV2Id: 'repo' });

 mocks.catalog.projects = []; mocks.catalog.clusterProjects = [];
 mocks.catalogIncomplete = true; mocks.catalogLoaded = true;
 active.resolveComposerDefaultsAfterCatalog();
 expect(active.current).toMatchObject({ mode: 'chat', project: '', projectV2Id: null });
});
// Aimed at another worker, a local ID gone here says nothing about the target:
// the pick keeps its shared ID, the partial catalog proves nothing, and the
// target's next complete answer still finds it bound.
it('keeps a restored pick aimed at another worker on its shared ID when the local copy is gone', async () => {
 const onB = { project_v2_id: 'repo', local_project_id: null, remote_only: true, origin:'https://example.com/repo' };
 Object.assign(active.current, { mode: 'code', project: 'local-clone', projectV2Id: 'repo', deviceIntent: { id: 'worker-b', name: 'B' } });
 active.applyComposerDefaults();

 mocks.catalog.projects = []; mocks.catalog.clusterProjects = [];
 mocks.catalogIncomplete = true; mocks.catalogLoaded = true;
 active.resolveComposerDefaultsAfterCatalog();
 expect(active.current).toMatchObject({ mode: 'code', project: '', projectV2Id: 'repo', deviceIntent: { id: 'worker-b' } });

 mocks.catalog.clusterProjects = [onB]; mocks.catalogIncomplete = false; // B answers.
 active.applyComposerDefaults(); active.dropMissingProject();
 expect(active.current).toMatchObject({ mode: 'code', project: '', projectV2Id: 'repo', deviceIntent: { id: 'worker-b' } });
});
// The same under a typed draft, where live sync's dropMissingProject() judges it.
it.each([
 ['another worker', { id: 'worker-b', name: 'B' }, { project: '', projectV2Id: 'repo' }],
 ['this worker', null, { project: '', projectV2Id: null }],
])('judges a gone local copy under a draft aimed at %s', async (_where, deviceIntent, expected) => {
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [linked]; mocks.catalogLoaded = true;
 active.setProject('local-clone', 'repo');
 Object.assign(active.current, { deviceIntent });
 active.setDraft('for the project');

 mocks.catalog.projects = []; mocks.catalog.clusterProjects = []; mocks.catalogIncomplete = true;
 active.dropMissingProject();
 expect(active.current).toMatchObject({ ...expected, draft: 'for the project' });
});
it('keeps a project that is still listed, and waits for the catalog before judging', async () => {
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [linked]; mocks.catalogLoaded = true;
 active.setProject('local-clone', 'repo');
 active.dropMissingProject();
 expect(active.current).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });

 mocks.catalog.projects = []; mocks.catalogLoaded = false;
 active.dropMissingProject();
 expect(active.current).toMatchObject({ project: 'local-clone', projectV2Id: 'repo' });
});
it('never unbinds an open chat whose project was deleted', async () => {
 mocks.catalog.projects = []; mocks.catalog.clusterProjects = []; mocks.catalogLoaded = true;
 Object.assign(active.current, { sessionId: 'open-chat', project: 'gone', projectV2Id: 'pv2-gone' });
 active.dropMissingProject();
 expect(active.current).toMatchObject({ sessionId: 'open-chat', project: 'gone', projectV2Id: 'pv2-gone' });
});
it('follows a proven local catalog identity replacement without losing the branch', async () => {
 const previous = { ...linked, project_v2_id: 'local-identity', origin: 'local:local-clone' };
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [previous]; mocks.catalogLoaded = true;
 active.setProject('local-clone', 'local-identity');
 const {composerPreferences:p} = await import('./composer-preferences');
 p.rememberWorktreeIntent({projectId:'local-clone', projectV2Id:'local-identity'}, 'worktree');
 p.rememberCheckout({projectId:'local-clone', projectV2Id:'local-identity'}, {kind:'branch', projectId:'local-clone', projectV2Id:'local-identity', branch:'topic/keep', baseBranch:'main', createNew:true});
 active.applyComposerDefaults();
 active.setDraft('keep my draft');

 active.linkDiscoveredProjects([linked]); // Called before app-data replaces the previous catalog.
 mocks.catalog.clusterProjects = [linked];
 active.dropMissingProject();
 expect(active.current).toMatchObject({project:'local-clone', projectV2Id:'repo', draft:'keep my draft', worktreeBranch:'topic/keep'});
 expect(p.current.project).toEqual({projectId:'local-clone', projectV2Id:'repo'});
 expect(p.worktreeForProject({projectId:'local-clone', projectV2Id:'repo'}).checkout).toMatchObject({projectV2Id:'repo', branch:'topic/keep'});
});
it.each(['unproven', 'still-listed'])('does not reroute a %s shared identity by a coincidentally matching local ID', async kind => {
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalogLoaded = true;
 const previous = { ...linked, project_v2_id: 'old-identity' };
 mocks.catalog.clusterProjects = kind === 'unproven' ? [] : [previous];
 active.setProject('local-clone', 'old-identity');
 active.linkDiscoveredProjects(kind === 'still-listed' ? [previous, linked] : [linked]);
 const {composerPreferences:p} = await import('./composer-preferences');
 expect(p.current.project).toEqual({projectId:'local-clone', projectV2Id:'old-identity'});
 expect(active.current).toMatchObject({project:'local-clone', projectV2Id:'old-identity'});
});
it('keeps an open chat bound to its original identity when its project links', async () => {
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [{ ...linked, project_v2_id:'local-identity' }]; mocks.catalogLoaded = true;
 active.setProject('local-clone', 'local-identity');
 Object.assign(active.current, { sessionId:'bound-chat' });
 active.linkDiscoveredProjects([linked]);
 expect(active.current).toMatchObject({sessionId:'bound-chat', project:'local-clone', projectV2Id:'local-identity'});
});
it('moves a New Chat compose parked behind an open chat, keeping its draft and branch', async () => {
 vi.stubGlobal('fetch', vi.fn(async () => new Response('{}'))); // New Chat persists in the background.
 const previous = { ...linked, project_v2_id: 'local-identity', origin: 'local:local-clone' };
 mocks.catalog.projects = [{ id: 'local-clone' }]; mocks.catalog.clusterProjects = [previous]; mocks.catalogLoaded = true;
 active.setProject('local-clone', 'local-identity', { user: true });
 active.setDraft('parked draft'); active.setCheckout({kind:'branch',branch:'topic/parked'});
 active.newChat(); // Caches the compose under the New Chat key.
 Object.assign(active.current, { sessionId: 'open-chat', draft: '' }); // Another chat on the same project is open.
 active.linkDiscoveredProjects([linked]);
 mocks.catalog.clusterProjects = [linked];
 expect(active.current).toMatchObject({ sessionId: 'open-chat', projectV2Id: 'local-identity' });
 active.newChat();
 const { sessionEphemeralCache } = await import('./session-cache');
 expect(sessionEphemeralCache.restore('open-chat')).toMatchObject({ project: 'local-clone', projectV2Id: 'local-identity' });
 active.applyComposerDefaults(); active.dropMissingProject();
 expect(active.current).toMatchObject({ sessionId: null, project: 'local-clone', projectV2Id: 'repo', draft: 'parked draft', worktreeBranch: 'topic/parked' });
 vi.unstubAllGlobals();
});
