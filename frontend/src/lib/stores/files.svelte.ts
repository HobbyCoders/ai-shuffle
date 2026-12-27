import { preferenceSync } from '$lib/services/preferences';
import { apiBase, withAuth } from '$lib/api/runtime';
/**
 * Files Store - State management for the Files workspace
 *
 * Manages:
 * - Path navigation within the workspace root
 * - File listing and caching
 * - File operations (CRUD)
 * - Upload progress tracking
 * - UI preferences (persisted to localStorage + server)
 *
 * Migrated to Svelte 5 runes. Provides subscribe() shim for backward
 * compatibility with $storeName auto-subscription in .svelte files.
 */

import { browser } from '$app/env';
import { createSubscribers } from './store-utils';

// ============================================================================
// Types
// ============================================================================

export interface FileItem {
	name: string;
	type: 'file' | 'directory';
	size: number | null;
	sizeFormatted: string | null;
	path: string;
	extension: string | null;
	modifiedAt: string;
	createdAt: string;
}

/** A delete on its way: everything it covers, on the worker it was asked of. */
export interface DeleteJob {
	id: number;
	base: string;
	paths: string[];
	/** How many of `paths` are through. */
	done: number;
}

interface FilesState {
	/**
	 * The worker whose files are on screen: an owner device id, or null for
	 * the worker serving this page. Per browser, never synced to the server.
	 */
	workerId: string | null;
	currentPath: string;
	files: FileItem[];
	loading: boolean;
	/** A failed action (rename, delete, upload…). The listing stays usable. */
	error: string | null;
	/** Why the current folder could not be listed, shown in place of the rows. */
	loadError: string | null;
	/** HTTP status of that failure (503 = the worker is offline), or null. */
	loadErrorStatus: number | null;
	// Selection state
	selectedFiles: Set<string>;
	/** Deletes on their way. A big folder can take minutes. */
	deleting: DeleteJob[];
	// Upload state
	uploading: boolean;
	uploadProgress: number;
	// UI state
	viewMode: 'grid' | 'list';
	sortBy: 'name' | 'size' | 'modified';
	sortAsc: boolean;
	showHidden: boolean;
}

// ============================================================================
// Constants
// ============================================================================

const STORAGE_KEY = 'files_state';
const SERVER_PREFERENCE_KEY = 'files_preferences';
/** Which worker the Files page shows. Local only: device ids are never synced. */
const WORKER_STORAGE_KEY = 'files_worker';

// ============================================================================
// Module-level mutable state (timers, flags)
// ============================================================================

/** Bumped per listing request; only the newest request may write the listing. */
let _loadSeq = 0;

class ListingError extends Error {
	constructor(message: string, readonly status: number | null) {
		super(message);
	}
}

function loadWorker(): string | null {
	if (!browser) return null;
	try {
		return localStorage.getItem(WORKER_STORAGE_KEY) || null;
	} catch {
		return null;
	}
}

function saveWorker(id: string | null) {
	if (!browser) return;
	try {
		if (id) localStorage.setItem(WORKER_STORAGE_KEY, id);
		else localStorage.removeItem(WORKER_STORAGE_KEY);
	} catch {
		/* storage full or blocked: the choice simply does not persist */
	}
}

/**
 * The workspace file endpoints for a worker: this worker's own routes, or the
 * owner-only relay to another worker (`/workspace/workers/<device id>/…`).
 */
export function filesBaseFor(workerId: string | null): string {
	const root = `${apiBase()}/workspace`;
	return workerId ? `${root}/workers/${encodeURIComponent(workerId)}` : root;
}

/** The backend's `detail`, or `fallback` when the error body is not JSON (a proxy's HTML 502). */
async function errorDetail(response: Response, fallback: string): Promise<string> {
	const body = await response.json().catch(() => null);
	return (body && typeof body.detail === 'string' && body.detail) || fallback;
}


// ============================================================================
// Server preferences type (subset of FilesState)
// ============================================================================

interface FilesPreferences {
	viewMode: 'grid' | 'list';
	sortBy: 'name' | 'size' | 'modified';
	sortAsc: boolean;
	showHidden: boolean;
}

// ============================================================================
// Persistence Helpers
// ============================================================================

/**
 * Load file preferences from server
 */


/**
 * Save file preferences to server (debounced)
 */
