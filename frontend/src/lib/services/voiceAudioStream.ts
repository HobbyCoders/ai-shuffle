import { wsUrl } from '$lib/api/runtime';
import { randomUUID } from '$lib/utils/id';
import type { UploadReference } from '$lib/api/rewind';
import { createVoiceOutput } from './voiceVolume';
import { MAX_VIDEO_FRAME_BYTES } from './voiceVideo';

/** The attachments of text typed into a call; the server validates them. */
export interface VoiceTextUploads {
 paths?: string[];
 references?: UploadReference[];
}

/** Live video into a call (GPT-Live 1.2): what the server says about it. */
export type VoiceVideoState = 'available' | 'unavailable' | 'sharing' | 'stopped' | 'error';
export type VoiceVideoSource = 'camera' | 'screen';
export interface VoiceVideoStatus {
 state: VoiceVideoState;
 source?: VoiceVideoSource;
 /** `native`: the model's own video input. Anything else is not offered. */
 mode?: 'native' | 'assisted';
 /** Server text, already reduced to one short plain line. */
 message?: string;
}
/**
 * The video half of ONE audio socket. A status and its link always come from
 * the same socket, so a frame can never reach a later socket or call.
 */
export interface VoiceVideoLink {
 start(source: VoiceVideoSource): boolean;
 stop(): boolean;
 /** True while a frame may go out now (open socket, upload not backed up). */
 canSendFrame(): boolean;
 /** One plain-base64 JPEG; `busy` drops it (backpressure or too large), `closed` ends sharing. */
 frame(base64Jpeg: string): 'sent' | 'busy' | 'closed';
 /** Called on the audio clock (about every 80 ms, once a second while muted), which hidden pages do not throttle. */
 onClock(listener: () => void): () => void;
}
/** Largest JPEG the server accepts (200 KiB), as base64 text. */
export const MAX_VIDEO_FRAME_BASE64 = 4 * Math.ceil(MAX_VIDEO_FRAME_BYTES / 3);
/** A frame goes out only while less than this is waiting to be sent, so video never delays speech. */
export const VIDEO_SEND_BUFFER = 32 * 1024;
const VIDEO_STATES: readonly string[] = ['available', 'unavailable', 'sharing', 'stopped', 'error'];

/** One short plain line from server text: no control characters, at most 200 characters. */
function safeLine(text: string): string | undefined {
 // eslint-disable-next-line no-control-regex
 const line = text.replace(/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069]+/g, ' ').replace(/\s+/g, ' ').trim();
 return line ? (line.length > 200 ? line.slice(0, 199) + '…' : line) : undefined;
}

/** A server `video` message, or null when it is not one this page understands. */
export function parseVideoStatus(message: unknown): VoiceVideoStatus | null {
 if (!message || typeof message !== 'object') return null;
 const m = message as Record<string, unknown>;
 if (m.type !== 'video' || typeof m.state !== 'string' || !VIDEO_STATES.includes(m.state)) return null;
 const status: VoiceVideoStatus = { state: m.state as VoiceVideoState };
 if (m.source === 'camera' || m.source === 'screen') status.source = m.source;
 if (m.mode === 'native' || m.mode === 'assisted') status.mode = m.mode;
 const text = typeof m.message === 'string' ? safeLine(m.message) : undefined;
 if (text) status.message = text;
 return status;
}

export interface VoiceAudioStream {
 close(): Promise<void>;
 muteOutput(muted: boolean): void;
 muteInput(muted: boolean): void;
 setPcAudio(enabled: boolean): boolean;
 sendText(text: string, uploads?: VoiceTextUploads): Promise<boolean>;
}
interface Handlers {
 pcAudio?(enabled: boolean): void;
 pcAudioTask?(task: string | null): void;
 caption(id: string, role: 'user' | 'assistant', delta: string): void;
 speaking(active: boolean): void;
 closed(message: string | null, reason: VoiceStreamEndReason): void;
 /** The server is restoring (true) or has restored (false) its provider connection. */
 reconnecting?(active: boolean): void;
 /** The microphone stopped (false) or started again (true) reaching the call (#1824). */
 micHealth?(ok: boolean): void;
 /** A fresh microphone stream, when the current track ended or went silent. */
 reacquireMic?(refreshSignal?: AbortSignal): Promise<MediaStream>;
 /**
  * The caller's level (0–1) for every captured frame, and whether it is loud
  * enough to pass the microphone gate (with a short hangover). Measured on the
  * PCM this call sends, so the meter moves exactly when the provider hears.
  */
 level?(level: number, hearing: boolean): void;
 /** A `video` status from the server (sent after `ready`), with this socket's video link. */
 video?(status: VoiceVideoStatus, link: VoiceVideoLink): void;
}
/**
 * Why the stream ended without the client asking it to (#1671). The labels are
 * logged and sent with the hangup, so they must stay free of call content.
 */
