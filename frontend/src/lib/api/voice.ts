/**
 * Voice-mode API client (wave VW2).
 *
 * Two groups of endpoints live here:
 *
 * 1. **Shipped in VW1** — `GET/PUT /settings/voice`, `GET /voice/providers` and
 *    `POST /voice/sessions`. These are always available.
 * 2. **Owned by VW3 (the sideband bridge)** — `/voice/sessions/{id}/secret`,
 *    `/call`, `/hangup` and `/state`. VW2 is built against the pinned contract
 *    but must not break while VW3 is unmerged, so every one of those calls is
 *    wrapped in {@link optional}: a 404/405 (route not registered yet) resolves
 *    to `null` with a console warning instead of throwing. Real errors from a
 *    route that DOES exist still surface.
 *
 * The settings reader is memoised at module scope on purpose. Settings sections
 * remount on every tab switch and the new-chat Voice pill is evaluated on every
 * empty-state render — a per-mount fetch would both hammer the endpoint and
 * risk snapping a half-typed field back to the server value (the preference
 * store typing-race documented for the git-actions section). Resource changes
 * and account boundaries invalidate that cache; mounted editors refresh safely.
 */

import { ASTRA_CONTROL_MODEL } from '$lib/constants/voice-engines';
import { apiBase, withAuth } from './runtime';
import { api, type ApiError } from './client';
import { invalidateSttCapability } from '$lib/services/sttStream';
import { resourceSync } from '$lib/services/resource-sync';
import { sessionOwnerBoundary, sessionOwnerEpoch } from '$lib/stores/session-owner';

// ============================================================================
// Types
// ============================================================================

/** Labels for current and already-pinned legacy calls, not model choices. */
const voiceModelLabels: Record<string, string> = {
 [ASTRA_CONTROL_MODEL]: 'GPT 6.3 Astra',
 'gpt-live-1': 'GPT Live 1',
 'gpt-live-1.1': 'GPT-Live-1.1',
 'gpt-live-1.2': 'GPT-Live-1.2',
 'grok-voice-latest': 'Grok Voice',
 'grok-voice-supergrok': 'Grok voice (SuperGrok subscription)',
 'gpt-live-1-codex': 'GPT-Live-1.1 · ChatGPT subscription',
 'gpt-live-1.2-codex': 'GPT-Live-1.2 · ChatGPT subscription',
 'gpt-realtime-2.1': 'GPT Realtime 2.1',
 'gpt-realtime-2.1-mini': 'GPT Realtime 2.1 Mini',
 'gpt-realtime-2': 'GPT Realtime 2',
 'gpt-realtime': 'GPT Realtime (legacy)',
 'fal-ai/personaplex/realtime': 'PersonaPlex',
};
export { usesDelegation, usesAudioStream } from '$lib/constants/voice-engines';
export const voiceModelLabel = (model: string): string => voiceModelLabels[model] ?? model;

/** `voice_max_call_minutes` of 0 means a call has no length limit. */
export const NO_CALL_LIMIT = 0;

/**
 * A typed max call length as whole minutes to save. Only an exact 0 means no
 * limit; a positive fraction rounds to at least 1 so it never becomes unlimited.
 * Negative entries are not valid: callers reject them before saving.
 */
export const maxCallMinutesFromInput = (n: number): number => (n > 0 ? Math.max(1, Math.round(n)) : NO_CALL_LIMIT);

/** The max call length as people read it: "No limit" for 0, otherwise "90 min". */
export const formatMaxCallMinutes = (minutes: number): string =>
	minutes === NO_CALL_LIMIT ? 'No limit' : `${minutes} min`;