function saveToServer(prefs: FilesPreferences) {
 preferenceSync.save(SERVER_PREFERENCE_KEY, prefs);
}

/**
 * Flush pending save on unload using sendBeacon
 */


// Register beforeunload + visibilitychange handlers (guarded against HMR duplicate registration)
// Persistence lifecycle is owned by live-sync, not module-level unload listeners.

function loadFromStorage(): Partial<FilesState> | null {
	if (!browser) return null;

	try {
		const stored = localStorage.getItem(STORAGE_KEY);
		if (stored) {
			const parsed = JSON.parse(stored);
			return {
				viewMode: parsed.viewMode || 'list',
				sortBy: parsed.sortBy || 'name',
				sortAsc: parsed.sortAsc ?? true,
				showHidden: parsed.showHidden ?? false,
			};
		}
	} catch (e) {
		console.error('[Files] Failed to load state from localStorage:', e);
	}
	return null;
}

function saveToStorage(state: FilesState) {
	if (!browser) return;

	try {
		const toSave = {
			viewMode: state.viewMode,
			sortBy: state.sortBy,
			sortAsc: state.sortAsc,
			showHidden: state.showHidden,
		};
		localStorage.setItem(STORAGE_KEY, JSON.stringify(toSave));

		// Also sync preferences to server
		const prefs: FilesPreferences = {
			viewMode: state.viewMode,
			sortBy: state.sortBy,
			sortAsc: state.sortAsc,
			showHidden: state.showHidden,
		};
		saveToServer(prefs);
	} catch (e) {
		console.error('[Files] Failed to save state to localStorage:', e);
	}
}

// ============================================================================
// Reactive State
// ============================================================================

const persisted = loadFromStorage();

let _state = $state<FilesState>({
	workerId: loadWorker(),
	currentPath: '',
	files: [],
	loading: false,
	error: null,
	loadError: null,
	loadErrorStatus: null,
	selectedFiles: new Set(),
	deleting: [],
	uploading: false,
	uploadProgress: 0,
	viewMode: persisted?.viewMode || 'list',
	sortBy: persisted?.sortBy || 'name',
	sortAsc: persisted?.sortAsc ?? true,
	showHidden: persisted?.showHidden ?? false,
});

// ============================================================================
// Subscribe shim (centralized via store-utils)
// ============================================================================

const { subscribe, update: _update, notifySubscribers: _notifySubscribers, createDerived } =
	createSubscribers<FilesState>(
		() => _state,
		(v) => { _state = v; }
	);

// ============================================================================
// Exported Store
// ============================================================================

let deleteJobs = 0;
/**
 * Shows a delete as on its way until `end`; `step` marks one more path through.
 * Nothing on its way out stays picked, or it could be deleted twice.
 */
function startDelete(base: string, paths: string[]) {
	const id = ++deleteJobs;
	_update((s) => {
		const deleting = [...s.deleting, { id, base, paths, done: 0 }];
		return { ...s, deleting, selectedFiles: new Set(staying(deleting, base, [...s.selectedFiles])) };
	});
	return {
		step: () => _update((s) => ({ ...s, deleting: s.deleting.map((job) => (job.id === id ? { ...job, done: job.done + 1 } : job)) })),
		end: () => _update((s) => ({ ...s, deleting: s.deleting.filter((job) => job.id !== id) }))
	};
}

/** Is `path` going, by itself or with a folder around it? */
export function isGoing(jobs: DeleteJob[], base: string, path: string): boolean {
	return jobs.some((job) => job.base === base && job.paths.some((gone) => path === gone || path.startsWith(`${gone}/`)));
}

/** The paths no delete is taking: all that can be picked. */
function staying(jobs: DeleteJob[], base: string, paths: string[]): string[] {
	return paths.filter((path) => !isGoing(jobs, base, path));
}

