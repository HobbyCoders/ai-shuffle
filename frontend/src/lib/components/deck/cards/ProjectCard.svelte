<script lang="ts">
	/** Projects uses the shared master/detail view; project and worker actions stay local to this page. */
	import { onDestroy, onMount, tick, untrack } from 'svelte';
	import { ViewShell, ViewPanel, ViewMain, PanelSearch, DetailPane, EmptyDetail, ListItem, Segmented, InlineBanner } from '$lib/components/layout/view';
	import { groups as groupsStore } from '$lib/stores/groups.svelte';
	import { platform } from '$lib/stores/platform.svelte';
	import { lastOpen } from '$lib/stores/view-panel.svelte';
	import { projects } from '$lib/stores/app-data.svelte';
	import { loadProjectsOverview, projectsOverview, projectsOverviewSupported } from '$lib/stores/projects-overview';
	import { Plus, FolderOpen, FolderGit2 } from 'lucide-svelte';
	import ProjectWorkersTab from './ProjectWorkersTab.svelte';
	import ProjectResourcesTab, { type ResourceId } from './ProjectResourcesTab.svelte';
	import ProjectSettingsTab from './ProjectSettingsTab.svelte';
	import ProjectRepositoryDialog from './ProjectRepositoryDialog.svelte';
	import ProjectNewChat from './ProjectNewChat.svelte';
	import AddProjectModal from '$lib/components/AddProjectModal.svelte';
	import { activeView } from '$lib/stores/layout.svelte';
	import type { ProjectKind, ProjectOverviewRow, ProjectRef, ProjectWorker, ProjectWorkersResponse } from '$lib/api/project-workers';
	import { SETUP_POLL_MS } from '$lib/stores/project-setup';
	import { hasProject, heldByNoWorker, isOnThisWorker, isRunning, missingCount, repositorySlug, selfWorker, filterGeometry, workerFilterSlot, startFilterDeadline, type FilterGeometry } from './project-workers-view';
	import { refreshWorkerPresence, workerInstalls } from '$lib/stores/worker-presence';
	import { workerDisplayName } from '$lib/components/ui/worker-name';
	import { chatStanding, RANK, standingOf } from '$lib/components/layout/chat-standing.svelte';
	import { glideFrom, placesIn } from '$lib/components/layout/sidebar/list-glide';
	import { formatAgo } from '$lib/components/layout/session-card-data';
	import ProjectChatsTab from './ProjectChatsTab.svelte';
	import './project-tabs.css';

	// Desktop: what is going on in each project, told as the side panel tells it.
	const desk = platform.isDesktop;
	const standing = desk ? chatStanding() : null;
	let now = $state(Date.now());
	onMount(() => {
		if (!desk) return;
		const clock = setInterval(() => { now = Date.now(); }, 30_000);
		return () => clearInterval(clock);
	});
	const chatsIn = (row: ListRow) => standing?.in({ localId: row.localId, projectV2Id: row.projectV2Id, linkGroupId: row.local?.link_group_id }) ?? [];
	/** The selected row's key: its logical id when known, else this worker's id. */
	let selectedKey = $state<string | null>(null);

	// The detail's views: its chats (desktop), its workers, this worker's resources, its settings.
	type DetailTab = 'chats' | 'workers' | 'resources' | 'settings';
	const FIRST_TAB: DetailTab = desk ? 'chats' : 'workers';
	let activeTab = $state<DetailTab>(FIRST_TAB);
	/** The worker whose details are open in Workers. */
	let selectedInstallId = $state<string | null>(null);
	/** The resource open in Resources. */
	let resourceSection = $state<ResourceId>('mcp');
	let showRepoDialog = $state(false);

	// Add project modal state
	let showAddModal = $state(false);

	// Search + worker filter
	let searchQuery = $state('');
	let workerFilter = $state<'all' | 'here'>('all');

	// ── Rows: the overview merged with this worker's projects ────────────────

	type LocalProject = (typeof $projects)[number];

	interface ListRow {
		key: string;
		name: string;
		localId: string | null;
		projectV2Id: string | null;
		path: string | null;
		kind: ProjectKind | null;
		remote: string | null;
		defaultBranch: string | null;
		sessionCount: number;
		workers: ProjectWorker[];
		onHere: boolean;
		local: LocalProject | undefined;
	}

	// Ask for the overview each time the page shows (it stays mounted while
	// hidden); live-sync's `projects` refresh keeps it fresh while it is used.
	const shown = $derived(($activeView?.type ?? 'project') === 'project');
	// Each visit decides the worker filter row's space afresh (filterGeometry): this visit's
	// answers, failures and deadline only, never a previous visit's.
	let overviewSettled = $state(false);
	let registryFailed = $state(false);
	let deadlinePassed = $state(false);
	let filterGeometryDecided = $state<FilterGeometry | null>(null);
	let visit = 0;
	$effect(() => {
		if (!shown) return;
		const id = ++visit;
		overviewSettled = false; registryFailed = false; deadlinePassed = false; filterGeometryDecided = null;
		void loadProjectsOverview().finally(() => { if (id === visit) overviewSettled = true; });
		// The registry decides the filter row's space when the overview is slower (filterGeometry).
		if (untrack(() => $workerInstalls) === null) refreshWorkerPresence().catch(() => { if (id === visit) registryFailed = true; });
		const cancelDeadline = startFilterDeadline(() => { if (id === visit) deadlinePassed = true; });
		return () => {
			cancelDeadline(); visit++;
			overviewSettled = false; registryFailed = false; deadlinePassed = false; filterGeometryDecided = null;
		};
	});

	const overviewOn = $derived($projectsOverviewSupported === true);
	const selfName = $derived.by(() => {
		for (const row of $projectsOverview) {
			const self = selfWorker(row.workers);
			if (self) return workerDisplayName(self.device_name, 'Local');
		}
		// Before the overview answers, the registry names this worker the same way.
		return workerDisplayName($workerInstalls?.find((i) => i.is_self)?.device_name, 'Local');
	});

	function fromOverview(row: ProjectOverviewRow): ListRow {
		const local = row.local_project_id ? $projects.find((p) => p.id === row.local_project_id) : undefined;
		return {
			key: row.project_v2_id,
			name: local?.name ?? row.name,
			localId: row.local_project_id,
			projectV2Id: row.project_v2_id,
			path: local?.path ?? null,
			kind: row.kind,
			remote: row.remote,
			defaultBranch: row.default_branch,
			sessionCount: row.session_count ?? local?.session_count ?? 0,
			workers: row.workers,
			onHere: isOnThisWorker(row),
			local
		};
	}

	function fromLocal(p: LocalProject): ListRow {
		return {
			key: p.id, name: p.name, localId: p.id, projectV2Id: null, path: p.path, kind: null, remote: null,
			defaultBranch: null, sessionCount: p.session_count ?? 0, workers: [], onHere: true, local: p
		};
	}

	const allRows = $derived.by((): ListRow[] => {
		if (!overviewOn) return $projects.map(fromLocal);
		const rows = $projectsOverview.map(fromOverview);
		// A project this worker just added may not be in the overview yet.
		const covered = new Set(rows.map((r) => r.localId).filter(Boolean));
		for (const p of $projects) if (!covered.has(p.id)) rows.push(fromLocal(p));
		return rows;
	});

	const workerCount = $derived.by(() => {
		const ids = new Set<string>();
		for (const row of $projectsOverview) for (const w of row.workers) ids.add(w.install_id);
		return ids.size;
	});
	// The first decision of the visit stands: later answers fill or blank the row, never add or remove it.
	$effect.pre(() => {
		if (!shown || filterGeometryDecided !== null) return;
		filterGeometryDecided = filterGeometry({ supported: $projectsOverviewSupported, overviewWorkerCount: workerCount,
			installs: $workerInstalls, registryFailed, deadlinePassed });
	});
	const filterSlot = $derived(workerFilterSlot(filterGeometryDecided, $projectsOverviewSupported, workerCount));

	// Filtered projects
	const filteredRows = $derived.by(() => {
		let rows = allRows;
		// Only a filter the user can see narrows the list.
		if (filterSlot === 'shown' && workerFilter === 'here') rows = rows.filter((r) => r.onHere);
		if (!searchQuery.trim()) return rows;
		const q = searchQuery.toLowerCase();
		return rows.filter(
			(r) =>
				r.name.toLowerCase().includes(q) ||
				(r.localId ?? '').toLowerCase().includes(q) ||
				(r.path ?? '').toLowerCase().includes(q) ||
				(r.remote ?? '').toLowerCase().includes(q)
		);
	});
	/** On the desktop what needs the user comes first; projects alike keep their order. */
	const listedRows = $derived(filteredRows.map((row) => ({ row, stands: standing ? standingOf(chatsIn(row)) : null }))
		.sort((a, b) => (a.stands && b.stands ? RANK[a.stands.mark] - RANK[b.stands.mark] : 0)));
	// A project whose state changed glides to its new place.
	let listEl = $state<HTMLElement>();
	let lastOrder: string[] = [];
	$effect.pre(() => {
		const order = listedRows.map(({ row }) => row.key);
		const before = lastOrder;
		lastOrder = order;
		const el = untrack(() => listEl);
		if (!desk || !el || order.length !== before.length || order.every((key, i) => key === before[i])) return;
		const places = placesIn(el);
		if (places) void tick().then(() => { if (el.isConnected) glideFrom(el, places); });
	});

	/** Until the list's shape is decided it paints nothing that could move: no rows before the filter
	 *  row's space is decided, and no empty state while peers may still bring projects. Both end at
	 *  the visit's deadline, so stalled requests cannot hold the list back for long. */
	const listPending = $derived(filterSlot === 'unknown' || (filterSlot === 'reserved' && $projectsOverviewSupported === null
		&& !overviewSettled && !deadlinePassed && !filteredRows.length && !searchQuery.trim()));

	// While a setup runs somewhere, re-read the overview every 2 s (the
	// resources_changed refresh also lands; this is the fail-safe).
	const anyRunning = $derived(overviewOn && $projectsOverview.some((r) => r.workers.some((w) => isRunning(w))));
	let pollTimer: ReturnType<typeof setInterval> | undefined;
	$effect(() => {
		if (!anyRunning) return;
		pollTimer = setInterval(() => void loadProjectsOverview(), SETUP_POLL_MS);
		return () => { clearInterval(pollTimer); pollTimer = undefined; };
	});
	onDestroy(() => { if (pollTimer) clearInterval(pollTimer); });

	// ── Selection ─────────────────────────────────────────────────────────────

	// Keep the mounted detail shell after deletion so child drafts remain recoverable.
	// Only a local project has drafts (its local tabs): a row with no copy here,
	// such as a first clone that failed and left the list, simply closes.
	let retainedRow = $state<ListRow | undefined>();
	const liveRow = $derived(allRows.find((r) => r.key === selectedKey || (!!r.localId && r.localId === selectedKey)));
	$effect(() => { if (liveRow) retainedRow = liveRow.localId ? liveRow : undefined; });
	const selectedRow = $derived(liveRow ?? (retainedRow && (retainedRow.key === selectedKey || retainedRow.localId === selectedKey) ? retainedRow : undefined));
	const selectedProject = $derived(selectedRow?.local);
	/** The selected project is not on this worker (no local tabs). */
	const remoteOnly = $derived(!!selectedRow && !selectedRow.localId);
	/**
	 * The worker table's project: its logical id, or (a project of this worker
	 * the overview has not listed) its local id, so its folder still changes in
	 * the one safe editor. When the Workers API has no answer for that local id
	 * (an older worker), or answers for another checkout of the same origin,
	 * the Settings tab changes the folder instead.
	 */
	const workersRef = $derived.by((): ProjectRef | null => {
		if (!overviewOn || !selectedRow) return null;
		if (selectedRow.projectV2Id) return { project_v2_id: selectedRow.projectV2Id };
		return selectedRow.localId ? { project_id: selectedRow.localId } : null;
	});
	let noWorkersFor = $state<string | null>(null);
	const showWorkersTab = $derived(!!workersRef && noWorkersFor !== selectedRow?.key);
	const detailMissing = $derived(selectedRow ? missingCount(selectedRow.workers) : 0);

	/** This worker's row as the worker table last read it (rows the overview has not listed have no workers). */
	let tableSelf = $state<{ key: string; installId: string; has: boolean } | null>(null);
	function tableLoaded(key: string, res: ProjectWorkersResponse) {
		const self = res.workers.find((w) => w.is_self);
		tableSelf = self ? { key, installId: self.install_id, has: hasProject(self.state) } : null;
	}
	const overviewSelf = $derived(selectedRow ? selfWorker(selectedRow.workers) : null);
	const selfInstallId = $derived(overviewSelf?.install_id ?? (tableSelf && tableSelf.key === selectedRow?.key ? tableSelf.installId : null));
	/** This worker's details can remove its copy (it holds the project, and the page has a Workers tab). */
	const selfRowRemoves = $derived(showWorkersTab && !!selectedRow?.localId && !!selfInstallId
		&& (overviewSelf ? hasProject(overviewSelf.state) : !!tableSelf?.has));
	let askSelfRemoval = $state(false);
	const orphaned = $derived(!!selectedRow && heldByNoWorker(selectedRow.workers));
	const isGit = $derived(selectedRow?.kind === 'git' || (!!selectedRow?.remote && selectedRow.kind !== 'folder'));

	// Without the Workers tab (no overview for this row, or not loaded yet) the
	// detail opens on its resources; the chosen tab comes back once Workers can show.
	const shownTab = $derived<DetailTab>(!showWorkersTab && activeTab === 'workers' ? 'resources' : activeTab);

	/** The header's one line under the name: where it comes from, its chats, its group. */
	const selectedGroup = $derived.by(() => {
		const id = selectedRow?.localId;
		const name = id ? ($groupsStore?.projects?.assignments ?? {})[id] : '';
		return name && ($groupsStore?.projects?.groups ?? []).some((g) => g.name === name) ? name : '';
	});
	function chatCount(n: number): string {
		return `${n} chat${n === 1 ? '' : 's'}`;
	}
	const detailSubtitle = $derived.by(() => {
		const row = selectedRow;
		if (!row) return '';
		const source = isGit ? (row.remote ? repositorySlug(row.remote) : 'Git repository') : 'Local folder';
		return [source, chatCount(row.sessionCount), selectedGroup].filter(Boolean).join(' · ');
	});

	function handleRowClick(row: ListRow, tab?: DetailTab, installId: string | null = null) {
		selectedKey = row.key;
		// One that is not here and has nothing going on: where it is, and how to get it.
		activeTab = tab ?? (desk && !row.onHere && !chatsIn(row).length ? 'workers' : FIRST_TAB);
		selectedInstallId = installId;
		resourceSection = 'mcp';
		showRepoDialog = false;
		askSelfRemoval = false;
	}

	/** A project just created from this panel: open its detail (the row arrives with the refresh). */
	function handleCreated(localId: string) {
		void loadProjectsOverview();
		selectedKey = localId;
		activeTab = FIRST_TAB;
		selectedInstallId = null;
		resourceSection = 'mcp';
		showRepoDialog = false;
		askSelfRemoval = false;
	}

	/** The project last open, else the one at the top: whichever needs the owner most. */
	function openFirst() {
		const { row } = listedRows.find(({ row }) => row.key === lastOpen.project) ?? listedRows[0];
		handleRowClick(row);
	}
	$effect(() => { if (selectedKey) lastOpen.project = selectedKey; });

	function handleBack() {
		selectedKey = null;
		selectedInstallId = null;
		resourceSection = 'mcp';
		showRepoDialog = false;
	}

	/** Open this worker's row in Workers: where its folder changes and a setup starts. */
	function openSelf() {
		activeTab = 'workers';
		selectedInstallId = selfInstallId;
	}

	/** Settings' "Remove from <this worker>": its details open with the removal asking. */
	function removeSelf() {
		openSelf();
		askSelfRemoval = true;
	}

	function projectGone() {
		handleBack();
		void loadProjectsOverview();
	}

	function rowMeta(row: ListRow): string {
		return [row.defaultBranch, chatCount(row.sessionCount), !row.onHere ? `Not on ${selfName}` : ''].filter(Boolean).join(' · ');
	}

	let handledItem: string | null = null;
	$effect(() => {
		const id = shown ? $activeView?.itemId : null;
		if (!id) { handledItem = null; return; }
		if (id === handledItem) return;
		const row = allRows.find(r => r.key === id || r.localId === id);
		if (row) { handledItem = id; untrack(() => handleRowClick(row)); }
	});
	const detailTabs = $derived([
		...(desk ? [{ id: 'chats', label: 'Chats' }] : []),
		...(showWorkersTab ? [{ id: 'workers', label: 'Workers', count: detailMissing > 0 ? `${detailMissing} missing` : undefined }] : []),
		{ id: 'resources', label: 'Resources', title: remoteOnly ? `${selectedRow?.name} isn't on ${selfName}. Set it up here to edit its resources.` : undefined },
		{ id: 'settings', label: 'Settings' }
	]);