export interface VoiceOptions {
 instructions?: string;
 transcription_model?: string;
 max_output_tokens?: number | 'inf';
 turn_detection?: 'server_vad' | 'semantic_vad';
 eagerness?: 'auto' | 'low' | 'medium' | 'high';
 threshold?: number;
 prefix_padding_ms?: number;
 silence_duration_ms?: number;
 idle_timeout_ms?: number | null;
 noise_reduction?: 'near_field' | 'far_field' | 'off';
 /** GPT Live: microphone level (dBFS) below which streamed input is sent as silence. */
 mic_threshold_db?: number;
 /** Read-only compatibility for already-pinned legacy calls. Not voice settings. */
 delegation_type?: 'client' | 'responses';
 delegation_model?: string;
 delegation_effort?: string;
 delegation_instructions?: string;
}
export interface VoiceSessionConfig { model: string; voice: string; provider_id: string | null; options?: VoiceOptions }
export function getVoiceSessionConfig(id: string): Promise<VoiceSessionConfig> {
	return api.get<VoiceSessionConfig>(`/voice/sessions/${encodeURIComponent(id)}/config`);
}

export interface VoiceModelDetails {
	model: string;
	/** Display name of the selected engine. Absent on older servers. */
	label?: string;
	/** Whether the selected engine can run on this system. Absent (treat as available) on older servers. */
	available?: boolean;
	/** Sanitized, user-safe explanation when `available` is false. Never a traceback. */
	unavailable_reason?: string | null;
	voices: { id: string; label: string }[];
	transport: 'stream' | 'webrtc';
	runtime_settings: { label: string; value: string }[];
	transcription_models?: string[];
	prompts: { label: string; text: string; key?: 'instructions' | 'delegation_instructions'; default_text?: string }[];
	prompt_note: string;
	preview_note: string;
}

/** An engine Settings may offer now; `funding` is the provider kind that pays for it. */
export interface VoiceEngine {
	id: string;
	label: string;
	funding?: 'openai' | 'xai' | 'chatgpt' | 'grok' | string;
}

export interface VoiceSettings {
	/** Engines to offer, in order. Absent on older servers. */
	voice_engines?: VoiceEngine[];
	/** Absent only when talking to an older server. Never guess its voice list. */
	model_details?: VoiceModelDetails;
	voice_input_models?: Array<{ id: string; name: string; provider: string }>;
	voice_options?: VoiceOptions;
	voice_mode_enabled: boolean;
	voice_model: string;
	voice_voice: string;
	voice_provider_id: string | null;
	/** Longest call in minutes; 0 means no limit (the call lasts while you are connected). */
	voice_max_call_minutes: number;
	voice_input_model?: string;
	voice_input_mode?: 'auto' | 'toggle';
	voice_input_silence_seconds?: number;
	/** May the voice agent manage automations, hooks, agents, MCP servers and connectors directly? */
	voice_app_tools_enabled: boolean;
}

/** Partial update. An explicit `null` provider clears the pinned provider. */
export interface VoiceSettingsUpdate {
	voice_options?: VoiceOptions;
	voice_options_model?: string;
	voice_mode_enabled?: boolean;
	voice_model?: string;
	voice_voice?: string;
	voice_provider_id?: string | null;
	/** Whole minutes; 0 means no limit. */
	voice_max_call_minutes?: number;
	voice_input_model?: string;
	voice_input_mode?: 'auto' | 'toggle';
	voice_input_silence_seconds?: number;
	voice_app_tools_enabled?: boolean;
}

export interface VoiceExecutionContext {
	model?: string | null;
	effort?: string | null;
	permission_mode?: string | null;
	context_window?: number | null;
	fast?: boolean | null;
}

export function updateVoiceContext(sessionId: string, context: VoiceExecutionContext): Promise<VoiceExecutionContext> {
	return api.patch(`/voice/sessions/${sessionId}/context`, context);
}

export interface VoiceSessionCreated {
	session_id: string;
	client_secret: string;
	expires_at: number | null;
	model: string;
	options?: VoiceOptions;
}

/** Re-mint for an existing voice session (VW3 contract). */
export interface VoiceSecret {
	client_secret: string;
	expires_at: number | null;
	model: string;
	options?: VoiceOptions;
}