export type VoiceStreamEndReason =
 | 'provider-closed'
 | 'provider-error'
 | 'server-closed'
 | 'connection-dropped'
 /** The server ended the call because it heard nothing from this page (#741); recoverable. */
 | 'client-inactive'
 | 'invalid-response';
/**
 * The audio socket's close code when the server ends a call whose page sent
 * nothing for two minutes (app/core/voice_stream.py BROWSER_SILENT_CLOSE_CODE).
 * Unlike a plain 1000 it is not a hangup: the page may reopen the call.
 */
export const CLIENT_INACTIVE_CLOSE_CODE = 4100;
/** Unsent microphone audio (bytes) beyond which new frames are dropped. 4 s at 24 kHz. */
export const MAX_UPLOAD_BUFFER = 192000;
/** Default microphone gate (dBFS); matches the server's `mic_threshold_db` default. */
export const DEFAULT_MIC_THRESHOLD_DB = -42;
/**
 * Microphone watchdog (#1824): an unmuted call whose microphone audio has not
 * been captured, or has not reached the server, for this long says so and
 * tries to recover instead of showing a healthy call that hears nothing.
 */
export const MIC_SILENT_MS = 4000;
/** How often the browser's call figures are sent to the server's health log. */
export const CLIENT_STATS_MS = 5000;
/**
 * The server pushes health every 2 s. Nothing from it for this long on a socket
 * that still looks open means the connection is dead (a network that dropped
 * without a close): the call reopens it instead of waiting minutes for TCP.
 */
export const SERVER_SILENT_MS = 20000;
/** After a stall, freeze or network change the server gets this long to be heard from again. */
const SERVER_RESUME_GRACE_MS = 5000;
const WATCH_MS = 1000;
/** A watchdog tick this late means the main thread stalled; its readings are stale. */
const STALL_SKIP_MS = 500;
/** Minimum spacing between attempts to get a fresh microphone track. */
const MIC_RETRY_MS = 10000;
const GATE_BLOCK = 240; // 10 ms at 24 kHz
const GATE_PREROLL_BLOCKS = 2; // keep 20 ms before the first loud block (soft consonant onsets)
const GATE_HANGOVER = 14400; // keep 600 ms after the last loud block (word endings, short pauses)
import workletUrl from './voicePcm.worklet.js?url&no-inline';
import playbackWorkletUrl from './voicePlayback.worklet.js?url&no-inline';

/** Meter range: a frame at or below the floor reads 0, at or above the ceiling 1. */
export const LEVEL_FLOOR_DB = -60;
export const LEVEL_CEIL_DB = -12;

/**
 * One captured frame's meter height (0–1), from its whole-frame RMS. Pure, so
 * the scale can be tested without a browser. Whether the caller is heard is
 * the gate's decision (`InputGate.passed`), never this number.
 */
export function micLevel(pcm: Int16Array): number {
 let sum = 0;
 for (let i = 0; i < pcm.length; i++) sum += pcm[i] * pcm[i];
 const rms = pcm.length ? Math.sqrt(sum / pcm.length) : 0;
 if (rms <= 0) return 0;
 const db = 20 * Math.log10(rms / 32768);
 return Math.max(0, Math.min(1, (db - LEVEL_FLOOR_DB) / (LEVEL_CEIL_DB - LEVEL_FLOOR_DB)));
}

/** Why the microphone is not reaching the call, or null when it is. */
export type MicProblem = 'track-ended' | 'audio-suspended' | 'no-capture' | 'not-reaching-server';

