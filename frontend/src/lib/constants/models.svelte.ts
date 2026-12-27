/**
 * Claude model registry — single source of truth for the frontend.
 *
 * Wrapped in Svelte 5 `$state` so the registry can be hydrated at runtime
 * from `GET /api/v1/models` (the canonical backend registry). Consumers
 * read through the exported helpers (`getModels`, `getDefaultModel`,
 * `getModelLabel`, ...) and automatically see the hydrated values once
 * the boot fetch resolves.
 *
 * If the boot fetch never completes (offline, auth error, network flake),
 * the module retains `STATIC_*` metadata to label stored Claude selections.
 * Pickers do not offer those models until the backend reports a configured
 * Claude credential; provider choices always come from the synced registry.
 *
 * Callers should never hardcode a model ID inline — import `getModels`,
 * the helper functions below, or one of the sentinel constants instead.
 */

import { api } from '$lib/api/client';
import type { ReasoningCapabilities } from '$lib/api/model-providers';
import { classifyRow } from '$lib/components/settings/providers/providers-model';

/** Mythos has no alias: only the full ids a subscription's Claude Code lists. */
export type ModelFamily = 'haiku' | 'sonnet' | 'opus' | 'fable' | 'mythos';

export interface ModelOption {
	auto_permission_supported?: boolean;
	/** Model identifier (an Agent SDK shorthand alias) persisted to storage and sent to the backend/SDK. */
	value: string;
	/** Human-facing label for dropdowns and badges. */
	label: string;
	/** Badge family — maps to `.card-badge--{family}` CSS classes; null shows the muted badge. */
	family: ModelFamily | null;
	/**
	 * Maximum input context in tokens, as the model natively runs. The current
	 * Claude slugs (haiku/sonnet/opus/fable) are 1M. There is no
	 * opt-in toggle — the old `[1m]` suffix mechanism is retired.
	 */
	context_window?: number;
	effort_levels?: string[] | null;
	effort_metadata_version?: number;
	reasoning_capabilities?: ReasoningCapabilities;
	default_effort?: string | null;
	/** Benchmarked app initial pick; absent means keep the provider's omission. */
	initial_effort?: string | null;
}

/**
 * RETIRED MECHANISM — legacy-data normalizer only. The 1M window used to be an
 * opt-in capability toggled by appending this suffix to a stored model ID.
 * Current Claude slugs run 1M natively, so nothing writes it any more; stored
 * profiles can still hold e.g. `"opus[1m]"`, which `normalizeModel` strips.
 */
const LEGACY_1M_SUFFIX = '[1m]';
// Concrete IDs for true shorthand aliases, not the version-folding profile migration map.
const STATIC_EFFORT_MODEL_ALIASES: Record<string, string> = {
 haiku: 'claude-haiku-5-5', sonnet: 'claude-sonnet-5', opus: 'claude-opus-5', fable: 'claude-fable-5'
};
function effortBareModel(value: string): string {
 const bare = (decodeProviderModel(value)?.modelId ?? value).replace(/\[1m\]$/, '');
 return bare.startsWith('anthropic/claude-') ? bare.slice('anthropic/'.length) : bare;
}
export function canonicalEffortModel(value: string): string {
 const bare = effortBareModel(value);
 const concrete = _registry.effortModelAliases[bare] ?? bare;
 return concrete.startsWith('claude-') ? concrete.replace(/-\d{8}$/, '') : concrete;
}
export function isLegacyEffortAlias(value: string): boolean {
 return Object.prototype.hasOwnProperty.call(_registry.effortModelAliases, effortBareModel(value));
}
export function legacyEffortFamily(value: string): string | null {
 return /^claude-(haiku|sonnet|opus|fable)-\d/.exec(canonicalEffortModel(value))?.[1] ?? null;
}

// ---------------------------------------------------------------------------
// Static fallback — mirrors `app/core/model_registry.py` at build time.
// Keep in sync; drift is logged via `warnOnDrift` when hydration completes.
// ---------------------------------------------------------------------------

