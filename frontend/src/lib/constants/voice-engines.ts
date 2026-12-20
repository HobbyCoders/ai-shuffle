/** Opt-in engine funded by a connected ChatGPT subscription login (never an API key). */
export const CODEX_VOICE_MODEL = 'gpt-live-1-codex';
/** GPT-Live-1.2 on the same ChatGPT subscription login. */
export const CODEX_12_VOICE_MODEL = 'gpt-live-1.2-codex';
/** Either ChatGPT subscription voice engine: same login, voices and controls. */
export const isCodexVoiceModel = (model: string | null | undefined): boolean =>
 model === CODEX_VOICE_MODEL || model === CODEX_12_VOICE_MODEL;
/** API successor of GPT Live 1; Settings offers it only when the OpenAI key can use it. */
export const LIVE_11_VOICE_MODEL = 'gpt-live-1.1';
/** Next API version, checked separately per key; it adds ten voices. */
export const LIVE_12_VOICE_MODEL = 'gpt-live-1.2';
/** GPT Live on an OpenAI API key: same socket and options. */
export const isLiveApiModel = (model: string | null | undefined): boolean =>
 model === 'gpt-live-1' || model === LIVE_11_VOICE_MODEL || model === LIVE_12_VOICE_MODEL;
/** Grok voice funded by a connected SuperGrok subscription login (never an xAI API key). */
export const SUPERGROK_VOICE_MODEL = 'grok-voice-supergrok';
/** Direct speech and screen input for an explicit PC control call, not a voice setting. */
export const ASTRA_CONTROL_MODEL = 'gpt-6.3-astra';
/** Transport capabilities, independent of saved settings and provider credentials. */
export const usesDelegation = (model: string | null | undefined, options?: { delegation_type?: string }): boolean =>
 isCodexVoiceModel(model) || model === 'grok-voice-latest' || model === 'grok-voice-supergrok' || (isLiveApiModel(model) && options?.delegation_type !== 'responses');
/**
 * Engines whose call may offer live camera or screen video. The server still
 * decides per call with its `video` status; older engines never send one.
 */
export const supportsLiveVideo = (model: string | null | undefined): boolean =>
 model === LIVE_12_VOICE_MODEL || model === CODEX_12_VOICE_MODEL;
export const usesAudioStream =(model: string | null | undefined): boolean =>
 model === ASTRA_CONTROL_MODEL || isCodexVoiceModel(model) || isLiveApiModel(model) || model === 'grok-voice-latest' || model === 'grok-voice-supergrok' || model === 'fal-ai/personaplex/realtime';