export const files = {
	get current() {
		return _state;
	},

	subscribe,

	/** Base URL of the selected worker's file endpoints. */
	base(): string {
		return filesBaseFor(_state.workerId);
	},

	// ========================================================================
	// Worker
	// ========================================================================

	/**
	 * Show another worker's files (null = this worker). The previous worker's
	 * listing, path and selection are dropped at once, so nothing from it can
	 * be seen or acted on while the new worker loads.
	 */
	setWorker(id: string | null): void {
		const next = id || null;
		saveWorker(next);
		if (next === _state.workerId) return;
		_update((s) => ({
			...s,
			workerId: next,
			currentPath: '',
			files: [],
			selectedFiles: new Set<string>(),
			error: null,
			loadError: null,
			loadErrorStatus: null,
			loading: true,
		}));
		files.loadFiles();
	},

	// ========================================================================
	// Navigation
	// ========================================================================

	navigateTo(path: string): void {
		_update((s) => ({
			...s,
			currentPath: path,
			selectedFiles: new Set<string>(),
		}));
		files.loadFiles();
	},

	// ========================================================================
	// File Loading
	// ========================================================================

	async loadFiles(): Promise<void> {
		const currentPath = _state.currentPath;
		const showHidden = _state.showHidden;
		const base = files.base();
		const seq = ++_loadSeq;

		_update((s) => ({ ...s, loading: true, error: null, loadError: null, loadErrorStatus: null }));

		try {
			const params = new URLSearchParams({
				path: currentPath,
				show_hidden: showHidden.toString(),
			});

			const response = await fetch(`${base}/files?${params}`, withAuth({ }));

			if (!response.ok) {
				const message = await errorDetail(response, 'Failed to load files');
				throw new ListingError(message, response.status);
			}

			const data = await response.json();
			// A newer navigation (or show-hidden toggle) owns the listing now.
			if (seq !== _loadSeq) return;
			_update((s) => ({
				...s,
				files: data.files,
				loading: false,
			}));
		} catch (e) {
			if (seq !== _loadSeq) return;
			const loadError = e instanceof Error ? e.message : 'Failed to load files';
			// A network failure (no status) reaching this worker is as good as offline.
			const loadErrorStatus = e instanceof ListingError ? e.status : null;
			_update((s) => ({
				...s,
				files: [],
				selectedFiles: new Set<string>(),
				loading: false,
				loadError,
				loadErrorStatus,
			}));
		}
	},

	// ========================================================================
	// File Operations
	// ========================================================================

	async createFolder(name: string): Promise<boolean> {
		const currentPath = _state.currentPath;
		const base = files.base();

		try {
			const params = new URLSearchParams({ path: currentPath });

			const response = await fetch(`${base}/files/folder?${params}`, withAuth({
				method: 'POST',
				headers: {
					'Content-Type': 'application/json',
				},
				body: JSON.stringify({ name }),
			}));

			if (!response.ok) {
				throw new Error(await errorDetail(response, 'Failed to create folder'));
			}

			await files.loadFiles();
			return true;
		} catch (e) {
			const error = e instanceof Error ? e.message : 'Failed to create folder';
			_update((s) => ({ ...s, error }));
			return false;
		}
	},

	async rename(path: string, newName: string): Promise<boolean> {
		const base = files.base();
		try {
			const params = new URLSearchParams({ path });

			const response = await fetch(`${base}/files/rename?${params}`, withAuth({
				method: 'PUT',
				headers: {
					'Content-Type': 'application/json',
				},
				body: JSON.stringify({ new_name: newName }),
			}));

			if (!response.ok) {
				throw new Error(await errorDetail(response, 'Failed to rename'));
			}

			await files.loadFiles();
			return true;
		} catch (e) {
			const error = e instanceof Error ? e.message : 'Failed to rename';
			_update((s) => ({ ...s, error }));
			return false;
		}
	},

	async delete(path: string): Promise<boolean> {
		const base = files.base();
		const job = startDelete(base, [path]);
		try {
			const params = new URLSearchParams({ path });

			const response = await fetch(`${base}/files?${params}`, withAuth({
				method: 'DELETE',
			}));

			if (!response.ok) {
				throw new Error(await errorDetail(response, 'Failed to delete'));
			}

			// Another worker's files may be on screen now; none of this is about them.
			if (files.base() === base) await files.loadFiles();
			return true;
		} catch (e) {
			const error = e instanceof Error ? e.message : 'Failed to delete';
			if (files.base() === base) _update((s) => ({ ...s, error }));
			return false;
		} finally {
			// Kept until the list is read again, so nothing deleted looks like it stayed.
			job.end();
		}
	},

	/**
	 * Delete everything selected, on the worker it was selected on. Goes on past
	 * a refusal, leaves the open folder if it was deleted, and keeps the first
	 * refusal as `error`. True when everything went.
	 */
	async deleteSelected(): Promise<boolean> {
		const all = _state.selectedFiles;
		if (all.size === 0) return false;
		// Captured once: switching worker meanwhile must not send the rest elsewhere.
		const base = files.base();
		// A picked folder takes what is inside it along; asking for those as well
		// would only fail once it is gone.
		const paths = Array.from(all).filter((path) => {
			for (let at = path.lastIndexOf('/'); at > 0; at = path.lastIndexOf('/', at - 1)) {
				if (all.has(path.slice(0, at))) return false;
			}
			return true;
		});
		const job = startDelete(base, paths);
		const deleted: string[] = [];
		let failure: string | null = null;

		for (const path of paths) {
			try {
				const response = await fetch(`${base}/files?${new URLSearchParams({ path })}`, withAuth({ method: 'DELETE' }));
				if (!response.ok) throw new Error(await errorDetail(response, 'Failed to delete'));
				deleted.push(path);
			} catch (e) {
				failure ??= `Could not delete ${path}: ${e instanceof Error ? e.message : 'Failed to delete'}`;
			}
			job.step();
		}

		// Another worker's files are on screen now; none of this is about them.
		if (files.base() !== base) {
			job.end();
			return failure === null;
		}
		const open = _state.currentPath;
		const gone = deleted.find((path) => open === path || open.startsWith(`${path}/`));
		if (gone !== undefined) {
			const parent = gone.includes('/') ? gone.slice(0, gone.lastIndexOf('/')) : '';
			_update((s) => ({ ...s, currentPath: parent, selectedFiles: new Set<string>() }));
		}
		await files.loadFiles();
		job.end();
		// The reload clears `error`; the refusal must outlive it.
		if (failure && files.base() === base) _update((s) => ({ ...s, error: failure }));
		return failure === null;
	},

	// ========================================================================
	// Upload
	// ========================================================================

	async uploadFiles(fileList: FileList): Promise<boolean> {
		const currentPath = _state.currentPath;
		// Captured once: switching worker mid-upload must not send the rest elsewhere.
		const base = files.base();
		if (fileList.length === 0) return false;

		_update((s) => ({ ...s, uploading: true, uploadProgress: 0, error: null }));

		const total = fileList.length;
		let completed = 0;
		try {
			for (const file of Array.from(fileList)) {
				const formData = new FormData();
				formData.append('file', file);
				formData.append('path', currentPath);

				const response = await fetch(`${base}/upload`, withAuth({
					method: 'POST',
					body: formData,
				}));

				if (!response.ok) {
					throw new Error(await errorDetail(response, `Failed to upload ${file.name}`));
				}

				completed++;
				_update((s) => ({
					...s,
					uploadProgress: Math.round((completed / total) * 100),
				}));
			}

			_update((s) => ({ ...s, uploading: false, uploadProgress: 0 }));
			await files.loadFiles();
			return true;
		} catch (e) {
			const error = e instanceof Error ? e.message : 'Failed to upload files';
			// Files before the failing one did land: show them (before setting the
			// error, since a reload clears it).
			if (completed > 0) await files.loadFiles();
			_update((s) => ({
				...s,
				uploading: false,
				uploadProgress: 0,
				error,
			}));
			return false;
		}
	},

	// ========================================================================
	// Download
	// ========================================================================

	async downloadFile(path: string, filename: string): Promise<void> {
		try {
			const params = new URLSearchParams({ path });

			const response = await fetch(`${files.base()}/files/download?${params}`, withAuth({ }));

			if (!response.ok) {
				throw new Error(await errorDetail(response, 'Failed to download'));
			}

			// Create blob and download
			const blob = await response.blob();
			const url = window.URL.createObjectURL(blob);
			const a = document.createElement('a');
			a.href = url;
			a.download = filename;
			document.body.appendChild(a);
			a.click();
			window.URL.revokeObjectURL(url);
			document.body.removeChild(a);
		} catch (e) {
			const error = e instanceof Error ? e.message : 'Failed to download';
			_update((s) => ({ ...s, error }));
		}
	},

	// ========================================================================
	// Selection
	// ========================================================================

	toggleSelection(path: string): void {
		_update((s) => {
			const newSelection = new Set(s.selectedFiles);
			if (newSelection.has(path)) {
				newSelection.delete(path);
			} else {
				newSelection.add(path);
			}
			return { ...s, selectedFiles: newSelection };
		});
	},

	/** The listed paths that can be picked: a row being deleted cannot. */
	selectable(): string[] {
		return staying(_state.deleting, files.base(), _state.files.map((f) => f.path));
	},

	/** Add several paths to the selection, but for those being deleted. */
	selectPaths(paths: string[]): void {
		_update((s) => ({ ...s, selectedFiles: new Set([...s.selectedFiles, ...staying(s.deleting, files.base(), paths)]) }));
	},

	selectAll(): void {
		_update((s) => ({
			...s,
			selectedFiles: new Set(files.selectable()),
		}));
	},

	clearSelection(): void {
		_update((s) => ({
			...s,
			selectedFiles: new Set<string>(),
		}));
	},

	// ========================================================================
	// View Settings
	// ========================================================================

	toggleShowHidden(): void {
		_update((s) => {
			const newState = { ...s, showHidden: !s.showHidden };
			saveToStorage(newState);
			return newState;
		});
		files.loadFiles();
	},

	// ========================================================================
	// Error Handling
	// ========================================================================

	clearError(): void {
		_update((s) => ({ ...s, error: null }));
	},

	// ========================================================================
	// Server Sync
	// ========================================================================

	/**
	 * Sync preferences from server (call after authentication)
	 * Server is the source of truth for UI preferences
	 */
	async syncFromServer(): Promise<void> {
 await preferenceSync.refresh(SERVER_PREFERENCE_KEY);
},

	// ========================================================================
	// Reset
	// ========================================================================

	reset(): void {
		_state = {
			workerId: null,
			currentPath: '',
			files: [],
			loading: false,
			error: null,
			loadError: null,
			loadErrorStatus: null,
			selectedFiles: new Set(),
			deleting: [],
			uploading: false,
			uploadProgress: 0,
			viewMode: 'list',
			sortBy: 'name',
			sortAsc: true,
			showHidden: false,
		};
		_notifySubscribers();
	},
};

