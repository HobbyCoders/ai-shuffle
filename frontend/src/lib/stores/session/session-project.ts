/**
 * Resolve compose project + projectV2Id.
 *
 * Empty string is a real remote-only project, not "unset". Only `undefined`
 * means "not provided" and may fall through to ephemeral or a default.
 * A v2 id with no legacy id must never pick the last local project.
 *
 * Who runs the chat decides whether a legacy id counts (#1659). Legacy ids are
 * per worker: on a chat another worker runs (`isRemote`), the id on this
 * worker's copy of the row, or one cached from it, can name an unrelated
 * project here. The page then holds the shared id alone, exactly as after a
 * project is attached to such a chat (`adoptAttachedProject`). Without a
 * shared id there is nothing else to hold, so the legacy id stays. A chat this
 * worker runs keeps its legacy id whatever its shared id is: a relinked or
 * unlinked project's chats keep their first shared id by design.
 */

export interface SessionProjectPick {
	project: string;
	projectV2Id: string | null;
}

export function resolveSessionProject(input: {
	projectId?: string | null;
	projectV2Id?: string | null;
	ephemeralProject?: string;
	ephemeralProjectV2Id?: string | null;
	/** Another worker runs the chat. `undefined` is "not known yet": the legacy id stays. */
	isRemote?: boolean;
}): SessionProjectPick {
	const hasLegacy = input.projectId !== undefined;
	const hasV2 = input.projectV2Id !== undefined;

	const project = hasLegacy ? (input.projectId ?? '') : input.ephemeralProject;
	const projectV2Id = hasV2
		? (input.projectV2Id || null)
		: (input.ephemeralProjectV2Id ?? null);

	if (projectV2Id && (input.isRemote || !project)) {
		return { project: '', projectV2Id };
	}
	if (project !== undefined) {
		return { project, projectV2Id };
	}
	return { project: '', projectV2Id: null };
}

/**
 * The project on THIS worker whose agents the composer offers. A chat this
 * worker runs names it directly. A chat another worker runs holds only its
 * shared id (above), and its project agents are resolved on that worker, so
 * only a project both sides already agree on is offered: the row's own legacy
 * id, and only when it IS this worker's checkout of the chat's shared project
 * (found through the catalog by the shared id). A legacy id naming something
 * else here (the collision), or none at all: no project agents.
 */
export function agentProjectOnThisWorker(
	state: { project: string; projectV2Id: string | null },
	/** The open chat's session row `project_id`, read only for this check. */
	rowProjectId: string | null | undefined,
	projects: readonly { id: string }[],
	catalog: readonly { project_v2_id: string; local_project_id: string | null }[]
): string | undefined {
	if (state.project) return state.project;
	if (!state.projectV2Id || !rowProjectId) return undefined;
	const local = catalog.find((p) => p.project_v2_id === state.projectV2Id)?.local_project_id;
	return local === rowProjectId && projects.some((p) => p.id === local) ? local : undefined;
}

/**
 * The open chat's stored legacy `project_id` for `agentProjectOnThisWorker`:
 * its sidebar row when loaded, else what `/live` reported (#1725: an older
 * chat opened by deep link has no row). That report counts only for the chat
 * and shared project it described, so an answer from before a project change
 * never stands in for the newer one; a mismatch gives no project agents.
 */
export function openChatStoredProjectId(
	rows: readonly { id: string; project_id?: string | null }[],
	state: {
		sessionId: string | null;
		projectV2Id: string | null;
		liveStoredProject?: { sessionId: string; projectV2Id: string | null; projectId: string | null; unconfirmed?: boolean };
	}
): string | null | undefined {
	const row = rows.find((r) => r.id === state.sessionId);
	if (row) return row.project_id;
	const live = state.liveStoredProject;
	// Unconfirmed: a recheck could not read it, so it is not trusted until one can.
	if (!live || live.unconfirmed || !state.sessionId || live.sessionId !== state.sessionId) return undefined;
	return live.projectV2Id === state.projectV2Id ? live.projectId : undefined;
}

/** Persisted snapshot / skip-restore: v2-only keeps `''`, never the last local default. */
export function resolvePersistedProject(
	persisted: { project?: string; projectV2Id?: string | null },
	defaultProject: string
): SessionProjectPick {
	const projectV2Id = persisted.projectV2Id ?? null;
	const project = persisted.project ?? '';
	if (projectV2Id && !project) {
		return { project: '', projectV2Id };
	}
	return { project: project || defaultProject, projectV2Id };
}
