/**
 * Providers Store — unified model-source state for Settings > Providers.
 *
 * Owns the state the Providers collection reads:
 *
 *   1. The `/settings/integrations` credentials: the Anthropic API key and the
 *      fal.ai media key with its on/off flag. (Claude sign-in is the stock
 *      CLI's own; see `claude-cli-login.svelte.ts` and `$lib/api/claude-cli`.)
 *   2. The Claude Code mode summary (`/settings/claude-auth`): subscription,
 *      API key or off.
 *   3. The `model_providers` registry: load / save / enable / delete / fetch.
 *      `refreshProviders()` funnels EVERY mutation through
 *      `hydrateModelRegistry()` so the model pickers never go stale.
 *   4. The usage snapshot (`/usage/limits`) Settings > Usage and the facts read.
 *
 * Follows the existing store convention (see `github.svelte.ts`): a single
 * `$state` object + the `createSubscribers` subscribe shim, exposed as an object
 * with a `get current()` getter, `subscribe`, and action methods. Components read
 * the store directly — no prop drill.
 */

import { untrack } from 'svelte';
import { apiBase, withAuth } from '$lib/api/runtime';
import { auth } from './auth.svelte';
import { createSubscribers } from './store-utils';
import { hydrateModelRegistry } from '$lib/constants/models.svelte';
import { api, getErrorMessage, getUsageLimits, type UsageLimitsSnapshot } from '$lib/api/client';
import {
	listModelProviders,
	createModelProvider,
	activateModelProvider,
	updateModelProvider,
	deleteModelProvider,
	fetchProviderModels as apiFetchProviderModels,
	rowCatalogIdentity,
	type ModelProvider,
	type ModelProviderCreate,
	type FetchModelsResult
} from '$lib/api/model-providers';
import {
	addClaudeKey,
	renameClaudeKey,
	activateClaudeKey,
	deleteClaudeKey,
	renameClaudeSubscription,
	activateClaudeSubscription,
	deleteClaudeSubscription,
	type ClaudeAccounts,
	clearClaudeCloud as apiClearClaudeCloud,
	getClaudeAuth,
	saveClaudeCloud as apiSaveClaudeCloud,
	setClaudeAuthMode,
	type ClaudeAuthMode,
	type ClaudeAuthSummary,
	type ClaudeCloudConfig,
	type ClaudeCloudMethodId
} from '$lib/api/claude-auth';

// ============================================================================
// Types
// ============================================================================

interface ProvidersState {
	/** The first registry, integration and Claude reads have all settled. */
	initialSnapshotReady: boolean;
	/** A shared full-snapshot read is active (open, resource event or Retry). */
	refreshing: boolean;
	// ----- model_providers registry -----
	providers: ModelProvider[];
	providersLoading: boolean;
	providersError: string;
	/** The worker refused the registry read (owner-only; an unapproved device). */
	providersForbidden: boolean;
	/** Id whose enabled flag is being saved, or null. */
	togglingProviderId: string | null;
	claudeAccountBusy: string | null;

	// ----- Integrations (from /settings/integrations) -----
	/** True when an Anthropic API key is stored. */
	anthropicKeySet: boolean;
	falKeySet: boolean;
	/** Masked fal.ai media key, '' when none is set. */
	falKeyMasked: string;
	/** fal.ai on/off. Unset on the worker means on. */
	falEnabled: boolean;
	/** Masked form of the stored key, or null when none is set. */
	anthropicKeyMasked: string | null;
	/** Which auth method Claude Code runs with: 'account', 'cloud' or 'off'. */
	claudeCodeAuthMethod: 'account' | 'cloud' | 'off' | null;
	/** Non-null when the integrations load failed unexpectedly. */
	integrationsError: string | null;
	/** True once `/settings/integrations` answered. */
	integrationsLoaded: boolean;

	// ----- Claude Code mode (from /settings/claude-auth) -----
	claude: ClaudeAuthSummary | null;
	claudeError: string | null;
	/** The worker refused the read (an unapproved device). */
	claudeForbidden: boolean;

	// ----- Usage snapshot (from /usage/limits) -----
	usage: UsageLimitsSnapshot | null;
}