</script>

<ViewShell label="Projects" first={listPending || !listedRows.length ? null : openFirst} detailOpen={!!selectedRow} detailKey={selectedKey} onBack={handleBack}>
	{#snippet panel()}
		<ViewPanel title="Projects" count={allRows.length} loading={listPending} main={{ label: 'New project', icon: Plus, onclick: () => (showAddModal = true) }}
			facts={listPending ? '' : `${allRows.length} ${allRows.length === 1 ? 'project' : 'projects'}`}>
			{#snippet search()}<PanelSearch bind:value={searchQuery} label="Search projects" placeholder="Search projects" />{/snippet}
			{#snippet filters()}
				{#if filterSlot === 'shown' || filterSlot === 'reserved'}
					<div class="worker-filter" class:reserved={filterSlot === 'reserved'} aria-hidden={filterSlot === 'reserved' || undefined} inert={filterSlot === 'reserved'}>
						<Segmented label="Show projects" size="sm" bind:value={workerFilter} options={[{ value: 'all', label: 'All workers' }, { value: 'here', label: `On ${selfName}`, title: `Show only projects on ${selfName}` }]} />
					</div>
				{/if}
			{/snippet}
			<div bind:this={listEl} class:list-group={!listPending && filteredRows.length > 0} data-ui-projects={overviewOn ? 'overview' : 'local'}>
				{#if !listPending}
				{#each listedRows as { row, stands } (row.key)}
					<div data-project-key={row.key} data-glide={row.key}>
						<ListItem id={row.key} name={row.name} summary={rowMeta(row)} icon={row.kind === 'git' ? FolderGit2 : FolderOpen}
							mark={stands?.mark} note={stands ? stands.summary ?? 'Nothing running' : undefined} noteStrong={stands?.mark === 'needs' || stands?.mark === 'failed'}
							meta={stands?.at ? formatAgo(now - stands.at) : undefined}
							status={row.onHere ? 'ok' : 'off'} selected={selectedRow?.key === row.key}
							ariaLabel={`Open ${row.name}${row.onHere ? '' : ` (not on ${selfName})`}`} onselect={() => handleRowClick(row)} />
					</div>
				{:else}
					<EmptyDetail title={searchQuery ? `No projects match "${searchQuery}"` : workerFilter === 'here' && allRows.length ? `No projects on ${selfName} yet` : 'No projects configured yet'} message="Projects keep your work and settings together."
						actionLabel={searchQuery ? 'Clear search' : workerFilter === 'here' && allRows.length ? 'Show all workers' : undefined}
						onAction={() => { searchQuery = ''; workerFilter = 'all'; }} icon={FolderOpen}>
						<button class="st-btn primary" onclick={() => (showAddModal = true)}><Plus />New project</button>
					</EmptyDetail>
				{/each}
				{/if}
			</div>
		</ViewPanel>
	{/snippet}
	{#snippet main(back)}
		{#if selectedRow}
			{@const row = selectedRow}
			{@const ref = overviewOn && row.projectV2Id ? { project_v2_id: row.projectV2Id } : null}
			<DetailPane width="reading" name={row.name} onBack={back} backLabel="Projects"
				tabs={detailTabs} tab={shownTab} onTabChange={(tab) => { if (tab !== shownTab) selectedInstallId = null; activeTab = tab as DetailTab; }} phonePrimary="inline">
				{#snippet subtitle()}<span class="project-subtitle" data-ui-project-subtitle>{detailSubtitle}</span>{/snippet}
				{#snippet primary()}
					<ProjectNewChat workers={ref ? row.workers : null} kind={row.kind} localProjectId={row.localId} projectV2Id={row.projectV2Id} />
				{/snippet}
				{#snippet banner()}
					{#if row.localId && !liveRow}<InlineBanner>This project was deleted elsewhere. Any unsaved fields remain available in the Settings tab until you leave.</InlineBanner>{/if}
				{/snippet}
				{#key row.key}
				{#if shownTab === 'chats'}
					<ProjectChatsTab chats={chatsIn(row)} {now} />
				{:else if shownTab === 'workers' && workersRef}
					{@const key = row.key}
					<ProjectWorkersTab projectRef={workersRef} projectName={row.name} localProjectId={row.localId} bind:selectedInstallId
						onChanged={() => void loadProjectsOverview()} onLoaded={(res) => tableLoaded(key, res)}
						onUnavailable={row.projectV2Id ? undefined : () => { noWorkersFor = key; }} expectLocalId={row.projectV2Id ? null : row.localId}
						{askSelfRemoval} onSelfRemovalAsked={() => { askSelfRemoval = false; }} />
				{:else if shownTab === 'settings'}
					<ProjectSettingsTab projectName={row.name} localProjectId={selectedProject?.id ?? null} projectRef={ref} kind={row.kind} {isGit} remote={row.remote} {selfName} {orphaned}
						workerTable={showWorkersTab} onOpenSelf={showWorkersTab && selfInstallId ? openSelf : undefined}
						onRemoveSelf={selfRowRemoves ? removeSelf : undefined} onChangeRepository={ref ? () => (showRepoDialog = true) : undefined} onRemoved={projectGone} />
				{:else}
					<ProjectResourcesTab projectId={selectedProject?.id ?? null} projectName={row.name} {selfName} bind:section={resourceSection} onSetUpHere={showWorkersTab && selfInstallId ? openSelf : undefined} />
				{/if}
				{/key}
			</DetailPane>
			{#if showRepoDialog && ref}
				<ProjectRepositoryDialog projectRef={ref} remote={row.remote} onClose={() => (showRepoDialog = false)} onChanged={() => void loadProjectsOverview()} />
			{/if}
		{:else}
			<ViewMain width="reading"><EmptyDetail icon={FolderOpen} title={allRows.length ? 'Choose a project' : 'No projects configured yet'} message={allRows.length ? 'Select a project to manage its settings and workers.' : 'Projects keep your work and settings together.'}>
				<button class="st-btn primary" onclick={() => (showAddModal = true)}><Plus />New project</button>
			</EmptyDetail></ViewMain>
		{/if}
	{/snippet}
</ViewShell>
<AddProjectModal open={showAddModal} onClose={() => (showAddModal = false)} onCreated={handleCreated} />

<style>
	/* The filter's space, held while the overview may still show it (filterGeometry). */
	.worker-filter { display: flex; align-items: center; min-width: 0; max-width: 100%; }
	.worker-filter.reserved { visibility: hidden; }
	/* One line whatever the worker's name: the held row and the filled one keep the same height. A
	   long name is shortened with an ellipsis; the button's name and tooltip keep it whole. */
	.worker-filter :global(.st-seg) { flex-wrap: nowrap; min-width: 0; }
	.worker-filter :global(.st-seg button) { min-width: 0; }
	.worker-filter :global(.st-seg button:first-child) { flex-shrink: 0; }
	.worker-filter :global(.st-seg-label) { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
	/* While the list's shape is unknown (listPending) its region holds nothing; it is not painted
	   until then, so its first paint already sits under the filter row's final space. */
	:global(.view-panel[aria-label="Projects"][aria-busy="true"] > .panel-body) { visibility: hidden; }
	/* ViewPanel folds the filter row and the search field's gap away beside an empty state; once this
	   visit holds the row's space it keeps it, so "No projects" giving way to a peer's projects moves
	   nothing. */
	:global(.view-panel.view-panel[aria-label="Projects"]:has(.worker-filter) > .panel-filters.panel-filters) { display: flex; }
	:global(.view-panel.view-panel[aria-label="Projects"]:has(.worker-filter) > .panel-search.panel-search) { padding-bottom: 8px; }
</style>
