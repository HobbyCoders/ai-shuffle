/**
 * Pure helpers behind the Agents page list and detail: which agents a search
 * and the filters show, how the list splits into sections, and how an agent's
 * model reads ("Default" or the pinned model). No Svelte, so they unit-test
 * without rendering.
 */
import type { Profile } from '$lib/api/client';
import { codePoints, cutCodePoints } from '$lib/utils/code-points';
import {
	ANY_PROVIDER_KEY,
	NATIVE_PROVIDER_KEY,
	VOICE_PROVIDER_KEY,
	decodeProviderModel,
	encodeProviderModel,
	subagentPickerValue,
	type ClaudeAuthInfo,
	type ProviderEntry
} from '$lib/constants/models';

/**
 * A new agent's subagent binding for the default model. A Claude alias pins
 * the native key; a `prov:<row id>:<model>` default (the worker's default when
 * Claude has no credential) pins that provider's own key instead, never the
 * native one. Empty when there is no default.
 */
export function defaultModelBinding(model: string | null | undefined): Record<string, string> {
	const value = (model ?? '').trim();
	if (!value) return {};
	const composite = decodeProviderModel(value);
	return composite ? { [composite.providerId]: value } : { [NATIVE_PROVIDER_KEY]: value };
}

export type AgentFilter = 'all' | 'yours' | 'builtin';
/** Folder filter value for agents in no folder. */
export const FOLDER_NONE = '__none';

export interface ListQuery {
	query: string;
	filter: AgentFilter;
	/** '' = all folders, FOLDER_NONE = no folder, else a folder name. */
	folder: string;
	/** Folder of each agent (groups store assignments). */
	assignments: Record<string, string>;
	/** Folders that still exist; an assignment to a deleted one counts as none. */
	folders: string[];
	/** The open agent stays listed even when the search no longer matches it. */
	selectedId: string | null;
}

export interface AgentSections {
	yours: Profile[];
	builtin: Profile[];
	/** Agents that match the query and filters (the kept-open one aside). */
	matches: number;
}

export function folderOf(id: string, assignments: Record<string, string>, folders: string[]): string {
	const f = assignments[id];
	return f && folders.includes(f) ? f : '';
}

/** Search covers name, description, id and folder, as on the old page. */
export function matchesSearch(p: Profile, q: string, folder: string): boolean {
	if (!q) return true;
	return [p.name, p.description, p.id, folder].filter(Boolean).join(' ').toLowerCase().includes(q);
}

export function sectionAgents(profiles: Profile[], opts: ListQuery): AgentSections {
	const q = opts.query.trim().toLowerCase();
	const out: AgentSections = { yours: [], builtin: [], matches: 0 };
	for (const p of profiles) {
		const folder = folderOf(p.id, opts.assignments, opts.folders);
		if (opts.filter === 'yours' && p.is_builtin) continue;
		if (opts.filter === 'builtin' && !p.is_builtin) continue;
		if (opts.folder === FOLDER_NONE && folder) continue;
		if (opts.folder && opts.folder !== FOLDER_NONE && folder !== opts.folder) continue;
		const hit = matchesSearch(p, q, folder);
		if (!hit && p.id !== opts.selectedId) continue;
		if (hit) out.matches += 1;
		if (p.is_builtin) out.builtin.push(p);
		else out.yours.push(p);
	}
	return out;
}

/** Provider rows with a model, the voice leg and the one-model-for-all entry aside. */
export function pinnedProviders(models: Record<string, string> | null | undefined): string[] {
	return Object.entries(models ?? {})
		.filter(([key, value]) => key && key !== VOICE_PROVIDER_KEY && key !== ANY_PROVIDER_KEY && typeof value === 'string' && value.trim())
		.map(([key]) => key);
}

/** How an agent's subagent model is set: the shared default, one model of its own, or one per provider. */
export type ModelMode = 'default' | 'single' | 'pinned';

export function modelMode(models: Record<string, string> | null | undefined): ModelMode {
	if (pinnedProviders(models).length > 0) return 'pinned';
	return models?.[ANY_PROVIDER_KEY]?.trim() ? 'single' : 'default';
}

/** The pinned model to show on a list row: native Claude, then the one for every provider, then any provider. */
export function pinnedModel(models: Record<string, string> | null | undefined): string | null {
	const m = models ?? {};
	const native = m[NATIVE_PROVIDER_KEY]?.trim();
	if (native) return native;
	const any = m[ANY_PROVIDER_KEY]?.trim();
	if (any) return any;
	const key = pinnedProviders(m)[0];
	return key ? m[key].trim() : null;
}

type VoiceProvider = Pick<ProviderEntry, 'id' | 'models' | 'usable' | 'task_ready' | 'account_ids'>;

/**
 * `value` as a voice call would run it now, or null when it cannot: a pin on a
 * switched-off account runs on the provider's active one, and the row needs the
 * model and a working credential. The server's `runs` in
 * `available_voice_subagents` (app/core/agent_provider_models.py).
 */
