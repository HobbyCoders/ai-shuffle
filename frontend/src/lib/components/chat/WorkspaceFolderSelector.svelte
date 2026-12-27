<script lang="ts">
	import { onDestroy, tick } from 'svelte';
	import { ArrowLeftRight, ChevronDown, ChevronLeft, ChevronRight, FolderClosed, Plus, Search, X } from 'lucide-svelte';
	import { activeSession } from '$lib/stores/active-session';
	import { projects } from '$lib/stores/app-data.svelte';
	import { groups, organizeByGroups } from '$lib/stores/groups.svelte';
	import { openHeaderDropdown, openDropdown, closeDropdown } from '$lib/stores/header-dropdowns';
	import AddProjectModal from '$lib/components/AddProjectModal.svelte';
	import { closeOnPhoneBack } from '$lib/navigation/close-on-back.svelte';
	import { floatingMenu } from '$lib/components/ui/floating-menu';
	// Straight from its file: the layout/view barrel would pull the whole
	// Settings view grammar and its stylesheet into the chat bundle.
	import PathText from '$lib/components/settings/rows/PathText.svelte';
	import { projectPickerAriaShortcut, projectPickerShortcutHint } from '$lib/services/project-picker';

	interface Props {
		projectName: string;
		sheetMode?: boolean;
		/** With `sheetMode`: the list floats next to its tile (a desktop) instead of opening in place. */
		floating?: boolean;
		/**
		 * `sentence`: the new-session hero's project word. The trigger reads as
		 * a word ("ai-shuffle +1") and the same panel drops down centred under it.
		 */
		variant?: 'chip' | 'sentence';
		/** Offered on the Main row: start without a project (new sessions only). */
		onClear?: () => void;
		/**
		 * Offered as "Switch project…" (the new-session row): opens the project
		 * picker on `trigger`, as Cmd/Ctrl+P does.
		 */
		onSwitch?: (trigger: HTMLElement) => void;
	}

	let { projectName, sheetMode = false, floating = false, variant = 'chip', onClear, onSwitch }: Props = $props();
	const shortcutHint = projectPickerShortcutHint();
	const sentence = $derived(variant === 'sentence' && !sheetMode);
	let panel = $state<HTMLDivElement>();
	const dropdownId = $derived(sheetMode ? 'sheet-workspace-folders' as const : 'workspace-folders' as const);
	const open = $derived($openHeaderDropdown === dropdownId);
	const folderIds = $derived($activeSession.workspaceProjectIds ?? []);
	const mainProject = $derived($projects.find(p => p.id === $activeSession.project));
	const addable = $derived($projects.filter(p => p.id !== $activeSession.project && !folderIds.includes(p.id)));
	const available = $derived(addable.filter(p =>
		`${p.name} ${p.path}`.toLowerCase().includes(search.toLowerCase().trim())
	));
	let root = $state<HTMLDivElement>();
	let trigger = $state<HTMLButtonElement>();
	let searchInput = $state<HTMLInputElement>();
	let adding = $state(false);
	let search = $state('');
	// With the search empty, the user's project groups are folders: a group row
	// opens its projects, Back returns. A search lists every match flat.
	let addGroup = $state<string | null>(null);
	const organized = $derived(organizeByGroups(addable, 'projects', $groups));
	const groupRows = $derived(
		organized.groupOrder
			.map(g => ({ name: g.name, items: organized.grouped.get(g.name) ?? [] }))
			.filter(g => g.items.length > 0)
	);
	const searching = $derived(search.trim() !== '');
	const openGroup = $derived(searching ? null : groupRows.find(g => g.name === addGroup) ?? null);
	const listed = $derived(searching ? available : openGroup ? openGroup.items : groupRows.length ? organized.ungrouped : addable);
	let optionsList = $state<HTMLDivElement>();
	async function enterGroup(name: string | null) {
		addGroup = name;
		await tick();
		optionsList?.querySelector<HTMLButtonElement>('button')?.focus({ preventScroll: true });
	}
	let saving = $state(false);
	let error = $state('');
	let showCreateProject = $state(false);
	let createOwner: { sessionId: string | null; project: string } | null = null;
	const contextKey = $derived(`${$activeSession.sessionId}:${$activeSession.project}:${$activeSession.projectV2Id}`);
	$effect(() => {
		contextKey;
		closeDropdown(dropdownId);
		adding = false;
		search = '';
		addGroup = null;
		error = '';
		showCreateProject = false;
	});

	function close() {
		closeDropdown(dropdownId);
		trigger?.focus();
	}
	function toggle() {
		if (open) close();
		else { adding = false; search = ''; addGroup = null; error = ''; openDropdown(dropdownId); }
	}
	async function startAdding() {
		adding = true;
		addGroup = null;
		await tick();
		searchInput?.focus();
	}
	async function save(ids: string[]) {
		if (saving) return;
		const owner = contextKey;
		saving = true;
		error = '';
		try {
			await activeSession.setWorkspaceProjectIds(ids);
			if (owner === contextKey) { adding = false; search = ''; addGroup = null; }
		} catch (e) {
			if (owner === contextKey) {
				const err = e as { detail?: string; message?: string };
				error = err.detail || err.message || 'Could not save workspace folders. Try again.';
			}
		} finally { saving = false; }
	}
	function createProject() {
		createOwner = { sessionId: $activeSession.sessionId, project: $activeSession.project };
		showCreateProject = true;
		closeDropdown(dropdownId);
	}
	function projectCreated(id: string) {
		if (createOwner?.sessionId !== $activeSession.sessionId || createOwner.project !== $activeSession.project) return;
		openDropdown(dropdownId);
		void save([...folderIds, id]);
	}
	function clickOutside(event: MouseEvent) {
		// The Add button is replaced by the search view during this click. Its
		// original event path still includes the popover after it leaves the DOM.
		// A sentence panel floats to <body>, outside root.
		const path = event.composedPath();
		if (open && root && !path.includes(root) && !(panel && path.includes(panel))) closeDropdown(dropdownId);
	}
	function keydown(event: KeyboardEvent) {
		if (event.key === 'Escape' && open) { event.preventDefault(); close(); }
	}
	// Android Back: out of a group, then the project list, then the panel.
	closeOnPhoneBack('workspaceFolders', () => open, () => {
		if (adding && openGroup) void enterGroup(null);
		else if (adding) adding = false;
		else close();
	});
	onDestroy(() => closeDropdown(dropdownId));