// ============================================================================
// Initial State
// ============================================================================

const initialState: ProvidersState = {
	initialSnapshotReady: false,
	refreshing: false,
	providers: [],
	providersLoading: false,
	providersError: '',
	providersForbidden: false,
	togglingProviderId: null,
	claudeAccountBusy: null,

	anthropicKeySet: false,
	falKeySet: false,
	falKeyMasked: '',
	falEnabled: true,
	anthropicKeyMasked: null,
	claudeCodeAuthMethod: null,
	integrationsError: null,
	integrationsLoaded: false,

	claude: null,
	claudeError: null,
	claudeForbidden: false,

	usage: null
};

// ============================================================================
// Reactive State
// ============================================================================

let _state = $state<ProvidersState>({ ...initialState });

/**
 * One-shot guard so `ensureLoaded()` fetches once per session. Reset by
 * `clear()`. Not `$state` — a plain module-scope latch, never rendered.
 */
let _initialLoadStarted = false;
// Retry/open callers join the flight; data changes require a newer snapshot.
let _refreshInFlight: Promise<void> | null = null;
let _refreshInvalidated = false;
/**
 * One model-list fetch per provider at a time, outliving the Models tab that
 * started it (#1649). Tagged with the credentials it ran under (binding and,
 * for a Google sign-in row, the sign-in): a fetch for credentials since
 * replaced is never joined.
 */
const _modelFetches = new Map<string, { identity: string | null; promise: Promise<FetchModelsResult> }>();

/** The row's current credential identity, read without subscribing a caller's effect. */
function catalogIdentityOf(id: string): string | null {
	return untrack(() => rowCatalogIdentity(_state.providers?.find((p) => p.id === id)));
}

const { subscribe, update: _update, notifySubscribers: _notifySubscribers } =
	createSubscribers<ProvidersState>(
		() => _state,
		(v) => {
			_state = v;
		}
	);

// A stalled read must not hold the first snapshot (or a retry) indefinitely.
// Race the complete read, including JSON parsing; late answers cannot publish
// over a retry after this deadline has rejected.
async function boundedProviderRead<T>(read: Promise<T>, label: string): Promise<T> {
	let timer: ReturnType<typeof setTimeout> | undefined;
	try {
		return await Promise.race([
			read,
			new Promise<never>((_, reject) => {
				timer = setTimeout(() => reject(new Error(`${label} did not respond. Retry providers.`)), 10_000);
			})
		]);
	} finally {
		if (timer !== undefined) clearTimeout(timer);
	}
}

/**
 * The server's reason for a refused raw fetch (its `detail`, or the
 * `detail.message` of saved-account routes), else "`action` (status)".
 */
async function refusal(res: Response, action: string): Promise<Error> {
	const body = await res.json().catch(() => null);
	const detail = body && typeof body === 'object' ? (body as { detail?: unknown }).detail : null;
	const message =
		typeof detail === 'string' ? detail
		: detail && typeof detail === 'object' && typeof (detail as { message?: unknown }).message === 'string'
			? (detail as { message: string }).message
			: '';
	return new Error(message.trim() || `${action} (${res.status})`);
}

// ============================================================================
// Exported Store
// ============================================================================