/** The watchdog's reading; pure so the rules can be tested without a browser. */
export function micProblem(s: {
 now: number; graceUntil: number; trackEnded: boolean; contextState: string;
 lastCaptureAt: number; serverMicAgeMs: number | null; serverHealthAt: number;
}): MicProblem | null {
 if (s.now < s.graceUntil) return null;
 if (s.trackEnded) return 'track-ended';
 if (s.contextState !== 'running') return 'audio-suspended';
 if (s.now - s.lastCaptureAt >= MIC_SILENT_MS) return 'no-capture';
 // Only a fresh server reading counts; an older server sends none.
 if (s.serverMicAgeMs !== null && s.now - s.serverHealthAt < 2 * MIC_SILENT_MS && s.serverMicAgeMs >= MIC_SILENT_MS) return 'not-reaching-server';
 return null;
}

/**
 * Microphone gate for streamed calls. GPT Live has no VAD or noise settings,
 * so breaths and room noise used to reach it as speech and start a turn.
 * Blocks quieter than the threshold are sent as silence: the provider still
 * receives continuous audio, and nothing is delayed. Returns the same array
 * when nothing was gated.
 */
export interface InputGate {
 (pcm: Int16Array): Int16Array;
 /**
  * Whether the last frame let any block through: a loud block, its pre-roll,
  * or the hangover after one. The call's "Hearing you…" reads this, so it is
  * on exactly when the provider receives the caller's audio.
  */
 readonly passed: boolean;
}

export function createInputGate(thresholdDb = DEFAULT_MIC_THRESHOLD_DB): InputGate {
 const threshold = 32768 * 10 ** (thresholdDb / 20);
 let hold = 0; // samples still open after earlier loud audio
 let passed = false;
 const gate = (pcm: Int16Array): Int16Array => {
  const blocks = Math.ceil(pcm.length / GATE_BLOCK);
  const open = new Array<boolean>(blocks).fill(false);
  for (let b = 0; b < blocks; b++) {
   const start = b * GATE_BLOCK, end = Math.min(pcm.length, start + GATE_BLOCK);
   let sum = 0;
   for (let i = start; i < end; i++) sum += pcm[i] * pcm[i];
   if (Math.sqrt(sum / (end - start)) >= threshold) {
    for (let p = Math.max(0, b - GATE_PREROLL_BLOCKS); p <= b; p++) open[p] = true;
    hold = GATE_HANGOVER;
   } else if (hold > 0) {
    open[b] = true;
    hold = Math.max(0, hold - (end - start));
   }
  }
  passed = open.some(Boolean);
  if (open.every(Boolean)) return pcm;
  const gated = new Int16Array(pcm.length);
  open.forEach((on, b) => { if (on) gated.set(pcm.subarray(b * GATE_BLOCK, (b + 1) * GATE_BLOCK), b * GATE_BLOCK); });
  return gated;
 };
 return Object.defineProperty(gate, 'passed', { get: () => passed }) as InputGate;
}

/**
 * One bidirectional PCM stream; the server owns provider auth and delegation.
 * `resume` reopens a dropped call: the server replaces the session's leftover
 * audio connection instead of refusing a second one.
 */