</script>

<svelte:window onclick={clickOutside} onkeydown={keydown} />

<div class="workspace-selector" class:sheet-mode={sheetMode} class:sentence bind:this={root}>
	{#if sentence}
	<button type="button" class="sentence-tok" class:open bind:this={trigger} data-project-control
		aria-label="Workspace folders: {projectName}{folderIds.length ? ` and ${folderIds.length} more` : ''}"
		aria-haspopup="dialog" aria-expanded={open} aria-keyshortcuts={onSwitch ? projectPickerAriaShortcut() : undefined}
		title={onSwitch ? `Workspace folders · ${shortcutHint} switches project` : 'Workspace folders'} onclick={toggle}
	><FolderClosed size={14} strokeWidth={1.75} aria-hidden="true" /><span class="sentence-tok-label">{projectName}</span>{#if folderIds.length}<span class="sentence-count">+{folderIds.length}</span>{/if}</button>
	{:else}
	<button type="button" class="ctx-chip repo-chip" class:open bind:this={trigger}
		aria-label="Workspace folders: {projectName}" aria-haspopup="dialog" aria-expanded={open}
		title="Workspace folders" onclick={toggle}>
		<FolderClosed size={12} strokeWidth={1.6} aria-hidden="true" />
		<span class="ctx-chip-label repo-name">{projectName}</span>
		{#if folderIds.length}<span class="folder-count">+{folderIds.length}</span>{/if}
		<ChevronDown size={11} aria-hidden="true" />
	</button>
	{/if}
	{#if open}
		<div class="workspace-dropdown" class:floating={sentence || floating} role="dialog" aria-label="Workspace folders" aria-busy={saving} data-composer-owned-overlay={floating ? 'true' : undefined}
			bind:this={panel} use:floatingMenu={{ anchor: trigger, align: 'start', enabled: sentence || floating }}>
			<div class="menu-heading">Workspace folders</div>
			<div class="folder-list">
				<div class="folder-row" title={mainProject?.path ?? projectName}>
					<FolderClosed size={15} aria-hidden="true" />
					<div class="folder-details"><span>{projectName}</span>{#if mainProject?.path}<small><PathText path={mainProject.path} /></small>{/if}</div>
					<span class="main-label">Main</span>
					{#if onClear}
						<button class="remove-folder" type="button" aria-label="Remove {projectName}: start without a project" title="Start without a project" disabled={saving} onclick={() => { closeDropdown(dropdownId); onClear(); }}><X size={14} /></button>
					{/if}
				</div>
				{#each folderIds as id (id)}
					{@const folder = $projects.find(p => p.id === id)}
					<div class="folder-row" title={folder?.path ?? id}>
						<FolderClosed size={15} aria-hidden="true" />
						<div class="folder-details"><span>{folder?.name ?? id}</span><small>{#if folder?.path}<PathText path={folder.path} />{:else}Project unavailable{/if}</small></div>
						<button class="remove-folder" type="button" aria-label="Remove {folder?.name ?? id} from workspace" title="Remove from this chat" disabled={saving} onclick={() => save(folderIds.filter(item => item !== id))}><X size={14} /></button>
					</div>
				{/each}
			</div>
			{#if error}<p class="menu-error" role="alert">{error}</p>{/if}
			{#if onSwitch && !adding}
				<button type="button" class="add-project" disabled={saving} onclick={() => { closeDropdown(dropdownId); if (trigger) onSwitch(trigger); }}><ArrowLeftRight size={14} aria-hidden="true" /><span class="switch-label">Switch project…</span>{#if sentence}<kbd class="switch-key" aria-hidden="true">{shortcutHint}</kbd>{/if}</button>
			{/if}
			{#if adding}
				<div class="project-search"><Search size={14} aria-hidden="true" /><input bind:this={searchInput} bind:value={search} placeholder="Search projects" aria-label="Search projects" /></div>
				<div class="project-options" bind:this={optionsList}>
					{#if openGroup}
						<button type="button" class="project-option group-back" onclick={() => enterGroup(null)}>
							<ChevronLeft size={15} aria-hidden="true" /><span class="group-name">{openGroup.name}</span>
						</button>
					{:else if !searching}
						{#each groupRows as group (group.name)}
							<button type="button" class="project-option group-option" aria-label="{group.name}, {group.items.length} {group.items.length === 1 ? 'project' : 'projects'}" onclick={() => enterGroup(group.name)}>
								<FolderClosed size={15} aria-hidden="true" /><span class="group-name">{group.name}</span><span class="group-count">{group.items.length}</span><ChevronRight size={14} aria-hidden="true" />
							</button>
						{/each}
						{#if groupRows.length && listed.length}<div class="group-divider" role="separator"></div>{/if}
					{/if}
					{#each listed as project (project.id)}
						<button type="button" class="project-option" disabled={saving} onclick={() => save([...folderIds, project.id])}>
							<FolderClosed size={15} aria-hidden="true" /><div class="folder-details"><span>{project.name}</span><small><PathText path={project.path} /></small></div><Plus size={14} aria-hidden="true" />
						</button>
					{:else}{#if !groupRows.length || searching}<p class="empty-projects">{search ? 'No matching projects.' : 'No more projects to add.'}</p>{/if}{/each}
				</div>
				<button type="button" class="add-project" disabled={saving} onclick={createProject}><Plus size={14} />Browse for a new project…</button>
			{:else}
				<button type="button" class="add-project" disabled={saving} onclick={startAdding}><Plus size={14} />Add project</button>
			{/if}
			<p class="menu-hint">Folders apply to this chat. Changes take effect on the next turn.</p>
		</div>
	{/if}
</div>

{#if showCreateProject}
	<AddProjectModal open onClose={() => showCreateProject = false} onCreated={projectCreated} />
{/if}

<style>
	.workspace-selector { position: relative; min-width: 0; }
	.workspace-selector.sentence { display: inline-flex; }
	/* Floated to <body> by floatingMenu, which owns its position. */
	.workspace-dropdown.floating { animation: ws-drop 140ms cubic-bezier(0.16, 1, 0.3, 1); }
	@keyframes ws-drop { from { opacity: 0; transform: translateY(-4px) scale(0.98); } }
	@media (prefers-reduced-motion: reduce) { .workspace-dropdown.floating { animation: none; } }
	.repo-name { max-width: 140px; }
	.folder-count { color: var(--muted-foreground); font-size: 0.6875rem; }
	.workspace-dropdown { position: absolute; bottom: calc(100% + 6px); left: 0; width: 320px; max-width: calc(100vw - 32px); max-height: min(440px, 65dvh); overflow-y: auto; padding: 6px; background: var(--popover); border: 1px solid var(--menu-border); border-radius: var(--menu-radius); box-shadow: var(--menu-shadow); z-index: 100; color: var(--foreground); }
	.menu-heading { padding: 7px 9px; font-size: 0.75rem; font-weight: 600; }
	.folder-list, .project-options { max-height: 180px; overflow-y: auto; }
	.folder-row, .project-option { display: flex; align-items: center; gap: 9px; padding: 8px 9px; min-width: 0; }
	.folder-row > :global(svg), .project-option > :global(svg) { flex-shrink: 0; color: var(--muted-foreground); }
	.folder-details { display: flex; flex-direction: column; gap: 2px; flex: 1; min-width: 0; font-size: 0.8125rem; text-align: left; }
	.folder-details span, .folder-details small { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
	.folder-details small { display: flex; min-width: 0; font-size: 0.6875rem; color: var(--muted-foreground); }
	.main-label { font-size: 0.625rem; color: var(--muted-foreground); }
	.remove-folder { display: grid; place-items: center; width: 28px; height: 28px; padding: 0; flex-shrink: 0; }
	button { cursor: pointer; }
	.remove-folder, .project-option, .add-project { background: transparent; border: none; color: var(--foreground); border-radius: 6px; }
	.remove-folder:hover:not(:disabled), .project-option:hover:not(:disabled), .add-project:hover:not(:disabled) { background: var(--hover-overlay); }
	button:disabled { opacity: 0.5; cursor: default; }
	button:focus-visible, input:focus-visible { outline: 2px solid var(--primary); outline-offset: 1px; }
	.project-option { width: 100%; }
	.group-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 0.8125rem; font-weight: 500; text-align: left; }
	.group-back .group-name { color: var(--muted-foreground); }
	.group-count { font-size: 0.6875rem; color: var(--muted-foreground); background: var(--muted); border-radius: 999px; padding: 1px 7px; }
	.group-divider { height: 1px; margin: 4px 0; background: var(--border-subtle); }
	.add-project { display: flex; align-items: center; gap: 8px; width: 100%; padding: 9px; margin-top: 4px; font-size: 0.8125rem; text-align: left; }
	.project-search { display: flex; align-items: center; gap: 8px; padding: 8px; margin: 4px 0; border-top: 1px solid var(--border-subtle); color: var(--muted-foreground); }
	.project-search input { width: 100%; min-width: 0; background: transparent; color: var(--foreground); border: 0; font-size: 0.8125rem; padding: 4px; }
	.empty-projects, .menu-hint, .menu-error { margin: 0; padding: 7px 9px; font-size: 0.6875rem; color: var(--muted-foreground); }
	.menu-error { color: var(--destructive); }
	.switch-label { flex: 1; }
	.switch-key { color: var(--subtle-foreground); font-family: var(--font-mono, ui-monospace, monospace); font-size: 0.65625rem; }
	.sheet-mode { grid-column: 1 / -1; width: 100%; }
	.sheet-mode .ctx-chip { width: 100%; height: 44px; padding: 0 12px; gap: 8px; border: 1px solid var(--border-subtle); border-radius: var(--composer-control-radius, 12px); background: var(--composer-control-bg, color-mix(in oklch, var(--muted) 55%, var(--card))); font-size: 0.8rem; }
	.sheet-mode .repo-name { max-width: none; }
	.sheet-mode .workspace-dropdown { position: static; width: 100%; max-width: none; margin-top: 6px; box-sizing: border-box; }
	.sheet-mode .remove-folder { width: 36px; height: 36px; }
</style>