export const providers = {
	get current() {
		return _state;
	},

	subscribe,

	// ------------------------------------------------------------------------
	// Loading
	// ------------------------------------------------------------------------

	/** Load providers and integrations once per session. */
	async ensureLoaded() {
		if (_initialLoadStarted) return;
		_initialLoadStarted = true;
		await Promise.all([providers.loadProviders(), providers.loadIntegrations()]);
	},

	/**
	 * Refetch everything on every open, silently: each loader raises its loading
	 * flag only while its data is still empty, so rendered rows never flicker.
	 */
	refreshAll(): Promise<void> {
		if (_refreshInFlight) return _refreshInFlight;
		_initialLoadStarted = true;
		_update((s) => ({ ...s, refreshing: true }));
		const flight: Promise<void> = Promise.resolve().then(async () => {
			do {
				_refreshInvalidated = false;
				await Promise.all([
					providers.loadProviders(true),
					providers.loadIntegrations(),
					providers.loadClaude()
				]);
				// All invalidations received during this read share one trailing read.
				// A further mutation during that read can dirty the next pass again.
			} while (_refreshInFlight === flight && _refreshInvalidated);
			// Do not publish a cold list until the last invalidation has been read.
			// A clear() during this read must not complete a newer snapshot.
			if (_refreshInFlight === flight) _update((s) => ({ ...s, initialSnapshotReady: true }));
		}).finally(() => {
			if (_refreshInFlight === flight) {
				_refreshInFlight = null;
				_update((s) => ({ ...s, refreshing: false }));
			}
		});
		_refreshInFlight = flight;
		return flight;
	},

	/**
	 * A settings mutation is not a duplicate Retry: the current reads may predate
	 * it. Own the trailing queue here and return void so ResourceSync does not
	 * await this flight and queue the same invalidations a second time.
	 */
	invalidate() {
		if (_refreshInFlight) _refreshInvalidated = true;
		else void providers.refreshAll();
	},

	async loadProviders(silent = false) {
		const showLoading = !silent || _state.providers.length === 0;
		// Retain unknown/error state through Retry; only a successful read clears it.
		if (showLoading) _update((s) => ({ ...s, providersLoading: true }));
		try {
			const res = await boundedProviderRead(listModelProviders(), 'Provider registry');
			_update((s) => ({ ...s, providers: res.providers ?? [], providersError: '', providersForbidden: false }));
		} catch (e) {
			const forbidden = (e as { status?: unknown } | null)?.status === 403;
			_update((s) => ({ ...s, providersError: getErrorMessage(e, 'Failed to load providers'), providersForbidden: forbidden }));
		} finally {
			if (showLoading) _update((s) => ({ ...s, providersLoading: false }));
		}
	},

	// ------------------------------------------------------------------------
	// Integrations: Anthropic API key and fal.ai media key
	// ------------------------------------------------------------------------

	/**
	 * Load the key status from the shared `/settings/integrations` payload.
	 * Never throws — a failed load surfaces via `integrationsError`.
	 */
	async loadIntegrations() {
		try {
			const data = await boundedProviderRead(
				fetch(`${apiBase()}/settings/integrations`, withAuth({})).then((res) => {
					if (!res.ok) throw new Error(`Could not read integrations (HTTP ${res.status})`);
					return res.json();
				}),
				'Integrations'
			);
			_update((s) => ({
				...s,
				anthropicKeySet: !!data.anthropic_api_key_set,
				falKeySet: !!data.fal_api_key_set,
				falKeyMasked: data.fal_api_key_masked ?? '',
				// Older workers do not report the flag: the key is then always on.
				falEnabled: data.fal_enabled !== false,
				anthropicKeyMasked: data.anthropic_api_key_masked ?? null,
				// A worker not yet updated may report the removed 'api_key'
				// mode, which ran Claude Code on the account (subscription).
				claudeCodeAuthMethod:
					data.claude_code_auth_method === 'cloud' || data.claude_code_auth_method === 'off'
						? data.claude_code_auth_method
						: 'account',
				integrationsError: null,
				integrationsLoaded: true
			}));
		} catch (e) {
			_update((s) => ({ ...s, integrationsError: getErrorMessage(e, 'Failed to load integrations') }));
		}
	},

	/**
	 * Store an Anthropic API key, then reload the integration status (callers
	 * re-read the Claude summary). The key is the "Claude API" provider; saving
	 * it never changes the Claude mode. Throws with the server's message.
	 */
	async setAnthropicKey(key: string) {
		const trimmed = key.trim();
		if (!trimmed) return;
		let res: Response;
		try {
			res = await fetch(`${apiBase()}/settings/integrations/anthropic`, withAuth({
				method: 'POST',
				headers: { 'content-type': 'application/json' },
				body: JSON.stringify({ api_key: trimmed })
			}));
		} catch (e) {
			throw new Error(e instanceof Error ? e.message : 'Network error');
		}
		if (!res.ok) {
			const body = await res.json().catch(() => ({}));
			throw new Error(body.detail ?? `Save failed (${res.status})`);
		}
		await providers.loadIntegrations();
	},

	/** Remove the stored Anthropic key, then reload status. Throws on failure. */
	async clearAnthropicKey() {
		let res: Response;
		try {
			res = await fetch(`${apiBase()}/settings/integrations/anthropic`, withAuth({ method: 'DELETE' }));
		} catch (e) {
			throw new Error(e instanceof Error ? e.message : 'Network error');
		}
		if (!res.ok) throw await refusal(res, 'Remove failed');
		await providers.loadIntegrations();
	},

	/**
	 * Save the fal.ai media key (it also reads the balance). Returns whether fal
	 * verified it. Throws with the server's message.
	 */
	async setFalKey(key: string): Promise<{ valid: boolean; masked: string }> {
		const trimmed = key.trim();
		let res: Response;
		try {
			res = await fetch(`${apiBase()}/settings/integrations/fal-ai`, withAuth({
				method: 'POST',
				headers: { 'content-type': 'application/json' },
				body: JSON.stringify({ api_key: trimmed })
			}));
		} catch (e) {
			throw new Error(e instanceof Error ? e.message : 'Network error');
		}
		const data = await res.json().catch(() => ({}));
		if (!res.ok) throw new Error(data.detail ?? `Save failed (${res.status})`);
		await providers.loadIntegrations();
		return { valid: !!data.valid, masked: data.masked_key ?? '' };
	},

	/** Remove the fal.ai media key. Throws on failure. */
	async clearFalKey() {
		let res: Response;
		try {
			res = await fetch(`${apiBase()}/settings/integrations/fal-ai`, withAuth({ method: 'DELETE' }));
		} catch (e) {
			throw new Error(e instanceof Error ? e.message : 'Network error');
		}
		if (!res.ok) throw await refusal(res, 'Remove failed');
		await providers.loadIntegrations();
	},

	/** Turn fal.ai on or off without touching its key. Optimistic; throws on failure. */
	async setFalEnabled(enabled: boolean) {
		const previous = _state.falEnabled;
		_update((s) => ({ ...s, falEnabled: enabled }));
		try {
			const res = await api.put<{ fal_enabled?: boolean; fal_api_key_set?: boolean }>(
				'/settings/integrations/fal-ai/enabled',
				{ enabled }
			);
			_update((s) => ({
				...s,
				falEnabled: typeof res?.fal_enabled === 'boolean' ? res.fal_enabled : enabled,
				falKeySet: typeof res?.fal_api_key_set === 'boolean' ? res.fal_api_key_set : s.falKeySet
			}));
		} catch (e) {
			_update((s) => ({ ...s, falEnabled: previous }));
			throw e;
		}
	},

	// ------------------------------------------------------------------------
	// Claude Code mode
	// ------------------------------------------------------------------------

	/** Read the mode, the CLI account, the key's last four and the gate. Never throws. */
	async loadClaude(refresh = false) {
		try {
			const claude = await boundedProviderRead(getClaudeAuth(refresh), 'Claude account status');
			_update((s) => ({ ...s, claude, claudeError: null, claudeForbidden: false }));
			return true;
		} catch (e) {
			const forbidden = (e as { status?: unknown } | null)?.status === 403;
			_update((s) => ({
				...s,
				claudeForbidden: forbidden,
				claudeError: forbidden ? null : getErrorMessage(e, 'Could not read the Claude Code mode')
			}));
			return false;
		}
	},

	/** Account mutations keep the selected key separate from the Claude Code mode. */
	async refreshClaudeAccounts(accounts: ClaudeAccounts) {
		_update((s) => ({ ...s, claude: s.claude ? { ...s.claude, accounts } : null }));
		// A selected key or sign-in can be the only ready provider: the composer's gate reads auth.
		auth.checkAuth().catch(() => {});
		await Promise.all([providers.loadClaude(), providers.loadIntegrations(), hydrateModelRegistry()]);
	},

	async addAnthropicAccount(key: string, label?: string) {
		const result = await addClaudeKey(key.trim(), label?.trim() || undefined);
		await providers.refreshClaudeAccounts(result.accounts);
		return result.account_id;
	},

	async renameAnthropicAccount(id: string, label: string) {
		const result = await renameClaudeKey(id, label.trim());
		await providers.refreshClaudeAccounts(result.accounts);
	},

	async activateAnthropicAccount(id: string) {
		if (_state.claudeAccountBusy) return;
		_update((s) => ({ ...s, claudeAccountBusy: id }));
		try {
			const result = await activateClaudeKey(id);
			await providers.refreshClaudeAccounts(result.accounts);
		} finally {
			_update((s) => ({ ...s, claudeAccountBusy: null }));
		}
	},

	/**
	 * Turn the Claude API off: no saved key stays selected, every saved key is
	 * kept, and the pickers drop Claude · API models. "Use" or the switch on a
	 * saved key turns it back on. Throws.
	 */
	async deactivateAnthropicAccount(id: string) {
		if (_state.claudeAccountBusy) return;
		_update((s) => ({ ...s, claudeAccountBusy: id }));
		try {
			await providers.clearAnthropicKey();
			auth.checkAuth().catch(() => {});
			await Promise.all([providers.loadClaude(), hydrateModelRegistry()]);
		} finally {
			_update((s) => ({ ...s, claudeAccountBusy: null }));
		}
	},

	async deleteAnthropicAccount(id: string) {
		const result = await deleteClaudeKey(id);
		await providers.refreshClaudeAccounts(result.accounts);
	},

	/** A fresh saved-accounts list (polling a pending sign-in): no reload. */
	setClaudeAccounts(accounts: ClaudeAccounts) {
		_update((s) => ({ ...s, claude: s.claude ? { ...s.claude, accounts } : null }));
	},

	async renameClaudeSubscriptionAccount(id: string, label: string) {
		const result = await renameClaudeSubscription(id, label.trim());
		await providers.refreshClaudeAccounts(result.accounts);
	},

	/** Make a saved CLI sign-in the one Claude Code uses; the mode is unchanged. */
	async activateClaudeSubscriptionAccount(id: string) {
		if (_state.claudeAccountBusy) return;
		_update((s) => ({ ...s, claudeAccountBusy: id }));
		try {
			const result = await activateClaudeSubscription(id);
			await providers.refreshClaudeAccounts(result.accounts);
		} finally {
			_update((s) => ({ ...s, claudeAccountBusy: null }));
		}
	},

	/** Forget a saved sign-in (a saved folder is signed out and removed). */
	async deleteClaudeSubscriptionAccount(id: string) {
		const result = await deleteClaudeSubscription(id);
		await providers.refreshClaudeAccounts(result.accounts);
	},

	/**
	 * Store the mode (owner only): subscription, API key, or off. The model
	 * registry is re-read so the pickers add or drop Claude. Throws.
	 */
	async setClaudeMode(mode: ClaudeAuthMode, acknowledgeWarning = false) {
		const claude = await setClaudeAuthMode(mode, acknowledgeWarning);
		_update((s) => ({ ...s, claude }));
		auth.checkAuth().catch(() => {});
		await Promise.all([hydrateModelRegistry(), providers.loadIntegrations()]);
	},

	/**
	 * Save the cloud provider or gateway (owner only; the warning was
	 * acknowledged in the form). `activate` also switches Claude to it, and
	 * then the pickers are re-read like a mode change. Throws.
	 */
	async saveClaudeCloud(
		method: ClaudeCloudMethodId,
		values: Record<string, string>,
		activate = false
	): Promise<ClaudeCloudConfig> {
		const { auth: claude, ...config } = await apiSaveClaudeCloud(method, values, { activate });
		_update((s) => ({ ...s, claude }));
		if (activate) {
			auth.checkAuth().catch(() => {});
			await Promise.all([hydrateModelRegistry(), providers.loadIntegrations()]);
		}
		return config;
	},

	/** Delete the cloud method and its secrets. The mode stays as it is. Throws. */
	async clearClaudeCloud() {
		const { auth: claude } = await apiClearClaudeCloud();
		_update((s) => ({ ...s, claude }));
		await hydrateModelRegistry();
	},

	// ------------------------------------------------------------------------
	// model_providers registry
	// ------------------------------------------------------------------------

	/**
	 * Refresh the provider list and the hydrated model registry together.
	 * EVERY provider mutation funnels through here so the pickers stay fresh.
	 */
	async refreshProviders() {
		await Promise.all([providers.loadProviders(), hydrateModelRegistry()]);
	},

	/**
	 * Create (no `editingProviderId`) or update a provider, then refresh.
	 * Throws on failure — the caller owns its error surface.
	 */
	async saveProvider(body: ModelProviderCreate, editingProviderId?: string | null) {
		if (editingProviderId) {
			await updateModelProvider(editingProviderId, body);
		} else {
			await createModelProvider(body);
		}
		await providers.refreshProviders();
	},

	/** Select an account idempotently, then refetch siblings. Off never selects a replacement. */
	async setProviderEnabled(id: string, enabled: boolean) {
		if (_state.togglingProviderId) return;
		_update((s) => ({ ...s, togglingProviderId: id, providersError: '' }));
		try {
			if (enabled) await activateModelProvider(id);
			else await updateModelProvider(id, { enabled: false });
			await providers.refreshProviders();
		} finally {
			_update((s) => ({ ...s, togglingProviderId: null }));
		}
	},

	/**
	 * Create a custom gateway: its own provider in Settings and its own group in
	 * the model picker. `api_dialect` is the wire format its endpoint speaks.
	 * Throws on failure.
	 */
	async createGateway(body: {
		name: string;
		base_url: string;
		api_dialect: 'anthropic' | 'openai';
		auth_token?: string | null;
	}): Promise<ModelProvider> {
		const token = body.auth_token?.trim();
		const row = await createModelProvider({
			name: body.name.trim(),
			provider_type: 'custom',
			base_url: body.base_url.trim(),
			api_dialect: body.api_dialect,
			...(token ? { auth_token: token } : {})
		});
		await providers.refreshProviders();
		return row;
	},

	/** Delete one provider row. Throws on failure, so the caller stays put and says why. */
	async deleteProvider(id: string) {
		await deleteModelProvider(id);
		_modelFetches.delete(id);
		await providers.refreshProviders();
	},

	/**
	 * Fetch the provider's live catalog and share a bounded discovery snapshot.
	 * Curation is unchanged; throws only when discovery itself fails.
	 */
	fetchProviderModels(id: string, options: { fresh?: boolean } = {}): Promise<FetchModelsResult> {
		// A second caller (the tab reopened mid-fetch) joins the running fetch,
		// unless the credentials changed since it started or it asks for a fresh one.
		const identity = catalogIdentityOf(id);
		const running = _modelFetches.get(id);
		if (running && !options.fresh && running.identity === identity) return running.promise;
		const entry = {
			identity,
			promise: apiFetchProviderModels(id).finally(() => {
				if (_modelFetches.get(id) === entry) _modelFetches.delete(id);
			})
		};
		_modelFetches.set(id, entry);
		return entry.promise;
	},

	/** Whether a model-list fetch for this provider's current credentials is still running. */
	modelFetchRunning(id: string): boolean {
		const running = _modelFetches.get(id);
		return !!running && running.identity === catalogIdentityOf(id);
	},

	// ------------------------------------------------------------------------
	// Usage snapshot
	// ------------------------------------------------------------------------

	/** Subscription windows, credits and balances; the reading, or null. Never throws. */
	async loadUsage(refresh = false): Promise<UsageLimitsSnapshot | null> {
		try {
			return await providers.readUsage(refresh);
		} catch {
			// Optional detail: Settings > Usage says "Not reported yet".
			return null;
		}
	},

	/** As loadUsage, but throws on failure, for a Refresh the user clicked and must hear about. */
	async readUsage(refresh = false): Promise<UsageLimitsSnapshot> {
		const usage = await getUsageLimits(refresh);
		_update((s) => ({ ...s, usage }));
		return usage;
	},

	/** Reset the whole store (test/teardown helper). */
	clear() {
		_refreshInFlight = null;
		_modelFetches.clear();
		_refreshInvalidated = false;
		_state = { ...initialState };
		_initialLoadStarted = false;
		_notifySubscribers();
	}
};