export async function openVoiceAudioStream(sessionId: string, mic: MediaStream, handlers: Handlers, signal: AbortSignal, micThresholdDb = DEFAULT_MIC_THRESHOLD_DB, resume = false, computerControl = false): Promise<VoiceAudioStream> {
 const context = new AudioContext();
 const output = createVoiceOutput(context);
 let socket: WebSocket | null = null;
 let worklet: AudioWorkletNode | null = null;
 let player: AudioWorkletNode | null = null;
 let source: MediaStreamAudioSourceNode | null = null;
 let stopped = false;
 const refreshAbort = new AbortController();
 // Counted per stall so the console names it once, not per dropped frame.
 let droppedUpload = 0;
 let error: string | null = null;
 let endReason: VoiceStreamEndReason | null = null;
 const fail = (reason: VoiceStreamEndReason, message: string) => { endReason ??= reason; error ??= message; };
 let micMuted = false, micGeneration = 0;
 // Call health (#1824): what the browser captured, sent and played.
 const stats = { captured: 0, sent: 0, upload_dropped: 0, received: 0, underruns: 0, playback_dropped_ms: 0, depth_ms: 0, max_depth_ms: 0, target_ms: 0, max_lead_ms: 0, stall_ms: 0, mic_recoveries: 0, device_changes: 0 };
 let lastCaptureAt = performance.now(), graceUntil = lastCaptureAt + MIC_SILENT_MS;
 let serverMicAgeMs: number | null = null, serverHealthAt = 0;
 let reconnecting = false, micOk = true, micRetryAt = 0, lastTick = performance.now();
 let watchTimer: ReturnType<typeof setInterval> | null = null, statsTimer: ReturnType<typeof setInterval> | null = null;
 let refreshMic: (() => void) | null = null;
 // Page lifecycle (#741): sent with the call figures, and at once on each
 // change, so the server's log tells a hidden/frozen page from an offline one.
 const lifecycle = { last_event: 'start', freezes: 0, offlines: 0, hidden_ms: 0 };
 let lastEventAt = performance.now(), hiddenSince: number | null = null;
 let serverHeardAt = performance.now(), serverGraceUntil = 0, lastStatsAt = 0;
 let sendStats: ((event?: string) => void) | null = null;
 const pageEvent = (name: string) => {
  if (stopped) return;
  const now = performance.now();
  lifecycle.last_event = name; lastEventAt = now;
  if (name === 'freeze') lifecycle.freezes++;
  if (name === 'offline') lifecycle.offlines++;
  const hidden = document.visibilityState === 'hidden';
  if (hidden && hiddenSince === null) hiddenSince = now;
  if (!hidden && hiddenSince !== null) { lifecycle.hidden_ms += now - hiddenSince; hiddenSince = null; }
  // A thawed page or a returning network gives the server time to be heard.
  if (name !== 'freeze' && name !== 'offline' && name !== 'hidden') serverGraceUntil = now + SERVER_RESUME_GRACE_MS;
  sendStats?.(name);
 };
 const onVisibility = () => pageEvent(document.visibilityState === 'visible' ? 'visible' : 'hidden');
 const onFreeze = () => pageEvent('freeze');
 const onResumed = () => pageEvent('resume');
 const onOnline = () => pageEvent('online');
 const onOffline = () => pageEvent('offline');
 const onDeviceChange = () => { stats.device_changes++; refreshMic?.(); };
 // Unlock / BFCache restoration must revive the existing audio graph, not
 // replace the document or socket. Ignore stale watchdog readings until fresh
 // microphone frames and server health have had a chance to arrive.
 const onPageResume = () => {
  if (stopped || document.visibilityState !== 'visible') return;
  const now = performance.now();
  lastTick = now;
  graceUntil = now + MIC_SILENT_MS;
  if (context.state === 'suspended') void context.resume().catch(() => {});
 };
 // Video frames share the socket with speech. A queued frame must not make the
 // microphone look backed up, so its bytes are allowed on top of the audio limit.
 let videoActive = false, videoAllowance = 0;
 const clockListeners = new Set<() => void>();
 const pendingText = new Map<string, { resolve: (sent: boolean) => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
 let pcAudioTask: string | null = null;
 let pcAudioTimer: ReturnType<typeof setTimeout> | undefined;
 const settlePending = () => {
  clearTimeout(pcAudioTimer);
  for (const pending of pendingText.values()) { clearTimeout(pending.timer); pending.resolve(false); }
  pendingText.clear();
 };
 const close = async () => {
  if (stopped) return;
  stopped = true;
  clockListeners.clear(); videoActive = false;
  refreshAbort.abort();
  settlePending();
  if (watchTimer) clearInterval(watchTimer);
  if (statsTimer) clearInterval(statsTimer);
  navigator.mediaDevices?.removeEventListener?.('devicechange', onDeviceChange);
  window.removeEventListener('voiceaudiochange', onDeviceChange);
  document.removeEventListener('visibilitychange', onPageResume);
  window.removeEventListener('pageshow', onPageResume);
  document.removeEventListener('visibilitychange', onVisibility);
  document.removeEventListener('freeze', onFreeze);
  document.removeEventListener('resume', onResumed);
  window.removeEventListener('online', onOnline);
  window.removeEventListener('offline', onOffline);
  signal.removeEventListener('abort', abort);
  socket?.close(); worklet?.disconnect(); player?.disconnect(); source?.disconnect();
  output.close();
  if (context.state !== 'closed') await context.close();
 };
 const abort = () => { void close(); };
 signal.addEventListener('abort', abort, { once: true });
 if (signal.aborted) { await close(); throw new Error('Voice connection cancelled.'); }
 try {
  await context.resume();
  await Promise.all([context.audioWorklet.addModule(workletUrl), context.audioWorklet.addModule(playbackWorkletUrl)]);
  if (stopped) throw new Error('Voice connection cancelled.');
  // Speech plays on the audio thread through a jitter buffer, so a busy main
  // thread or a late frame no longer cuts the voice in and out (#1824).
  player = new AudioWorkletNode(context, 'voice-playback', { numberOfInputs: 0, numberOfOutputs: 1, outputChannelCount: [1] });
  player.connect(output.input);
  player.port.onmessage = event => {
   const message = event.data;
   if (stopped || !message) return;
   if (message.type === 'speaking') {
    try { handlers.speaking(!!message.active); } catch (handlerError) { console.warn('[voice] ignoring a failed voice event handler:', handlerError); }
   } else if (message.type === 'stats') {
    stats.underruns = message.underruns; stats.playback_dropped_ms = message.droppedMs;
    stats.depth_ms = message.depthMs; stats.max_depth_ms = Math.max(stats.max_depth_ms, message.maxDepthMs); stats.target_ms = message.targetMs;
    // How far a reply arrived ahead of real time: a burst the player keeps (#731).
    stats.max_lead_ms = Math.max(stats.max_lead_ms, message.maxLeadMs ?? 0);
   }
  };
  pcAudioTask = null;
  socket = new WebSocket(wsUrl(`/api/v1/voice/sessions/${encodeURIComponent(sessionId)}/audio`, computerControl ? { computer_control: '1' } : { resume: resume ? '1' : null }));
  socket.binaryType = 'arraybuffer';
  const ws = socket;
  let ready = false;
  const videoOpen = () => ready && !stopped && ws.readyState === WebSocket.OPEN;
  const sendVideo = (message: object): boolean => {
   if (!videoOpen()) return false;
   try { ws.send(JSON.stringify(message)); return true; } catch { return false; }
  };
  const videoLink: VoiceVideoLink = {
   start: source => { const sent = sendVideo({ type: 'video.start', source }); if (sent) videoActive = true; return sent; },
   stop: () => { videoActive = false; return sendVideo({ type: 'video.stop' }); },
   canSendFrame: () => videoOpen() && videoActive && ws.bufferedAmount <= VIDEO_SEND_BUFFER,
   frame: data => {
    if (!videoOpen()) return 'closed';
    if (!videoActive || !data || data.length > MAX_VIDEO_FRAME_BASE64 || ws.bufferedAmount > VIDEO_SEND_BUFFER) return 'busy';
    if (!sendVideo({ type: 'video.frame', data })) return 'closed';
    videoAllowance = data.length + 64;
    return 'sent';
   },
   onClock: listener => {
    if (stopped) return () => {};
    clockListeners.add(listener);
    return () => { clockListeners.delete(listener); };
   },
  };
  await new Promise<void>((resolve, reject) => {
   const timer = setTimeout(() => reject(new Error('The voice provider did not connect in time.')), 110000);
   const cancel = () => { clearTimeout(timer); reject(new Error('Voice connection cancelled.')); };
   signal.addEventListener('abort', cancel, { once: true });
   const settle = () => { clearTimeout(timer); signal.removeEventListener('abort', cancel); };
   ws.onmessage = event => {
    if (stopped) return;
    serverHeardAt = performance.now();
    if (event.data instanceof ArrayBuffer) {
     if (!ready || event.data.byteLength % 2) return;
     // Handed to the audio thread as is: no per-sample work on this thread.
     stats.received++;
     player?.port.postMessage({ type: 'pcm', pcm: event.data }, [event.data]);
     return;
    }
    let message: ReturnType<typeof JSON.parse>;
    try { message = JSON.parse(event.data); }
    catch { fail('invalid-response', 'Invalid voice response.'); ws.close(); return; }
    // A failing UI handler is a client bug, not a bad server message: it must
    // never end the call (#1671).
    try {
     if (message.type === 'ready') { ready = true; settle(); resolve(); }
     else if (message.type === 'health') {
      serverMicAgeMs = typeof message.mic_age_ms === 'number' ? message.mic_age_ms : null;
      serverHealthAt = performance.now();
     }
     else if (message.type === 'pc_audio_task' && !computerControl) {
      clearTimeout(pcAudioTimer);
      pcAudioTask = typeof message.task === 'string' ? message.task : null;
      handlers.pcAudioTask?.(pcAudioTask);
     }
     else if (message.type === 'pc_audio' && (computerControl || (pcAudioTask && message.task === pcAudioTask)) && typeof message.enabled === 'boolean') {
      clearTimeout(pcAudioTimer);
      handlers.pcAudio?.(message.enabled);
     }
     else if (message.type === 'text.accepted' || message.type === 'text.rejected') {
      const pending = pendingText.get(message.id);
      if (pending) {
       clearTimeout(pending.timer); pendingText.delete(message.id);
       if (message.type === 'text.accepted') pending.resolve(true);
       else pending.reject(new Error(message.message || 'The voice call could not accept your message.'));
      }
     }
     else if (message.type === 'video') {
      // Only after ready: the link must belong to a call that is up.
      const status = ready ? parseVideoStatus(message) : null;
      if (status) handlers.video?.(status, videoLink);
     }
     else if (message.type === 'clear') player?.port.postMessage({ type: 'clear' });
     else if (message.type === 'caption') handlers.caption(message.id, message.role, message.delta);
     else if (message.type === 'status') {
      reconnecting = message.state === 'reconnecting';
      if (!reconnecting) graceUntil = performance.now() + MIC_SILENT_MS;
      handlers.reconnecting?.(reconnecting);
     }
     else if (message.type === 'ended') { fail('provider-closed', 'The voice provider ended the call.'); }
     else if (message.type === 'error') { fail('provider-error', message.message || 'The voice provider reported an error.'); ws.close(); }
    } catch (handlerError) { console.warn('[voice] ignoring a failed voice event handler:', handlerError); }
   };
   ws.onerror = () => { error ??= 'The voice audio connection failed.'; };
   ws.onclose = event => {
    settle();
    settlePending();
    if (!ready) reject(new Error(error || event.reason || 'The voice provider rejected the connection.'));
    else if (!stopped) {
     // The server's inactivity end is recoverable, unlike its plain hangup (#741).
     if (event.code === CLIENT_INACTIVE_CLOSE_CODE) fail('client-inactive', 'The voice server ended the call after it stopped hearing from this device.');
     else if (event.code !== 1000) fail('connection-dropped', 'The voice connection dropped.');
     else fail('server-closed', 'The voice server ended the call.');
     handlers.closed(error, endReason ?? 'server-closed');
    }
   };
  });
  if (stopped) throw new Error('Voice connection cancelled.');
  source = context.createMediaStreamSource(mic);
  const capture = new AudioWorkletNode(context, 'voice-pcm');
  worklet = capture;
  const silent = context.createGain(); silent.gain.value = 0;
  source.connect(capture); capture.connect(silent); silent.connect(context.destination);
  let gate = createInputGate(micThresholdDb);
  const reportLevel = (level: number, heard: boolean) => {
   try { handlers.level?.(level, heard); } catch (handlerError) { console.warn('[voice] ignoring a failed voice event handler:', handlerError); }
  };
  capture.port.onmessage = event => {
   for (const listener of clockListeners) {
    try { listener(); } catch (handlerError) { console.warn('[voice] ignoring a failed voice event handler:', handlerError); }
   }
   // A muted microphone sends no audio. The worklet still ticks on the audio
   // clock, so a muted call keeps reporting even when the page's own timers
   // are throttled in the background (#741).
   if (event.data?.tick) {
    if (micMuted && performance.now() - lastStatsAt >= CLIENT_STATS_MS) sendStats?.();
    return;
   }
   // Dropping frames here is independent of MediaStreamTrack.enabled. Epochs
   // reject queued pre-mute frames even after a quick mute/unmute.
   if (socket?.readyState !== WebSocket.OPEN || stopped || micMuted || event.data.generation !== micGeneration) return;
   stats.captured++; lastCaptureAt = performance.now();
   const input = new Int16Array(event.data.pcm);
   // The meter reads this call's own capture graph: the one that is
   // demonstrably running whenever the provider transcribes the caller.
   // Bar height is the whole frame's level; "hearing" is the gate's own
   // per-block decision (with its hangover) for the audio actually sent.
   const level = micLevel(input);
   // A stalled connection is caught by its close; a burst after a stall only
   // loses the microphone audio that could not be sent in time.
   if (!videoActive && videoAllowance && socket.bufferedAmount <= VIDEO_SEND_BUFFER) videoAllowance = 0;
   if (socket.bufferedAmount > MAX_UPLOAD_BUFFER + videoAllowance) {
    stats.upload_dropped++;
    if (!droppedUpload++) console.info('[voice] upload fell behind; dropping microphone audio to catch up');
    // Dropped audio never reaches the provider, so it is not "heard" either.
    reportLevel(level, false);
    return;
   }
   droppedUpload = 0;
   const gated = gate(input);
   reportLevel(level, gate.passed);
   socket.send(gated === input ? event.data.pcm : gated.buffer);
   stats.sent++;
  };

  // Microphone watchdog (#1824): an unmuted call never looks healthy while
  // its microphone audio is not reaching the call.
  let replacing = false, replaceAgain = false;
  const replaceMic = async (reacquire: (refreshSignal?: AbortSignal) => Promise<MediaStream>) => {
   if (replacing) { replaceAgain = true; return; }
   replacing = true;
   try {
    do {
     replaceAgain = false;
     const next = await reacquire(refreshAbort.signal);
     if (stopped) { next.getTracks?.().forEach(track => track.stop()); return; }
     const nextSource = context.createMediaStreamSource(next);
     nextSource.connect(capture);
     source?.disconnect();
     source = nextSource;
     mic = next;
     lastCaptureAt = performance.now(); graceUntil = lastCaptureAt + MIC_SILENT_MS;
    } while (replaceAgain && !stopped);
   } finally { replacing = false; }
  };
  refreshMic = () => {
   if (stopped || !handlers.reacquireMic) return;
   replaceMic(handlers.reacquireMic).catch(e => console.warn('[voice] could not follow the microphone device change:', e));
  };
  const recover = (problem: MicProblem, now: number) => {
   if (problem === 'not-reaching-server') {
    // Captured but not arriving: reopen the audio connection on the same call.
    console.warn('[voice] microphone audio is not reaching the server; reconnecting the audio stream');
    if (watchTimer) clearInterval(watchTimer);
    watchTimer = null;
    fail('connection-dropped', 'The microphone stopped reaching the call.');
    ws.close(4000, 'microphone not reaching the call');
    return;
   }
   if (now < micRetryAt) return;
   micRetryAt = now + MIC_RETRY_MS;
   stats.mic_recoveries++;
   if (context.state !== 'running') void context.resume().catch(() => {});
   if (problem !== 'audio-suspended' && handlers.reacquireMic) {
    console.warn(`[voice] microphone stopped (${problem}); getting it again`);
    replaceMic(handlers.reacquireMic).catch(e => console.warn('[voice] could not get the microphone again:', e));
   }
   graceUntil = now + MIC_SILENT_MS / 2; // let the recovery take effect before judging again
  };
  watchTimer = setInterval(() => {
   const now = performance.now();
   const late = now - lastTick - WATCH_MS;
   lastTick = now;
   stats.stall_ms = Math.max(stats.stall_ms, Math.round(Math.max(0, late)));
   if (late > STALL_SKIP_MS) serverGraceUntil = now + SERVER_RESUME_GRACE_MS;
   // A socket that looks open while the server has gone quiet is dead (#741):
   // only a server that sends health reports is judged.
   if (!stopped && serverHealthAt && socket?.readyState === WebSocket.OPEN && now >= serverGraceUntil
       && now - serverHeardAt >= SERVER_SILENT_MS) {
    console.warn('[voice] the voice server has not answered for', Math.round(now - serverHeardAt), 'ms; reconnecting');
    if (watchTimer) clearInterval(watchTimer);
    watchTimer = null;
    fail('connection-dropped', 'The voice server stopped answering.');
    ws.close(4000, 'server not answering');
    return;
   }
   // After a stall, queued frames have not been handled yet; during a grace
   // period or a provider reconnect nothing is known. Keep the last reading.
   if (stopped || late > STALL_SKIP_MS || now < graceUntil || reconnecting) return;
   const track = mic.getAudioTracks?.()[0];
   const problem = micMuted || socket?.readyState !== WebSocket.OPEN ? null : micProblem({
    now, graceUntil, trackEnded: track?.readyState === 'ended', contextState: context.state,
    lastCaptureAt, serverMicAgeMs, serverHealthAt,
   });
   if ((problem === null) !== micOk) {
    micOk = problem === null;
    if (!micOk) console.warn('[voice] microphone not reaching the call:', problem);
    try { handlers.micHealth?.(micOk); } catch (handlerError) { console.warn('[voice] ignoring a failed voice event handler:', handlerError); }
   }
   if (problem) recover(problem, now);
  }, WATCH_MS);
  sendStats = (event?: string) => {
   // Only a server that sends health reports accepts these; an older one
   // would reject the frame and end the call.
   if (stopped || socket?.readyState !== WebSocket.OPEN || !serverHealthAt) return;
   const track = mic.getAudioTracks?.()[0];
   const now = performance.now();
   try {
    socket.send(JSON.stringify({ type: 'client_stats', stats: {
     ...stats, muted: micMuted, mic_ok: micOk, context: context.state, rate: context.sampleRate,
     track: track?.readyState ?? 'none', capture_age_ms: Math.round(now - lastCaptureAt),
     visibility: document.visibilityState === 'hidden' ? 'hidden' : 'visible',
     online: navigator.onLine !== false, ...lifecycle,
     hidden_ms: Math.round(lifecycle.hidden_ms + (hiddenSince === null ? 0 : now - hiddenSince)),
     last_event_age_ms: Math.round(now - lastEventAt), ...(event ? { event } : {}),
    } }));
   } catch { /* the close handler reports a dead socket */ }
   lastStatsAt = now;
   stats.stall_ms = 0; stats.max_depth_ms = 0; stats.max_lead_ms = 0;
  };
  statsTimer = setInterval(() => sendStats?.(), CLIENT_STATS_MS);
  navigator.mediaDevices?.addEventListener?.('devicechange', onDeviceChange);
  window.addEventListener('voiceaudiochange', onDeviceChange);
  document.addEventListener('visibilitychange', onPageResume);
  window.addEventListener('pageshow', onPageResume);
  if (document.visibilityState === 'hidden') hiddenSince = performance.now();
  document.addEventListener('visibilitychange', onVisibility);
  document.addEventListener('freeze', onFreeze);
  document.addEventListener('resume', onResumed);
  window.addEventListener('online', onOnline);
  window.addEventListener('offline', onOffline);
  return {
   close,
   muteOutput: muted => { output.mute(muted); },
   muteInput: muted => {
    micMuted = muted; micGeneration++; gate = createInputGate(micThresholdDb);
    capture.port.postMessage({ type: 'mute', muted, generation: micGeneration });
    // No frames arrive while muted, so the meter would freeze on its last reading.
    reportLevel(0, false);
    // Unmuted audio needs a moment to flow again before the watchdog judges it.
    lastCaptureAt = performance.now(); graceUntil = lastCaptureAt + MIC_SILENT_MS;
    if (muted && !micOk) {
     micOk = true;
     try { handlers.micHealth?.(true); } catch (handlerError) { console.warn('[voice] ignoring a failed voice event handler:', handlerError); }
    }
   },
   setPcAudio: enabled => {
    if ((!computerControl && !pcAudioTask) || stopped || ws.readyState !== WebSocket.OPEN) return false;
    try { ws.send(JSON.stringify({ type: 'pc_audio', enabled, ...(pcAudioTask ? { task: pcAudioTask } : {}) })); }
    catch { return false; }
    // Never guess whether sharing started or stopped if the acknowledgement
    // goes missing. Closing the control call also releases capture on the host.
    pcAudioTimer = setTimeout(() => {
     handlers.closed('PC control ended because the worker did not confirm PC sound sharing.', 'invalid-response');
    }, 10000);
    return true;
   },
   sendText: (text, uploads) => {
    if (stopped || socket?.readyState !== WebSocket.OPEN) return Promise.resolve(false);
    if (!text.trim() || new TextEncoder().encode(text).length > 16000) return Promise.reject(new Error('Voice messages must contain text and be at most 16,000 bytes. Your draft has been kept.'));
    const id = randomUUID();
    return new Promise((resolve, reject) => {
     const timer = setTimeout(() => {
      pendingText.delete(id);
      reject(new Error('Could not confirm message delivery. Check the conversation before retrying.'));
     }, 10000);
     pendingText.set(id, { resolve, reject, timer });
     try { socket!.send(JSON.stringify({
      type: 'input_text', id, text,
      ...(uploads?.paths?.length ? { upload_paths: uploads.paths } : {}),
      ...(uploads?.references?.length ? { upload_references: uploads.references } : {}),
     })); }
     catch { clearTimeout(timer); pendingText.delete(id); resolve(false); }
    });
   },
  };
 } catch (e) { await close(); throw e; }
}