/** Server-side call state (VW3 contract; usage + cost added in VW5). */
export interface VoiceCallState {
	active: boolean;
	connected: boolean;
	started_at: number | null;
	model: string | null;
	/** Realtime token counters for the whole call (survives a reconnect). */
	usage: Record<string, number>;
	/** List-price estimate for `usage`, or null for an unpriced model. */
	estimated_cost_usd: number | null;
	/** Worker agents currently running for this session. */
	active_tasks: number;
}

// ============================================================================
// VW3-contract helper
// ============================================================================

function isApiError(e: unknown): e is ApiError {
	return typeof e === 'object' && e !== null && 'status' in e;
}

/**
 * Run a call against a VW3-owned route, tolerating "not built yet".
 *
 * A 404/405 means the bridge router isn't registered on this build — warn and
 * resolve `null` so the call surface degrades instead of erroring. Anything
 * else is a real failure and is rethrown.
 */
async function optional<T>(what: string, run: () => Promise<T>): Promise<T | null> {
	try {
		return await run();
	} catch (e) {
		if (isApiError(e) && (e.status === 404 || e.status === 405)) {
			console.warn(`[voice] ${what}: backend route not available yet (VW3) — skipping.`);
			return null;
		}
		throw e;
	}
}

// ============================================================================
// Settings (VW1)
// ============================================================================

let settingsCache: Promise<VoiceSettings> | null = null;
let settingsRevision = 0;

function invalidateVoiceSettings() {
	settingsRevision++;
	settingsCache = null;
}

// Drops a cache only (no request), so a hidden tab still sees the change.
resourceSync.subscribe(['settings'], invalidateVoiceSettings, { whileHidden: true });
sessionOwnerBoundary.subscribe(invalidateVoiceSettings);

const EXPIRED_SETTINGS_REQUEST = 'ExpiredVoiceSettingsRequest';

function expiredSettingsRequest(): Error {
	const error = new Error('Voice settings request expired. Reload the current settings.');
	error.name = EXPIRED_SETTINGS_REQUEST;
	return error;
}

/**
 * Read voice settings until a settings change or account boundary invalidates them.
 *
 * @param force Re-fetch and replace the cache (used after a PUT).
 */
export function loadVoiceSettings(force = false): Promise<VoiceSettings> {
	if (force) invalidateVoiceSettings();
	if (!settingsCache) {
		const revision = settingsRevision, owner = sessionOwnerEpoch();
		settingsCache = api.get<VoiceSettings>('/settings/voice').then(value => {
			if (owner !== sessionOwnerEpoch() || revision !== settingsRevision) throw expiredSettingsRequest();
			return value;
		}).catch((e) => {
			// Never poison the cache with a rejected promise — the next caller
			// should retry, but an old read must not discard a newer request.
			if (owner === sessionOwnerEpoch() && revision === settingsRevision) settingsCache = null;
			throw e;
		});
	}
	return settingsCache;
}

/** Partial update; the response is the full settled settings object. */
export async function saveVoiceSettings(patch: VoiceSettingsUpdate): Promise<VoiceSettings> {
	invalidateVoiceSettings();
	const revision = settingsRevision, owner = sessionOwnerEpoch();
	const updated = await api.put<VoiceSettings>('/settings/voice', patch);
	if (owner !== sessionOwnerEpoch()) throw expiredSettingsRequest();
	if ('voice_input_model' in patch) invalidateSttCapability();
	// A peer may have committed while this write's response was in flight.
	// Its invalidation can also trigger a GET before our PUT commits; discard
	// that precommit read rather than treating it as the settled write result.
	if (revision !== settingsRevision) return loadVoiceSettings(true);
	settingsCache = Promise.resolve(updated);
	return updated;
}

/**
 * Is voice mode enabled? Cached; never throws (a failed read reads as "off" so
 * the new-chat surface simply doesn't grow a Voice pill).
 */