const STATIC_MODELS: readonly ModelOption[] = [
	{ value: 'haiku', label: 'Haiku', family: 'haiku', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'medium', effort_metadata_version: 1 },
	{ value: 'sonnet', label: 'Sonnet', family: 'sonnet', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high', effort_metadata_version: 1 },
	{ value: 'opus', label: 'Opus', family: 'opus', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high', effort_metadata_version: 1 },
	{ value: 'fable', label: 'Fable', family: 'fable', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high', effort_metadata_version: 1 }
] as const;

// Metadata for explicit version pins; these do not add picker presets.
// Keep aligned with model_registry._VERSIONED_MODELS and model_effort._CLI.
const STATIC_VERSIONED_MODELS: readonly ModelOption[] = [
	{ value: 'claude-haiku-5-5', label: 'Haiku 5.5', family: 'haiku', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'medium' },
	{ value: 'claude-haiku-4-5', label: 'Haiku 4.5', family: 'haiku', context_window: 200_000, effort_levels: [], default_effort: null },
	{ value: 'claude-haiku-4-5-20251001', label: 'Haiku 4.5', family: 'haiku', context_window: 200_000, effort_levels: [], default_effort: null },
	{ value: 'claude-opus-5-5', label: 'Opus 5.5', family: 'opus', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'medium' },
	{ value: 'claude-sonnet-5-5', label: 'Sonnet 5.5', family: 'sonnet', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'medium' },
	// Versions a subscription CLI offers by id (app/core/claude_cli_models.py).
	{ value: 'claude-fable-5-2', label: 'Fable 5.2', family: 'fable', context_window: 1_000_000 },
	{ value: 'claude-fable-5-1', label: 'Fable 5.1', family: 'fable', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high' },
	{ value: 'claude-fable-5', label: 'Fable 5', family: 'fable', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high' },
	{ value: 'claude-opus-5', label: 'Opus 5', family: 'opus', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high' },
	{ value: 'claude-opus-4-8', label: 'Opus 4.8', family: 'opus', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high' },
	{ value: 'claude-opus-4-7', label: 'Opus 4.7', family: 'opus', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'xhigh' },
	{ value: 'claude-opus-4-6', label: 'Opus 4.6', family: 'opus', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'max'], default_effort: 'high' },
	{ value: 'claude-sonnet-5', label: 'Sonnet 5', family: 'sonnet', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'xhigh', 'max'], default_effort: 'high' },
	{ value: 'claude-sonnet-4-6', label: 'Sonnet 4.6', family: 'sonnet', context_window: 1_000_000, effort_levels: ['low', 'medium', 'high', 'max'], default_effort: 'high' }
];

const STATIC_DEFAULT = 'sonnet';

const STATIC_LEGACY_MAP: Readonly<Record<string, string>> = {
	'claude-haiku-5-5': 'haiku',
	'claude-sonnet-4-6': 'sonnet',
	'claude-sonnet-4-6[1m]': 'sonnet',
	'claude-sonnet-5': 'sonnet',
	'claude-sonnet-5[1m]': 'sonnet',
	'claude-fable-5': 'fable',
	'claude-fable-5[1m]': 'fable',
	'claude-opus-4-6': 'opus',
	'claude-opus-4-6[1m]': 'opus',
	'claude-opus-4-7': 'opus',
	'claude-opus-4-7[1m]': 'opus',
	'claude-opus-4-8': 'opus',
	'claude-opus-4-8[1m]': 'opus',
	'claude-opus-5': 'opus',
	'claude-opus-5[1m]': 'opus'
};

/** Sentinel value meaning "inherit from parent" (used by subagents). */
const INHERIT_VALUE = '';

/** Sentinel value meaning "custom free-text entry" (used by the `Custom…` dropdown option). */
export const CUSTOM_VALUE = '__custom__';

/** Reserved key used by agent `provider_models` maps for native Claude. */
export const NATIVE_PROVIDER_KEY = '__native__';

/**
 * The voice-mode leg of an agent's subagent map (`config.provider_models`).
 * Not a provider row: a voice call is funded by an OpenAI Realtime provider,
 * but the workers it dispatches can run on any leg. Without this entry they run
 * on the agent's own model; it names another one for calls only — a bare native
 * model id, or a `prov:<providerId>:<modelId>` composite — or `VOICE_OFF`.
 * Mirrors the backend's `VOICE_PROVIDER_KEY` (app/core/agent_provider_models.py).
 */
export const VOICE_PROVIDER_KEY = '__voice__';

/** The voice entry that keeps an agent out of calls: no model id. Mirrors the backend's `VOICE_OFF`. */
export const VOICE_OFF = 'prov:off';

/**
 * An agent's one subagent model for every calling provider. An entry for the
 * caller's own provider wins over it. Mirrors the backend's `ANY_PROVIDER_KEY`.
 */
export const ANY_PROVIDER_KEY = '__any__';

// ---------------------------------------------------------------------------
// Provider-model composite codec (`prov:<providerId>:<modelId>`)
// ---------------------------------------------------------------------------

/** Prefix marking a value as a provider-scoped model composite. */
export const PROVIDER_MODEL_PREFIX = 'prov:';

/** The two halves of a decoded `prov:<providerId>:<modelId>` composite. */
export interface DecodedProviderModel {
	providerId: string;
	modelId: string;
}

/**
 * Encode a provider-scoped model selection.
 *
 * The composite is the ONE wire/storage shape for "this specific model on this
 * specific provider" — used by the profile editor's ModelPicker and by the
 * chat composer's model override (PA13). The backend decodes it in
 * `app/core/query_options.py`, where the decoded provider id REBINDS the turn's
 * provider.
 */
export function encodeProviderModel(providerId: string, modelId: string): string {
	return `${PROVIDER_MODEL_PREFIX}${providerId}:${modelId}`;
}

/**
 * Decode a `prov:<providerId>:<modelId>` composite, or `null` when `value` is
 * not a composite (a native Claude alias, a custom id, empty, …).
 *
 * Splits on the FIRST colon after the prefix only: provider model ids routinely
 * contain both `/` and `:` themselves (e.g. OpenRouter's
 * `meta-llama/llama-3.1-8b-instruct:free`), so a naive `split(':')` corrupts
 * them. A composite with an empty provider id or an empty model id is rejected
 * (returns `null`) rather than silently producing a half-value.
 */
export function decodeProviderModel(
	value: string | null | undefined
): DecodedProviderModel | null {
	if (!value || !value.startsWith(PROVIDER_MODEL_PREFIX)) return null;
	const rest = value.slice(PROVIDER_MODEL_PREFIX.length);
	const sep = rest.indexOf(':');
	if (sep <= 0) return null;
	const providerId = rest.slice(0, sep);
	const modelId = rest.slice(sep + 1);
	if (!providerId || !modelId) return null;
	return { providerId, modelId };
}

/** True when `value` is a well-formed provider-model composite. */
export function isProviderModel(value: string | null | undefined): boolean {
	return decodeProviderModel(value) !== null;
}

/**
 * Wire value for an Agents-tab ModelPicker given a stored `provider_models` entry.
 *
 * Stored values are a Claude alias, a `prov:` composite, or (legacy) a bare
 * model id meaning "on this provider key". The unscoped picker needs composites
 * to highlight a provider row and bare aliases to highlight Claude.
 */
export function subagentPickerValue(
	key: string,
	stored: string | null | undefined
): string {
	const value = (stored || '').trim();
	if (!value) return '';
	if (isProviderModel(value)) return value;
	if (key === NATIVE_PROVIDER_KEY || key === VOICE_PROVIDER_KEY || key === ANY_PROVIDER_KEY) return value;
	// The server's `is_native_claude_model`: hidden from the picker is still Claude.
	if (getModelFamily(value) || /^claude/i.test(value)) return normalizeModel(value) || value;
	return encodeProviderModel(key, value);
}

/** A curated model offered by an admin-configured non-Anthropic gateway. */
export interface ProviderModel {
	id: string;
	label: string;
	/**
	 * Context window (tokens) resolved FOR THIS MODEL by the registry payload
	 * (`app/core/model_registry.resolve_provider_context_window`): the model's
	 * own curated/upstream value, then the built-in preset roster, then the
	 * provider row's column. Absent/null when nothing declares one — consumers
	 * fall back to the default window.
	 */
	context_window?: number | null;
	/** Selectable session windows; [] means this provider offers no override. */
	context_window_choices?: number[];
	/** Effective levels accepted by this route; [] means no adjustable effort. */
	effort_levels?: string[] | null;
	effort_metadata_version?: number;
	reasoning_capabilities?: ReasoningCapabilities;
	default_effort?: string | null;
	/** Benchmarked app initial pick; absent means keep the provider's omission. */
	initial_effort?: string | null;
	/** True when this route offers OpenAI's Ultrafast tier (`app/core/model_speed.py`):
	 *  a ChatGPT sign-in whose own catalog lists it, or a documented API-key model. */
	ultrafast?: boolean;
}

/**
 * How a provider row authenticates: a ChatGPT/Codex OAuth subscription, or an
 * API key. Mirrors the backend's `auth_kind` (see `app/core/model_registry.py`).
 */
export type ProviderAuthKind = 'subscription' | 'api';

/**
 * An enabled `model_providers` row, as exposed by the registry (never
 * carries the encrypted auth token — see `app/db/model_providers.py`).
 */
export interface ProviderEntry {
	auto_permission_supported?: boolean;
	id: string;
	name: string;
	provider_type: string;
	models: ProviderModel[];
	default_model: string | null;
	/** Subscription vs API-key auth. Defaults to `'api'` on an older payload. */
	auth_kind: ProviderAuthKind;
	/**
	 * Subscription plan string for a subscription row (e.g. `'prolite'`), taken
	 * from the provider's latest usage snapshot. `null` for API-key rows and for
	 * a subscription row whose snapshot hasn't landed yet.
	 */
	plan_type: string | null;
	/**
	 * Sign-in mode label (`chatgpt` / `grok`, else null). An older ChatGPT or
	 * SuperGrok sign-in is a `custom` row with this mode. Absent on an older payload.
	 */
	auth_mode?: string | null;
	/**
	 * Whether the worker's credential gate counts this row as able to run now
	 * (`list_usable_model_providers`). Null/absent when unknown (older worker).
	 */
	usable?: boolean | null;
	/** False when a subagent could not start on this row now (no credential, a lapsed sign-in). */
	task_ready?: boolean;
	/** Switched-off accounts of this provider: a saved pin that names one runs on this row. */
	account_ids?: string[];
}

/**
 * How NATIVE Claude authenticates on THIS install, as reported by the registry
 * (see `_claude_payload` in `app/core/model_registry.py`). There is no
 * `model_providers` row for Anthropic, so this block is the only carrier of the
 * Claude brand's auth kind + subscription plan.
 *
 * Both fields are `null` until hydration lands (and stay null if the backend
 * couldn't resolve them), which the display rules read as "nothing to show".
 */
export interface ClaudeAuthInfo {
	/** `'api'` on a stored Anthropic API key, `'subscription'` on OAuth account. */
	auth_kind: ProviderAuthKind | null;
	/** Subscription tier for account auth (e.g. `'max'`); null otherwise/unknown. */
	plan_type: string | null;
	/** False when a subagent could not start on Claude now (switched off, signed out). */
	task_ready?: boolean;
	/** When this worker's subscription CLI last reported its model list. */
	cli_models?: { cli_version: string | null; captured_at: string | null } | null;
}

// ---------------------------------------------------------------------------
// Reactive state — hydrated from `/api/v1/models` on boot.
// ---------------------------------------------------------------------------

interface RegistryState {
	models: ModelOption[];
	/** Native Claude models hidden from pickers, kept with live metadata for existing chats. */
	hiddenModels: ModelOption[];
	default: string;
	legacyMap: Record<string, string>;
	effortModelAliases: Record<string, string>;
	providers: ProviderEntry[];
	claude: ClaudeAuthInfo;
	hydrated: boolean;
	/**
	 * Agent providers that can run now (`/auth/status` -> `agent_gate.ready_providers`):
	 * `claude`, `openai`, `grok`, `openrouter`, `gw:<row id>`. Null when unknown
	 * (not loaded yet, or an older worker): the server's default is used as is.
	 */
	readyProviders: string[] | null;
	/** The worker's `/api/models` payload named a default (older workers may not). */
	serverDefaultSet: boolean;
}

const _registry = $state<RegistryState>({
	models: [...STATIC_MODELS],
	hiddenModels: [],
	default: STATIC_DEFAULT,
	serverDefaultSet: false,
	legacyMap: { ...STATIC_LEGACY_MAP },
	effortModelAliases: { ...STATIC_EFFORT_MODEL_ALIASES },
	providers: [],
	claude: { auth_kind: null, plan_type: null },
	hydrated: false,
	readyProviders: null
});

// ---------------------------------------------------------------------------
// Public accessors — prefer these over touching `_registry` directly.
// ---------------------------------------------------------------------------

/**
 * The four short ids with plain family labels ("Opus"), describing no
 * particular sign-in: for a Claude credential that is not the one running.
 */
export function getBuiltInAliases(): readonly ModelOption[] {
	return STATIC_MODELS;
}

/** Ordered list of selectable models. Reactive in Svelte component contexts. */
export function getModels(): readonly ModelOption[] {
	return _registry.models;
}

/** Only a verified delegated Claude route advertises classifier-based tool approval. */
export function supportsAutoPermission(value: string | null | undefined): boolean {
	const composite = decodeProviderModel(value);
	if (composite) return _registry.providers.find(p => p.id === composite.providerId)?.auto_permission_supported === true;
	const target = value || getDefaultModel();
	return target ? getNativeModel(target)?.auto_permission_supported === true : false;
}

/**
 * Default model used when nothing is configured yet. Reactive.
 *
 * The server's default (`/api/models` `default`) is the source of truth: the
 * worker runs that model when a chat picks none, so every label and implicit
 * choice uses it. When the server names none (an older worker, or before
 * hydration), or names one the browser can positively tell cannot run, it is
 * computed here from a provider that can run (see `resolveDefaultModel`).
 *
 * Unattended runs (automations, wake-ups, connectors, API) do not follow this
 * chat default; see `automationFallbackModel`.
 */
export function getDefaultModel(): string {
	return resolveDefaultModel(_registry.default, _registry.readyProviders, _registry.providers, _registry.models);
}

/** The server's own default, before readiness is applied. */
export function getServerDefaultModel(): string {
	return _registry.default;
}

/** Record which agent providers can run (`agent_gate.ready_providers`); null when unknown. */
export function setReadyProviders(ids: readonly string[] | null | undefined): void {
	const next = Array.isArray(ids) ? ids.filter((id): id is string => typeof id === 'string') : null;
	const prev = _registry.readyProviders;
	if (prev === next || (prev && next && prev.length === next.length && prev.every((id, i) => id === next[i]))) return;
	_registry.readyProviders = next;
}

/**
 * The provider id a registry row counts as in `ready_providers`. Must match
 * the worker's `credential_gate.provider_id_for_row` (app/core/credential_gate.py):
 * `auth_mode` first, so a legacy `custom` row signed in with ChatGPT or SuperGrok
 * is `openai` / `grok`, then `provider_type`.
 */
function brandOfEntry(id: string, entry: Pick<ProviderEntry, 'provider_type' | 'auth_mode'> | undefined): string {
	switch (entry ? classifyRow({ provider_type: entry.provider_type, auth_mode: entry.auth_mode ?? null }) : 'custom') {
		case 'chatgpt': case 'openai': return 'openai';
		case 'grok': case 'xai': return 'grok';
		case 'openrouter': return 'openrouter';
		case 'kimi': return 'kimi';
		case 'minimax': return 'minimax';
		case 'opencode': return 'opencode';
		case 'google': return 'google';
		case 'antigravity': return 'antigravity';
		default: return `gw:${id}`;
	}
}

/** The provider a model value runs on: `claude`, `openai`, `grok`, `openrouter` or `gw:<row id>`. */
export function providerOfModel(value: string, providers: readonly ProviderEntry[]): string {
	const composite = decodeProviderModel(value);
	if (!composite) return 'claude';
	return brandOfEntry(composite.providerId, providers.find((p) => p.id === composite.providerId));
}

/**
 * The default model given which providers can run.
 *
 * - Readiness unknown, or nothing ready: the server's default as is.
 * - The server's default is kept unless the browser can positively tell its
 *   provider cannot run: a Claude alias while `claude` is not ready, or a
 *   `prov:<row id>:<model>` whose row is missing from `/api/models` or that
 *   the worker marks unusable. A composite whose row exists but whose brand
 *   does not match `ready_providers` is trusted: the worker picked it from
 *   its own usable rows, and a classification mismatch must not override it.
 * - Otherwise the first ready provider with a usable model, in the same order as the
 *   worker's `credential_gate.default_provider_model`: provider rows oldest
 *   first (a newly added key never takes the default over, #1522), each row's
 *   default when it lists it (else its first model), subscription rows first;
 *   Claude's own default last.
 */
export function resolveDefaultModel(
	serverDefault: string,
	ready: readonly string[] | null,
	providers: readonly ProviderEntry[],
	claudeModels: readonly ModelOption[]
): string {
	// An explicit empty server default means eligible provider(s) exist with 0
	// enabled models — keep it empty instead of falling back to another provider.
	// (Older workers that omit `default` hydrate `STATIC_DEFAULT`, never `''`.)
	if (!serverDefault) return '';
	if (!ready || ready.length === 0) return serverDefault;
	if (!serverDefaultCannotRun(serverDefault, ready, providers)) return serverDefault;
	// Never Antigravity on its own (as `default_provider_model` on the server):
	// a personal Google sign-in would carry ordinary chats unasked, and its
	// guard refuses the background jobs an implicit default also serves.
	// Never `gw:claude-api` either (matching `credential_gate.py`): a saved
	// Anthropic API key is never a last-resort default outside API-key mode.
	const implicit = ready.filter((b) => b !== 'antigravity' && b !== 'gw:claude-api');
	const order = [...implicit.filter((b) => b !== 'claude'), ...implicit.filter((b) => b === 'claude')];
	for (const brand of order) {
		if (brand === 'claude') {
			const preferred = claudeModels.find((m) => m.value === STATIC_DEFAULT) ?? claudeModels[0];
			if (preferred) return preferred.value;
			continue;
		}
		// `/api/models` lists rows newest first; the worker picks the oldest.
		const entries = [...providers]
			.reverse()
			.filter((p) => p.usable !== false && brandOfEntry(p.id, p) === brand)
			.sort((a, b) => Number(b.auth_kind === 'subscription') - Number(a.auth_kind === 'subscription'));
		for (const entry of entries) {
			const listed = entry.models.some((m) => m.id === entry.default_model);
			const modelId = (listed ? entry.default_model : null) || entry.models[0]?.id;
			if (modelId) return encodeProviderModel(entry.id, modelId);
		}
	}
	return serverDefault;
}

/** Whether the browser can positively tell the server's default cannot run now. */
function serverDefaultCannotRun(value: string, ready: readonly string[], providers: readonly ProviderEntry[]): boolean {
	const composite = decodeProviderModel(value);
	if (!composite) return !ready.includes('claude');
	const row = providers.find((p) => p.id === composite.providerId);
	return !row || row.usable === false;
}

/** True once the registry has been hydrated from the backend. */
export function isRegistryHydrated(): boolean {
	return _registry.hydrated;
}

/** True once the boot hydration's retries ran out without a catalog. */
let _registryUnavailable = $state(false);

/** The catalog's load state, so a picker can tell "not loaded" from "empty". */
export function registryLoadState(): 'loading' | 'unavailable' | 'ready' {
	return _registry.hydrated ? 'ready' : _registryUnavailable ? 'unavailable' : 'loading';
}

/**
 * Enabled non-Anthropic model gateways (admin-configured in "AI Providers").
 * Empty until hydration completes — there is no static fallback, since
 * providers are entirely db-sourced. Reactive in Svelte component contexts.
 */
export function getProviders(): readonly ProviderEntry[] {
	return _registry.providers;
}

/**
 * How native Claude authenticates on THIS install (auth kind + subscription
 * plan). Nulls until hydration lands. Reactive in Svelte component contexts.
 *
 * It describes the LOCAL install only — a per-install usage snapshot's own
 * `planType` is authoritative for any other install.
 */
export function getClaudeAuth(): ClaudeAuthInfo {
	return _registry.claude;
}

// ---------------------------------------------------------------------------
// Provider display naming — the ONE place the brand/subtext rules live.
//
// Every surface that names a provider (the context/usage popover, the chat
// composer's model dropdown, the agents-UI ModelPicker) renders a BRAND NAME
// plus a SUBTEXT saying how that row authenticates:
//
//   provider_type 'chatgpt'  → "OpenAI" · <plan>   (subscription, e.g. "prolite")
//   provider_type 'openai'   → "OpenAI" · "API"    (API key)
//   provider_type 'grok'     → "Grok"   · <plan>   (SuperGrok subscription)
//   provider_type 'xai'      → "Grok"   · "API"    (xAI API key)
//   any other row            → <row name> · "API"
//   provider_type 'anthropic'→ "Claude" · "API"    (the saved Anthropic key,
//                              the built-in "Claude API" row, run natively)
//   native Claude            → "Claude" · <plan> for a subscription account,
//                              "Claude" · "Cloud" for a cloud provider or gateway
//
// Configured OpenAI API rows and ChatGPT subscription rows keep separate
// groups/sections when present; a subscription does not imply an API billing
// row. The subtext disambiguates them; nothing here merges or dedupes rows.
// ---------------------------------------------------------------------------

/** Brand name for the native Claude group/section. */
const CLAUDE_BRAND = 'Claude';

/** Subtext used for any API-key-authenticated row. */
const API_SUBTEXT = 'API';

/** Fallback subtext for a subscription row whose plan string isn't known yet. */
const SUBSCRIPTION_SUBTEXT = 'Subscription';

/** Brand overrides keyed by `provider_type` — rows whose stored name is not the
 *  brand we want to show (both OpenAI rows display as "OpenAI"). */
const PROVIDER_BRANDS: Readonly<Record<string, string>> = {
	// The built-in "Claude API" row (the saved Anthropic key, run natively).
	anthropic: 'Claude',
	chatgpt: 'OpenAI',
	openai: 'OpenAI',
	grok: 'Grok',
	xai: 'Grok',
	kimi: 'Kimi',
	minimax: 'MiniMax',
	opencode: 'OpenCode',
	google: 'Google Gemini',
	antigravity: 'Antigravity',
	fal: 'fal.ai'
};

/** A provider's two-part display label. */
export interface ProviderDisplay {
	/** Brand name (the primary label). */
	name: string;
	/** Auth-kind subtext, or `null` when nothing is known to show. */
	subtext: string | null;
}

/** The subset of a provider row the naming rules actually read. */
export interface ProviderDisplayInput {
	name?: string | null;
	provider_type?: string | null;
	auth_kind?: ProviderAuthKind | null;
	plan_type?: string | null;
}

/**
 * Brand name + auth-kind subtext for a provider row.
 *
 * `auth_kind` is authoritative when present (the backend derives it from the
 * row's `auth_mode`, so a `custom` row carrying Codex auth is classified
 * correctly); callers with only a `provider_type` to hand get the same answer
 * for every non-`custom` row.
 */
export function getProviderDisplay(entry: ProviderDisplayInput): ProviderDisplay {
	const type = entry.provider_type ?? '';
	const name = PROVIDER_BRANDS[type] || entry.name || type || 'Provider';
	const kind: ProviderAuthKind =
		entry.auth_kind ?? (type === 'chatgpt' || type === 'grok' ? 'subscription' : 'api');
	if (kind === 'subscription') {
		const plan = entry.plan_type?.trim();
		const uppercasePlan = type === 'anthropic' || type === 'openai' || type === 'chatgpt';
		return { name, subtext: plan ? (uppercasePlan ? plan.toUpperCase() : plan) : SUBSCRIPTION_SUBTEXT };
	}
	return { name, subtext: API_SUBTEXT };
}

/**
 * Brand name + subtext for the native Claude group/section.
 *
 * `planType` is the subscription tier ("max" / "pro"); `authKind: 'api'` is a
 * cloud provider or gateway ("Cloud"), never the saved Anthropic key, which is
 * its own "Claude · API" provider row. With neither known the group
 * degrades to a bare "Claude" rather than inventing a subtext — the app has no
 * store carrying the Claude plan today (see the PR notes).
 */
export function getClaudeDisplay(opts?: {
	planType?: string | null;
	authKind?: ProviderAuthKind | null;
}): ProviderDisplay {
	if (opts?.authKind === 'api') return { name: CLAUDE_BRAND, subtext: 'Cloud' };
	const plan = opts?.planType?.trim();
	return { name: CLAUDE_BRAND, subtext: plan ? plan.toUpperCase() : null };
}

/** One-line `"Brand · subtext"` rendering — for titles/aria labels. */
export function formatProviderDisplay(display: ProviderDisplay): string {
	return display.subtext ? `${display.name} · ${display.subtext}` : display.name;
}

// ---------------------------------------------------------------------------
// Helpers — unchanged signatures, rewired to read live registry.
// ---------------------------------------------------------------------------

/**
 * Resolve a stored model string to its canonical form.
 *
 * - `null | undefined | ''` → `''` (inherit / unset)
 * - Legacy full model ID → shorthand alias
 * - A trailing legacy `[1m]` suffix → stripped (retired mechanism)
 * - Any other string → returned as-is (custom models pass through)
 */
export function normalizeModel(value: string | null | undefined): string {
	if (!value) return INHERIT_VALUE;
	// The server's map is authoritative once hydrated: an id a subscription
	// CLI lists by name is absent from it and means itself.
	const mapped = _registry.legacyMap[value];
	if (mapped !== undefined) {
		if (mapped === 'haiku' && _registry.effortModelAliases.haiku !== STATIC_EFFORT_MODEL_ALIASES.haiku) return value;
		return mapped;
	}
	return value.endsWith(LEGACY_1M_SUFFIX)
		? value.slice(0, -LEGACY_1M_SUFFIX.length)
		: value;
}

/** True when `value` maps to one of the selectable presets. */
export function isPresetModel(value: string | null | undefined): boolean {
	const base = normalizeModel(value);
	return _registry.models.some((m) => m.value === base);
}

/** Metadata for a native Claude alias or an explicit, supported version pin. */
export function getNativeModel(value: string | null | undefined): ModelOption | undefined {
	const base = normalizeModel(value);
	const version = base.startsWith('claude-') ? base.replace(/-\d{8}$/, '') : base;
	return _registry.models.find((m) => m.value === base)
		?? _registry.hiddenModels.find((m) => m.value === base)
		?? STATIC_MODELS.find((m) => m.value === base)
		?? STATIC_VERSIONED_MODELS.find((m) => m.value === version);
}

/** Native window for a Claude alias or version pin; null for unknown models.
 * First-party aliases are 1M; cloud Haiku and Haiku 4.5 pins stay at 200K.
 */
export function getClaudeContextWindow(value: string | null | undefined): number | null {
	return getNativeModel(value)?.context_window ?? null;
}

/**
 * `provider_type` values that identify an OpenAI/Codex row — the only gateway
 * kinds whose GPT-5 and GPT-6 models expose the fast-output service tier.
 * `chatgpt` is the Codex subscription row, `openai` the API-key one.
 */
const OPENAI_PROVIDER_TYPES: readonly string[] = ['chatgpt', 'openai'];

/** GPT-5 and versioned GPT-6 models, including the named ChatGPT variants. */
const FAST_PROVIDER_MODEL_RE = /^(?:gpt-5|gpt-6(?:\.\d+)*(?:-(?:astra|sol|luna|terra))?$)/i;

/**
 * True when `value` names a model that supports "fast mode" — the higher-priced
 * service tier that trades prompt-cache continuity for lower latency.
 *
 * Two shapes qualify:
 *  - a native Claude preset in the `opus` family;
 *  - a `prov:<providerId>:<modelId>` composite whose model id starts with
 *    `gpt-5` or matches the GPT-6 family, AND whose provider row is an OpenAI/Codex kind.
 *    When the row isn't in the hydrated registry (pre-hydration, or a row that was
 *    disabled after the pick was stored) the id match alone decides, so the
 *    toggle doesn't blink out while `/models` is still in flight.
 *
 * Everything else — haiku/sonnet/fable, bare custom ids, unset — is false.
 */
export function isFastModeCapable(value: string | null): boolean {
	if (!value) return false;
	const composite = decodeProviderModel(value);
	if (composite) {
		if (!FAST_PROVIDER_MODEL_RE.test(composite.modelId)) return false;
		const provider = _registry.providers.find((p) => p.id === composite.providerId);
		if (!provider) return true;
		return OPENAI_PROVIDER_TYPES.includes(provider.provider_type);
	}
	const base = normalizeModel(value);
	if (!base) return false;
	return getNativeModel(base)?.family === 'opus';
}

/**
 * True when `value` is a `prov:<providerId>:<modelId>` pick whose route offers
 * OpenAI's Ultrafast tier. The registry decides per model (`ultrafast: true`):
 * a ChatGPT plan only when its own Codex catalog lists the tier, an API-key
 * row only for the documented models. Unknown rows, native Claude and every
 * other provider are false, so the composer keeps its plain Fast toggle.
 */
export function isUltrafastCapable(value: string | null): boolean {
	const composite = decodeProviderModel(value);
	if (!composite) return false;
	const provider = _registry.providers.find((p) => p.id === composite.providerId);
	return provider?.models.find((m) => m.id === composite.modelId)?.ultrafast === true;
}

/** How `value`'s Ultrafast is paid for: a ChatGPT sign-in's plan allowance, else API pricing. */
export function ultrafastBilling(value: string | null): 'plan' | 'api' {
	const composite = decodeProviderModel(value);
	const provider = composite ? _registry.providers.find((p) => p.id === composite.providerId) : undefined;
	return provider && classifyRow({ provider_type: provider.provider_type, auth_mode: provider.auth_mode ?? null }) === 'chatgpt'
		? 'plan' : 'api';
}

/**
 * Human-readable label for a stored model value.
 * Falls back to the raw value, or `'Default'` when nothing is set.
 *
 * A `prov:<providerId>:<modelId>` composite (the composer's cross-provider
 * override, the profile editor's selection) resolves inside its OWN provider so
 * the pill round-trips the encoded value; otherwise the Claude catalog is
 * checked first, then the hydrated provider registry (for bare non-Anthropic
 * gateway model ids like `openai/gpt-5.6`), before falling back to the raw id.
 */
export function getModelLabel(value: string | null | undefined): string {
	const composite = decodeProviderModel(value);
	if (composite) {
		const provider = _registry.providers.find((p) => p.id === composite.providerId);
		const match = provider?.models.find((m) => m.id === composite.modelId);
		return match?.label ?? composite.modelId;
	}
	const base = normalizeModel(value);
	const match = getNativeModel(base);
	if (match) return match.label;
	for (const provider of _registry.providers) {
		const providerMatch = provider.models.find((m) => m.id === base);
		if (providerMatch) return providerMatch.label;
	}
	return value && value.length > 0 ? value : 'Default';
}

/** Resolved family for a stored model value, or `null` for non-preset values. */
export function getModelFamily(value: string | null | undefined): ModelFamily | null {
	const base = normalizeModel(value);
	return getNativeModel(base)?.family ?? null;
}

/**
 * Robust family inference: try the registry lookup first, then fall back to
 * substring inference on the base model id. The SDK can echo a dated
 * snapshot id (e.g. a future `claude-sonnet-X-YYYYMMDD`) that isn't in
 * `LEGACY_MODEL_MAP` yet — `getModelFamily` would return `null` for that,
 * making a genuine same-family id look like an unclassifiable reroute. This
 * still classifies those ids by checking which family name appears in the
 * lowercased base model string. Returns `null` for truly custom/unknown
 * models (no family substring present).
 */
function inferModelFamily(value: string | null | undefined): ModelFamily | null {
	const registryFamily = getModelFamily(value);
	if (registryFamily) return registryFamily;
	const base = normalizeModel(value).toLowerCase();
	const families: ModelFamily[] = ['haiku', 'sonnet', 'opus', 'fable', 'mythos'];
	return families.find((family) => base.includes(family)) ?? null;
}

/**
 * Curated models offered by a specific enabled gateway provider.
 * Empty when the id is unknown or the registry hasn't hydrated.
 *
 * NOTE: this used to scope the composer's live model-switch list to the
 * session's OWN provider (R7: cross-provider = profile edit + respawn). R7 is
 * SUPERSEDED by PA13 — the composer now offers every provider group and encodes
 * cross-provider picks with `encodeProviderModel`. This accessor survives as a
 * plain per-provider lookup.
 */
export function getProviderModels(providerId: string | null | undefined): readonly ProviderModel[] {
	if (!providerId) return [];
	return _registry.providers.find((p) => p.id === providerId)?.models ?? [];
}

/**
 * Provider-declared context window for a bare model id, across all hydrated
 * providers (optionally scoped to one provider). null when unknown/unhydrated.
 */
export function getProviderContextWindow(
	modelId: string | null | undefined,
	providerId?: string | null
): number | null {
	if (!modelId) return null;
	const providers = providerId
		? _registry.providers.filter((p) => p.id === providerId)
		: _registry.providers;
	for (const p of providers) {
		const m = p.models.find((mm) => mm.id === modelId);
		if (m?.context_window) return m.context_window;
	}
	return null;
}

/**
 * Live-reroute predicate for the composer's model pill.
 *
 * The backend's `model_info.rerouted` (docs/internal/guardrail-contract.md)
 * is the answer whenever it is present: the backend compares the served
 * model with the requested one for every provider (Claude, OpenAI, provider
 * rows), so it flags provider sessions too. Even then a note without both
 * models never flags: there is nothing to show.
 *
 * Without the flag (an older backend, or a note the provider sent no served
 * model for) the old heuristic applies: a "reroute" means the MAIN lane is
 * running a DIFFERENT Claude family than was requested for that turn,
 * compared at FAMILY level (an exact-id check false-flags dated snapshot ids).
 * A non-null `providerId` (a non-Anthropic gateway, whose ids never map to a
 * Claude family) is then NEVER considered rerouted (R1, deterministic guard).
 */
export function isReroute(
	actualModel: string | null | undefined,
	requestedModel: string | null | undefined,
	providerId: string | null | undefined,
	rerouted?: boolean | null
): boolean {
	if (!actualModel || !requestedModel) return false;
	if (typeof rerouted === 'boolean') return rerouted;
	if (providerId) return false;
	const actualFamily = inferModelFamily(actualModel);
	const requestedFamily = inferModelFamily(requestedModel);
	if (actualFamily == null || requestedFamily == null) return false;
	return actualFamily !== requestedFamily;
}

/**
 * CSS badge class for a stored model value. Pairs with the
 * `card-badge--{haiku,sonnet,opus,fable,mythos,inherit,muted}` classes in
 * `card-design-system.css`.
 */
export function getModelBadgeClass(value: string | null | undefined): string {
	if (!value) return 'card-badge--inherit';
	const family = getModelFamily(value);
	return family ? `card-badge--${family}` : 'card-badge--muted';
}

// ---------------------------------------------------------------------------
// Hydration
// ---------------------------------------------------------------------------

interface RegistryModelPayload {
	auto_permission_supported?: boolean;
	value: string;
	label: string;
	/** Null for a model the subscription CLI lists whose family the app does not know. */
	family: ModelFamily | null;
	context_window?: number;
	effort_levels?: string[] | null;
	effort_metadata_version?: number;
	reasoning_capabilities?: ReasoningCapabilities;
	default_effort?: string | null;
	/** Benchmarked app initial pick; absent means keep the provider's omission. */
	initial_effort?: string | null;
}

interface RegistryProviderPayload {
	auto_permission_supported?: boolean;
	id: string;
	capability_generation?: string;
	name: string;
	provider_type: string;
	models: ProviderModel[];
	default_model: string | null;
	auth_kind?: ProviderAuthKind | null;
	plan_type?: string | null;
	auth_mode?: string | null;
	usable?: boolean | null;
	task_ready?: boolean;
	account_ids?: string[];
	/** A ChatGPT row saved before speed tiers were stored: one capability refresh fetches them. */
	speed_tiers_stale?: boolean;
}

interface RegistryClaudePayload {
	auth_kind?: string | null;
	plan_type?: string | null;
	task_ready?: boolean;
	cli_models?: { cli_version?: string | null; captured_at?: string | null } | null;
}

interface RegistryPayload {
	models: RegistryModelPayload[];
	hidden_models?: RegistryModelPayload[];
	default?: string;
	inherit_value?: string;
	legacy_map: Record<string, string>;
	effort_model_aliases?: Record<string, string>;
	providers?: RegistryProviderPayload[];
	claude?: RegistryClaudePayload;
}

function mapPayloadModel(m: RegistryModelPayload): ModelOption {
	return { ...STATIC_MODELS.find(baseline => baseline.value === m.value),
		...(typeof m.auto_permission_supported === 'boolean' ? {auto_permission_supported: m.auto_permission_supported} : {}),
		value: m.value, label: m.label, family: m.family, context_window: m.context_window,
		...(m.effort_metadata_version !== undefined ? { effort_metadata_version: m.effort_metadata_version } : {}),
		...(m.reasoning_capabilities !== undefined ? { reasoning_capabilities: m.reasoning_capabilities } : {}),
		...(m.effort_levels !== undefined ? { effort_levels: m.effort_levels } : {}),
		...(m.default_effort !== undefined ? { default_effort: m.default_effort } : {}) };
}

/**
 * Normalise a provider entry from the payload. `auth_kind`/`plan_type` are
 * additive — an older backend omits them, so default to API-key auth (the
 * pre-existing behaviour for every non-ChatGPT row) rather than leaving the
 * field undefined for consumers.
 */
function mapPayloadProvider(p: RegistryProviderPayload): ProviderEntry {
	return {
		...(typeof p.auto_permission_supported === 'boolean' ? {auto_permission_supported: p.auto_permission_supported} : {}),
		id: p.id,
		name: p.name,
		provider_type: p.provider_type,
		models: (p.models ?? []).map(model => {
			const saved = _registry.providers.find(entry => entry.id === p.id)?.models.find(entry => entry.id === model.id);
			const savedVersion = saved?.effort_metadata_version ?? 0;
			const incomingVersion = model.effort_metadata_version ?? 0;
			// Null/absent levels are unknown; an explicit [] is fresh known evidence.
			return saved && (savedVersion > incomingVersion ||
				(savedVersion === incomingVersion && Array.isArray(saved.effort_levels) && model.effort_levels == null))
				? { ...model, effort_levels: saved.effort_levels, default_effort: saved.default_effort,
					effort_metadata_version: saved.effort_metadata_version, reasoning_capabilities: saved.reasoning_capabilities }
				: model;
		}),
		default_model: p.default_model ?? null,
		auth_kind: p.auth_kind ?? (p.provider_type === 'chatgpt' || p.provider_type === 'grok' ? 'subscription' : 'api'),
		plan_type: p.plan_type ?? null,
		// Additive: an older backend omits both, and the entry then omits them.
		...(p.auth_mode != null ? { auth_mode: p.auth_mode } : {}),
		...(typeof p.usable === 'boolean' ? { usable: p.usable } : {}),
		...(p.task_ready === false ? { task_ready: false } : {}),
		...(p.account_ids?.length ? { account_ids: p.account_ids } : {})
	};
}

/**
 * Normalise the payload's `claude` block. Additive — an older backend omits it
 * entirely, and only the two known auth kinds are accepted (anything else is
 * treated as unknown rather than passed through to the display rules).
 */
function mapPayloadClaude(c: RegistryClaudePayload | undefined): ClaudeAuthInfo {
	const kind = c?.auth_kind;
	return {
		auth_kind: kind === 'api' || kind === 'subscription' ? kind : null,
		plan_type: c?.plan_type ?? null,
		...(c?.task_ready === false ? { task_ready: false } : {}),
		...(c?.cli_models
			? { cli_models: { cli_version: c.cli_models.cli_version ?? null, captured_at: c.cli_models.captured_at ?? null } }
			: {})
	};
}

function warnOnDrift(hydrated: ModelOption[], baseline: readonly ModelOption[]): void {
	const H = new Set(hydrated.map((m) => m.value));
	const B = new Set(baseline.map((m) => m.value));
	const added = [...H].filter((v) => !B.has(v));
	// Missing baseline aliases can be curated off in Settings > Providers > Claude > Models.
	if (added.length) {
		console.warn('[model-registry] static bundle drift vs. backend', { added });
	}
}

/**
 * Fetch the canonical registry from the backend and swap it into the
 * reactive state. On any failure, the static fallback remains in place.
 *
 * Safe to call multiple times — each call issues one fetch and replaces
 * state atomically. Intended to run once from the root layout after auth.
 *
 * Returns true when the swap happened (registry is now hydrated), false on an
 * empty payload or a failed fetch — the caller uses that to decide whether to
 * retry (see `ensureModelRegistryHydrated`).
 */
type CapabilityAttempt = {
	generation?: string;
	inFlight: boolean;
	done: boolean;
	failures: number;
	nextAttemptAt: number;
};
const capabilityAttempts = new Map<string, CapabilityAttempt>();
let latestCapabilityProviders: RegistryProviderPayload[] = [];
const needsCapabilities = (p: RegistryProviderPayload) => p.speed_tiers_stale === true || p.models?.some(m =>
	(m.effort_metadata_version ?? 0) < 1 || m.effort_levels == null);

/** Discovery never blocks initial hydration. Four-provider requests fit the
 * server's concurrency budget and 40s total deadline (including queueing).
 * Transient failures retry on the next hydration after backoff. */
function refreshStaleCapabilities(providers: RegistryProviderPayload[]) {
	const pending: Array<[string, CapabilityAttempt]> = [];
	for (const id of capabilityAttempts.keys()) {
		if (!providers.some(p => p.id === id && needsCapabilities(p))) {
			capabilityAttempts.delete(id);
		}
	}
	for (const provider of providers.filter(needsCapabilities)) {
		let attempt = capabilityAttempts.get(provider.id);
		if (attempt?.inFlight) continue;
		if (attempt && attempt.generation !== provider.capability_generation) {
			attempt = undefined;
		}
		if (attempt?.done || (attempt && Date.now() < attempt.nextAttemptAt)) continue;
		attempt ??= { generation: provider.capability_generation, inFlight: false, done: false, failures: 0, nextAttemptAt: 0 };
		attempt.inFlight = true;
		capabilityAttempts.set(provider.id, attempt);
		pending.push([provider.id, attempt]);
	}
	void (async () => {
		for (let offset = 0; offset < pending.length; offset += 4) {
			const batch = pending.slice(offset, offset + 4);
			const controller = new AbortController();
			const timeout = setTimeout(() => controller.abort(), 45_000);
			let result: { refreshed: string[]; failed: string[]; revisions?: Record<string, string | null>; usable?: string[] | null } | null = null;
			try {
				result = await api.post('/model-providers/refresh-capabilities', {
					provider_ids: batch.map(([id]) => id)
				}, { signal: controller.signal });
			} catch { /* Reconcile any work the server finished before disconnect. */ }
			finally { clearTimeout(timeout); }
			// Every provider still has the revision and the working (or refused)
			// key this catalog came with, so reading it again would answer the same.
			// A worker that predates these fields is read again as before.
			const unchanged = batch.every(([id, attempt]) => attempt.generation != null
				&& result?.revisions?.[id] === attempt.generation
				&& latestCapabilityProviders.find(p => p.id === id)?.usable === result.usable?.includes(id));
			const hydrated = unchanged || await hydrateRegistry(false);
			for (const [id, attempt] of batch) {
				if (capabilityAttempts.get(id) !== attempt) continue;
				attempt.inFlight = false;
				const current = latestCapabilityProviders.find(p => p.id === id);
				if (hydrated && (!current || !needsCapabilities(current))) {
					capabilityAttempts.delete(id);
					continue;
				}
				// Tiers still stale after a refresh (a model added meanwhile): retry under backoff.
				if (hydrated && result?.refreshed?.includes(id) && current?.speed_tiers_stale !== true) {
					attempt.done = true;
					attempt.generation = current?.capability_generation;
					continue;
				}
				// Live sync already reloads settings each minute and on reconnect.
				// Keep the cooldown, not a second poll per provider in hidden tabs.
				attempt.nextAttemptAt = Date.now() + Math.min(60_000 * 2 ** attempt.failures, 600_000);
				attempt.failures++;
			}
		}
	})();
}

export async function hydrateModelRegistry(): Promise<boolean> {
	return hydrateRegistry(true);
}

let registryRequest = 0;

async function hydrateRegistry(refreshCapabilities: boolean): Promise<boolean> {
	const request = ++registryRequest;
	try {
		const payload = await api.get<RegistryPayload>('/models');
		// A boot request can finish after the post-sync refresh. Never let its
		// older (often empty) provider snapshot erase the newly synced catalog.
		if (request !== registryRequest) return false;
		if (!payload || !Array.isArray(payload.models)) {
			console.warn('[model-registry] hydrate returned invalid payload, keeping previous registry');
			return false;
		}
		const models = payload.models.map(mapPayloadModel);
		const hiddenModels = Array.isArray(payload.hidden_models)
			? payload.hidden_models.map(mapPayloadModel)
			: [];
		// Drift-checked against the static Claude bundle only — providers are
		// entirely db-sourced (no static baseline to drift from). Versions a
		// subscription CLI offers are not part of the bundle.
		warnOnDrift(models.filter((m) => !m.value.startsWith('claude-')), STATIC_MODELS);
		const hasExplicitDefault = typeof payload.default === 'string';
		_registry.models = models;
		_registry.hiddenModels = hiddenModels;
		_registry.default = hasExplicitDefault ? payload.default! : STATIC_DEFAULT;
		_registry.serverDefaultSet = hasExplicitDefault;
		_registry.legacyMap = payload.legacy_map ?? { ...STATIC_LEGACY_MAP };
		_registry.effortModelAliases = payload.effort_model_aliases ?? { ...STATIC_EFFORT_MODEL_ALIASES };
		_registry.providers = Array.isArray(payload.providers)
			? payload.providers.map(mapPayloadProvider)
			: [];
		_registry.claude = mapPayloadClaude(payload.claude);
		_registry.hydrated = true;
		latestCapabilityProviders = payload.providers ?? [];
		if (refreshCapabilities) refreshStaleCapabilities(payload.providers ?? []);
		return true;
	} catch (e) {
		console.error('[model-registry] hydrate failed, keeping static fallback', e);
		return false;
	}
}

/** Backoff schedule for the background hydration retry chain. */
const HYDRATE_RETRY_DELAYS_MS = [2000, 5000, 15000, 30000];

/** At most one background retry chain may be in flight at a time. */
let _retryChainActive = false;

function sleep(ms: number): Promise<void> {
	return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Hydrate the registry, and keep trying in the background if the first attempt
 * fails.
 *
 * The boot hydrate is a single GET issued from the root layout. A page that
 * boots during a deploy/server-restart window loses that one shot, and the app
 * would then sit on the static Claude-only fallback forever (no provider
 * models, stale defaults) until the user manually reloaded. This retries on a
 * [2s, 5s, 15s, 30s] backoff, and the WebSocket `onConnected` hook in
 * `active-session.ts` re-kicks it on every (re)connect — a live socket means
 * the backend is reachable again, so a boot-time failure heals itself.
 *
 * Resolves as soon as the immediate attempt settles; the retry chain is
 * fire-and-forget so callers (e.g. the layout's boot `Promise.all`) are never
 * blocked on it. A call made while an immediate attempt is in flight joins it
 * (the socket's connect during a slow boot read must not supersede that read
 * with a second one), and only one background chain ever exists. Deliberate
 * refreshes (Settings, live sync) call `hydrateModelRegistry` and stay fresh.
 */
let _immediateAttempt: Promise<boolean> | null = null;

export async function ensureModelRegistryHydrated(): Promise<void> {
	if (_registry.hydrated) return;
	_registryUnavailable = false;
	const attempt = _immediateAttempt ??= hydrateModelRegistry().finally(() => { _immediateAttempt = null; });
	if (await attempt) return;
	// Another concurrent caller may have won the race while we were in flight.
	if (_registry.hydrated) return;
	if (_retryChainActive) return;

	_retryChainActive = true;
	void (async () => {
		try {
			for (const delay of HYDRATE_RETRY_DELAYS_MS) {
				await sleep(delay);
				if (_registry.hydrated) return;
				if (await hydrateModelRegistry()) return;
			}
			console.warn('[model-registry] hydration retries exhausted, keeping static fallback');
			_registryUnavailable = true;
		} finally {
			_retryChainActive = false;
		}
	})();
}