export function runnableModel(
	value: string,
	providers: readonly VoiceProvider[],
	claude?: Pick<ClaudeAuthInfo, 'task_ready'>
): string | null {
	const composite = decodeProviderModel(value);
	if (!composite) return claude?.task_ready === false ? null : value;
	const { providerId, modelId } = composite;
	const provider =
		providers.find((p) => p.id === providerId) ?? providers.find((p) => p.account_ids?.includes(providerId));
	// An older worker sends no `task_ready`; its `usable` is the closest answer.
	if (!provider || (provider.task_ready ?? provider.usable) === false) return null;
	return provider.models.some((model) => model.id === modelId) ? encodeProviderModel(provider.id, modelId) : null;
}

/**
 * The model a voice call runs this agent on when it has no voice entry of its
 * own, or null while it has none. Same order as the server's `_voice_binding`
 * (app/core/agent_provider_models.py): the pin for Claude callers, else the
 * one model for every provider, then the provider pins as `providers` lists
 * them, taking the first that can run; the subagent default only without any.
 * When none can run, the first is still named, and `runnableModel` says so.
 */
export function voiceModel(
	models: Record<string, string> | null | undefined,
	defaultModel: string | null | undefined,
	providers: readonly VoiceProvider[],
	claude?: Pick<ClaudeAuthInfo, 'task_ready'>
): string | null {
	const m = models ?? {};
	const rank = (key: string) => {
		const at = providers.findIndex((p) => p.id === key);
		return at < 0 ? providers.length : at;
	};
	const pins = pinnedProviders(m)
		.filter((key) => key !== NATIVE_PROVIDER_KEY)
		.sort((a, b) => rank(a) - rank(b) || (a < b ? -1 : 1));
	const own = [
		m[NATIVE_PROVIDER_KEY]?.trim() || m[ANY_PROVIDER_KEY]?.trim() || '',
		...pins.map((key) => subagentPickerValue(key, m[key]))
	].filter(Boolean);
	const candidates = own.length ? own : defaultModel ? [defaultModel] : [];
	for (const value of candidates) {
		const runs = runnableModel(value, providers, claude);
		if (runs) return runs;
	}
	return candidates[0] ?? null;
}

/**
 * Profile config's subagent model map, folding in a legacy top-level model. An
 * agent with one model for every provider has retired that legacy binding.
 */
export function profileModels(p: Profile): Record<string, string> {
	const config = (p.config ?? {}) as { provider_models?: Record<string, string>; model?: string; provider?: string | null };
	const models = { ...(config.provider_models ?? {}) };
	const key = config.provider || NATIVE_PROVIDER_KEY;
	if (config.model && !models[key] && !models[ANY_PROVIDER_KEY]) models[key] = config.model;
	return models;
}

/** Longest agent id the server accepts (`ProfileCreate.id` max_length). */
export const AGENT_ID_MAX = 50;
/** Longest agent name the server accepts (`ProfileBase.name` max_length, in code points). */
export const AGENT_NAME_MAX = 100;

/**
 * Why `name` cannot be saved yet, or null. The limit counts code points, as
 * the server's `max_length` does; the field never cuts what was typed.
 */
export function agentNameProblem(name: string): string | null {
	if (!name.trim()) return 'Required to save.';
	const n = codePoints(name);
	if (n > AGENT_NAME_MAX) return `Too long: ${n} of ${AGENT_NAME_MAX} characters. Shorten it to save.`;
	return null;
}

/** `base` cut so it plus `suffix` fits AGENT_ID_MAX, never ending on a dash. */
function fitId(base: string, suffix = ''): string {
	return base.slice(0, AGENT_ID_MAX - suffix.length).replace(/-+$/, '') + suffix;
}

/**
 * A free id for a new agent named `name` ("Release notes" → "release-notes",
 * then "-2"). Long names are cut to AGENT_ID_MAX characters, the suffix
 * included, so the id always saves and stays unique after the cut.
 */
export function uniqueAgentId(name: string, taken: Iterable<string>): string {
	const used = new Set(taken);
	const base =
		fitId(
			name
				.toLowerCase()
				.replace(/[^a-z0-9-]+/g, '-')
				.replace(/-+/g, '-')
				.replace(/^-|-$/g, '')
		) || 'agent';
	let id = base;
	for (let n = 2; used.has(id); n += 1) id = fitId(base, `-${n}`);
	return id;
}

/**
 * The name a duplicate of `name` gets ("Scribe" → "Scribe copy", then
 * "Scribe copy 2" when that is taken), within AGENT_NAME_MAX code points. A
 * long name is cut on a character boundary to make room, so a copy of a
 * copy at the limit still gets a name of its own.
 */
export function duplicateAgentName(name: string, taken: Iterable<string> = []): string {
	const used = new Set(taken);
	const fit = (suffix: string) => cutCodePoints(name, AGENT_NAME_MAX - codePoints(suffix)).trimEnd() + suffix;
	let copy = fit(' copy');
	for (let n = 2; used.has(copy); n += 1) copy = fit(` copy ${n}`);
	return copy;
}
