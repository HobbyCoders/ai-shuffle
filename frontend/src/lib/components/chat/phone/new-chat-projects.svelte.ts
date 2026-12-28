/**
 * The projects a new chat on the phone can be written for, as the names along
 * the top show them (ProjectNames) and a sideways swipe on the page steps
 * through them (ChatInput). The list is the project picker's own, most recently
 * used first. "No project" closes it.
 */
import { get } from 'svelte/store';
import { buildWorkspacePickerItems, projectRecency, rankPickerItems, selectedPickerId } from '$lib/components/layout/workspace-catalog';
import { activeSession } from '$lib/stores/active-session';
import { appData, clusterProjects, projectCatalogReady, projects, sessions } from '$lib/stores/app-data.svelte';

export const NO_PROJECT = '';
/** The rest are in the picker behind "More". */
const MAX_NAMES = 12;

export interface ProjectName {
	id: string;
	name: string;
	project: string;
	projectV2Id: string | null;
}

/** The picker the names' "More" opens; the page that shows them owns it. */
export const projectPicker = $state<{ open: (() => void) | null }>({ open: null });

interface Catalog {
	projects: Parameters<typeof buildWorkspacePickerItems>[0];
	clusterProjects: Parameters<typeof buildWorkspacePickerItems>[1];
	sessions: Parameters<typeof projectRecency>[1];
	project: string | null;
	projectV2Id: string | null | undefined;
}

export function projectNames(catalog: Catalog): { names: ProjectName[]; picked: string } {
	const items = buildWorkspacePickerItems(catalog.projects, catalog.clusterProjects);
	const picked = selectedPickerId(catalog.project, catalog.projectV2Id, items) ?? NO_PROJECT;
	// A project that is only on another worker stays in the picker, where the worker is named.
	const shown = rankPickerItems(items, '', projectRecency(items, catalog.sessions)).filter((item) => !item.remoteOnly).slice(0, MAX_NAMES);
	const chosen = items.find((item) => item.id === picked);
	const list = chosen && !shown.includes(chosen) ? [chosen, ...shown.slice(0, MAX_NAMES - 1)] : shown;
	return {
		names: [
			...list.map(({ id, name, project, projectV2Id }) => ({ id, name, project, projectV2Id: projectV2Id ?? null })),
			{ id: NO_PROJECT, name: 'No project', project: '', projectV2Id: null }
		],
		picked
	};
}

export function pickProject(next: ProjectName): void {
	if (next.id === NO_PROJECT) activeSession.clearProject({ user: true });
	else activeSession.setProject(next.project, next.projectV2Id, { user: true });
}

/** One project on (1) or back (-1). False at either end of the names. */
export function stepProject(step: 1 | -1): boolean {
	// While the names are on the page (ProjectNames): after a failure those known so far are.
	if (!appData.projectCatalogLoaded && !get(projectCatalogReady)) return false;
	const { project, projectV2Id } = get(activeSession);
	const { names, picked } = projectNames({ projects: get(projects), clusterProjects: get(clusterProjects), sessions: get(sessions), project, projectV2Id });
	const next = names[names.findIndex((name) => name.id === picked) + step];
	if (!next) return false;
	pickProject(next);
	return true;
}