// ============================================================================
// Derived Stores (via store-utils createDerived)
// ============================================================================

// Derived: Current path breadcrumbs
export const breadcrumbs = createDerived(() => {
	const parts = _state.currentPath.split('/').filter(Boolean);
	const crumbs = [{ name: 'Workspace', path: '' }];

	let currentPath = '';
	for (const part of parts) {
		currentPath = currentPath ? `${currentPath}/${part}` : part;
		crumbs.push({ name: part, path: currentPath });
	}

	return crumbs;
});

// Derived: Sorted files
export const sortedFiles = createDerived(() => {
	const sorted = [..._state.files];

	sorted.sort((a, b) => {
		// Directories always first
		if (a.type !== b.type) {
			return a.type === 'directory' ? -1 : 1;
		}

		let comparison = 0;
		switch (_state.sortBy) {
			case 'name':
				comparison = a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
				break;
			case 'size':
				comparison = (a.size || 0) - (b.size || 0);
				break;
			case 'modified':
				comparison = new Date(a.modifiedAt).getTime() - new Date(b.modifiedAt).getTime();
				break;
		}

		return _state.sortAsc ? comparison : -comparison;
	});

	return sorted;
});
preferenceSync.register(SERVER_PREFERENCE_KEY, {
 read: () => ({ viewMode: _state.viewMode, sortBy: _state.sortBy, sortAsc: _state.sortAsc, showHidden: _state.showHidden }),
 apply(value) {
  const raw = (value ?? {}) as Partial<FilesPreferences>;
  const prefs: FilesPreferences = {
   viewMode: raw.viewMode === 'grid' ? 'grid' : 'list',
   sortBy: raw.sortBy && ['name', 'size', 'modified', 'type'].includes(raw.sortBy) ? raw.sortBy : 'name',
   sortAsc: typeof raw.sortAsc === 'boolean' ? raw.sortAsc : true,
   showHidden: typeof raw.showHidden === 'boolean' ? raw.showHidden : false
  };
  const changedHidden = prefs.showHidden !== _state.showHidden;
  _update(s => ({ ...s, ...prefs }));
  if (browser) localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
  if (changedHidden && _state.currentPath) void files.loadFiles();
 }
});