export async function isVoiceEnabled(): Promise<boolean> {
	for (let attempt = 0; ; attempt++) {
		try {
			return (await loadVoiceSettings()).voice_mode_enabled;
		} catch (e) {
			// An expired read is not a failure: sign-in finishing or a settings
			// change replaced it while it was in flight, which is routine during
			// page load. Callers ask once on mount, so answering "off" here hid
			// the call button for the whole visit. Read the current value instead.
			if (e instanceof Error && e.name === EXPIRED_SETTINGS_REQUEST && attempt < 3) continue;
			console.warn('[voice] could not read voice settings:', e);
			return false;
		}
	}
}

// ============================================================================
// Providers + session creation (VW1)
// ============================================================================

/**
 * Fetch a short spoken sample for `voice` (VM21 settings preview).
 *
 * Returns the raw audio as a Blob — the ApiClient only speaks JSON, so this
 * goes through fetch directly (same cookie auth, same error shape).
 */
export async function previewVoice(voice: string, signal?: AbortSignal, model = 'gpt-live-1', providerId?: string): Promise<Blob> {
	const response = await fetch(`${apiBase()}/voice/preview`, withAuth({
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ voice, model, provider_id: providerId }),
		signal,
	}));
	if (!response.ok) {
		let detail = `Voice preview failed (HTTP ${response.status})`;
		try {
			const body = await response.json();
			if (body?.detail) detail = body.detail;
		} catch {
			/* non-JSON error body — keep the generic message */
		}
		throw { detail, status: response.status } as ApiError;
	}
	return response.blob();
}

/** Only local_windows controls visibility. Always check available again on press. */
export function getVoiceComputerControl(signal: AbortSignal) {
	return api.get<{ available: boolean; reason: string; local_windows?: boolean }>('/voice/computer-control', { signal, cache: 'no-store' });
}

/** Bind a new call to a permitted conversation using the current voice settings; never alter its text context. */
export function prepareConversationCall(sessionId: string, computerControl = false): Promise<VoiceSessionCreated> {
	return api.post<VoiceSessionCreated>(`/voice/sessions/${encodeURIComponent(sessionId)}/attach`,
		computerControl ? { computer_control: true } : {});
}

// ============================================================================
// Call lifecycle (VW3 contract — graceful while unmerged)
// ============================================================================

/**
 * Re-mint a client secret for an existing voice session. `newCall` marks a call
 * the user is starting, which binds the current voice settings; reconnects of a
 * running call leave it unset and keep the call's engine and voice.
 */
export function mintVoiceSecret(sessionId: string, opts: { newCall?: boolean } = {}): Promise<VoiceSecret | null> {
	return optional('mint secret', () =>
		opts.newCall
			? api.post<VoiceSecret>(`/voice/sessions/${sessionId}/secret`, { new_call: true })
			: api.post<VoiceSecret>(`/voice/sessions/${sessionId}/secret`)
	);
}

/** Hand the backend the OpenAI `call_id` so it can attach its sideband. */
export function attachVoiceCall(sessionId: string, callId: string, computerControl = false): Promise<{ ok: boolean } | null> {
	return optional('attach call', () =>
		api.post<{ ok: boolean }>(`/voice/sessions/${sessionId}/call`, {
			call_id: callId, ...(computerControl && { computer_control: true })
		})
	);
}

/**
 * Tell the backend the call ended. `reason` is a short label (the End button,
 * a dropped connection...) that only reaches the server log. `callIds` are the
 * calls this page attached: the server ends the session's call only if it is one.
 */
export function hangupVoiceCall(sessionId: string, reason?: string, callIds: string[] = []): Promise<{ ok: boolean } | null> {
	return optional('hangup', () =>
		api.post<{ ok: boolean }>(`/voice/sessions/${sessionId}/hangup`,
			reason || callIds.length ? { ...(reason && { reason }), ...(callIds.length && { call_ids: callIds }) } : undefined)
	);
}

/** Server-side view of the call (unused by the happy path; handy for recovery). */
export function getVoiceCallState(sessionId: string): Promise<VoiceCallState | null> {
	return optional('call state', () =>
		api.get<VoiceCallState>(`/voice/sessions/${sessionId}/state`)
	);
}
