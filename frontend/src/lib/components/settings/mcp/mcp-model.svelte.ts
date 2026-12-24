/**
 * MCP servers: the data and form state behind Settings > MCP servers.
 *
 * - Servers come from the shared `mcp` store, so the Projects card and this
 *   page always agree.
 * - Each server keeps its own form while the page is open, so switching
 *   between servers never drops unsaved edits. Saving is explicit.
 * - "Add server" makes one local draft (never two).
 * - When the list reloads (a change from another tab or device), a clean form
 *   follows the new values; a dirty form keeps the user's edits and is
 *   flagged "changed elsewhere" or "deleted elsewhere".
 * - Built-in servers are read-only and have no form.
 */
import { Globe, Server, Terminal, Zap } from 'lucide-svelte';
import { mcp } from '$lib/stores/mcp.svelte';
import {
	getServerTypeLabel,
	validateMcpServerConfig,
	type CreateMcpServerRequest,
	type McpServerInfo,
	type McpServerType
} from '$lib/api/mcp';
import { isForbidden } from '$lib/settings/access.svelte';
import type { SettingsIcon } from '$lib/settings/categories';
import { EditableCollection, message } from '../shell/editable-collection.svelte';

/**
 * The draft's item id. Servers are keyed by name, and a name is only letters,
 * digits, hyphens and underscores, so the colon keeps a saved server from ever
 * taking the draft's id (a server named `new-mcp-server` is allowed).
 */
export const DRAFT_ID = 'draft:new-mcp-server';

export interface Pair {
	key: string;
	value: string;
}

export interface McpForm {
	name: string;
	description: string;
	type: McpServerType;
	command: string;
	/** Space-separated, as typed. */
	args: string;
	url: string;
	env: Pair[];
	headers: Pair[];
}

export const TYPE_OPTIONS: { value: McpServerType; label: string }[] = [
	{ value: 'stdio', label: 'Local process' },
	{ value: 'http', label: 'HTTP' },
	{ value: 'sse', label: 'SSE' }
];

export function emptyForm(): McpForm {
	return { name: '', description: '', type: 'stdio', command: '', args: '', url: '', env: [], headers: [] };
}

function pairs(record: Record<string, string> | undefined): Pair[] {
	return Object.entries(record ?? {}).map(([key, value]) => ({ key, value }));
}

export function formFromServer(s: McpServerInfo): McpForm {
	return {
		name: s.name,
		description: s.description ?? '',
		type: s.type,
		command: s.command ?? '',
		args: s.args?.join(' ') ?? '',
		url: s.url ?? '',
		env: pairs(s.env),
		headers: pairs(s.headers)
	};
}

function record(list: Pair[]): Record<string, string> | undefined {
	const kept = list.filter((p) => p.key.trim());
	return kept.length ? Object.fromEntries(kept.map((p) => [p.key.trim(), p.value])) : undefined;
}

/** The request body for a form. Fields for the other transport are left out. */
export function configFromForm(f: McpForm): CreateMcpServerRequest {
	const local = f.type === 'stdio';
	const args = f.args.trim();
	return {
		name: f.name.trim(),
		type: f.type,
		command: local ? f.command.trim() : undefined,
		args: local && args ? args.split(/\s+/) : undefined,
		url: local ? undefined : f.url.trim(),
		env: record(f.env),
		headers: local ? undefined : record(f.headers),
		description: f.description.trim() || undefined
	};
}

export function typeIcon(type: string): SettingsIcon {
	switch (type) {
		case 'stdio':
			return Terminal;
		case 'sse':
			return Zap;
		case 'http':
			return Globe;
		default:
			return Server;
	}
}

/** One line under the name: the command, the URL, or what a built-in is. */
export function detailLine(s: McpServerInfo): string {
	if (s.type === 'stdio' && s.command) return s.command + (s.args?.length ? ' ' + s.args.join(' ') : '');
	if ((s.type === 'sse' || s.type === 'http') && s.url) return s.url;
	if (s.cli_flag) return `CLI flag --${s.cli_flag}`;
	if (s.builtin) return 'In-process SDK server';
	return getServerTypeLabel(s.type);
}

export class McpModel extends EditableCollection<McpServerInfo, McpForm> {
	protected readonly draftId = DRAFT_ID;
	protected row = (name: string) => this.server(name);
	protected toForm = formFromServer;
	protected snapshot = (f: McpForm) => JSON.stringify(f);
	protected emptyForm = emptyForm;

	protected canEdit(s: McpServerInfo): boolean {
		return !s.builtin;
	}

	get servers(): McpServerInfo[] {
		return mcp.current.globalServers ?? [];
	}

	get custom(): McpServerInfo[] {
		return this.servers.filter((s) => !s.builtin);
	}

	get builtins(): McpServerInfo[] {
		return this.servers.filter((s) => s.builtin);
	}

	server(name: string): McpServerInfo | undefined {
		return this.servers.find((s) => s.name === name);
	}

	async load(): Promise<void> {
		this.loading = true;
		if (!this.loaded && mcp.showLastGlobalServers()) this.loaded = true;
		try {
			if (!(await mcp.loadGlobalServers())) return;
			this.forbidden = false;
			this.loadError = '';
			this.loaded = true;
			this.reconcile();
		} catch (e) {
			if (isForbidden(e)) this.forbidden = true;
			else this.loadError = 'Could not load MCP servers';
		} finally {
			this.loading = false;
		}
	}

	/** Saves the form. Returns the server name on success. */
	async save(id: string): Promise<string | null> {
		const f = this.form(id);
		if (!f || this.saving) return null;
		const config = configFromForm(f);
		const check = validateMcpServerConfig(config);
		if (!check.valid) {
			this.errors[id] = check.errors;
			return null;
		}
		delete this.errors[id];
		this.saving = id;
		try {
			if (id === DRAFT_ID) {
				if (this.server(config.name)) {
					this.errors[id] = [`A server named ${config.name} already exists`];
					return null;
				}
				const created = await mcp.addGlobalServer(config);
				this.draft = null;
				const name = created?.name ?? config.name;
				this.adopt(name, created ?? { ...config, scope: 'user', enabled: true } as McpServerInfo);
				return name;
			}
			const { name: _name, ...update } = config;
			// Deleted elsewhere while the user kept editing: Save adds it back.
			const saved = this.server(id)
				? await mcp.updateGlobalServer(id, update)
				: await mcp.addGlobalServer({ ...update, name: id });
			const fresh = saved ?? this.server(id);
			if (fresh) this.forms[id] = formFromServer(fresh);
			this.baselines[id] = this.snapshot(this.forms[id]);
			delete this.remote[id];
			return id;
		} catch (e) {
			this.errors[id] = [isForbidden(e) ? 'You need owner access to change servers' : message(e, 'Could not save the server')];
			return null;
		} finally {
			this.saving = null;
			mcp.clearError();
		}
	}

	async remove(id: string): Promise<boolean> {
		try {
			await mcp.removeGlobalServer(id);
			this.drop(id);
			delete this.errors[id];
			delete this.remote[id];
			return true;
		} catch (e) {
			this.errors[id] = [message(e, 'Could not delete the server')];
			return false;
		} finally {
			mcp.clearError();
		}
	}
}
