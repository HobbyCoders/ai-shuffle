import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
vi.mock('./voicePcm.worklet.js?url&no-inline', () => ({ default: '/voice-pcm.js' }));
vi.mock('./voicePlayback.worklet.js?url&no-inline', () => ({ default: '/voice-playback.js' }));
vi.mock('$lib/api/runtime', () => ({
 wsUrl: (path: string, params: Record<string, string | null> = {}) => {
  const query = new URLSearchParams(Object.entries(params).filter((entry): entry is [string, string] => entry[1] != null)).toString();
  return 'ws://localhost' + path + (query ? '?' + query : '');
 },
}));
import { CLIENT_INACTIVE_CLOSE_CODE, CLIENT_STATS_MS, DEFAULT_MIC_THRESHOLD_DB, MAX_UPLOAD_BUFFER, MIC_SILENT_MS, createInputGate, micProblem, openVoiceAudioStream } from './voiceAudioStream';

const nodes: any[] = [];
const contexts: any[] = [];
const sockets: any[] = [];
class Context {
 state = 'running'; currentTime = 0; destination = {}; sampleRate = 48000;
 audioWorklet = { addModule: vi.fn(async () => {}) };
 resume = vi.fn(async () => {});
 close = vi.fn(async () => { this.state = 'closed'; });
 constructor() { contexts.push(this); }
 gains: any[] = [];
 createGain() { const node = { gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }; this.gains.push(node); return node; }
 createDynamicsCompressor() { return { threshold: {}, knee: {}, ratio: {}, attack: {}, release: {}, connect: vi.fn(), disconnect: vi.fn() }; }
 createMediaStreamSource() { return { connect: vi.fn(), disconnect: vi.fn() }; }
 createBuffer(_channels: number, length: number) { const samples = new Float32Array(length); return { getChannelData: () => samples, duration: length / 24000 }; }
 createBufferSource() { return { connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn(), buffer: null, onended: null }; }
}
class Worklet {
 port: any = { postMessage: vi.fn() }; disconnect = vi.fn(); connect = vi.fn();
 constructor(_context: unknown, public name: string) { nodes.push(this); }
}
/** The microphone capture node and the speech playback node. */
const capture = () => nodes.find(n => n.name === 'voice-pcm');
const playback = () => nodes.find(n => n.name === 'voice-playback');
class Socket {
 static OPEN = 1;
 readyState = 1; bufferedAmount = 0; binaryType = '';
 onmessage: any; onclose: any; onerror: any;
 send = vi.fn();
 close = vi.fn(() => this.onclose?.({ code: 1000 }));
 constructor(public url: string) {
  sockets.push(this);
  queueMicrotask(() => this.onmessage?.({ data: JSON.stringify({ type: 'ready' }) }));
 }
}
beforeEach(() => {
 nodes.length = contexts.length = sockets.length = 0;
 vi.stubGlobal('AudioContext', Context);
 vi.stubGlobal('AudioWorkletNode', Worklet);
 vi.stubGlobal('WebSocket', Socket);
});
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.useRealTimers(); });
const handlers = () => ({ caption: vi.fn(), speaking: vi.fn(), closed: vi.fn() });

describe('voice PCM stream', () => {
 it('forwards a server barge-in clear frame to the playback worklet', async () => {
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'clear' }) });
  expect(playback().port.postMessage).toHaveBeenCalledWith({ type: 'clear' });
  expect(capture().port.postMessage).not.toHaveBeenCalledWith({ type: 'clear' });
  await stream.close();
 });
 it('cancels a refresh owned by a dropped socket while its replacement keeps capturing', async () => {
  const devices = new EventTarget();
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: devices });
  let finish!: (stream: MediaStream) => void;
  const h = { ...handlers(), reacquireMic: vi.fn((_signal?: AbortSignal) => new Promise<MediaStream>(resolve => { finish = resolve; })) };
  const old = await openVoiceAudioStream('owner', {} as MediaStream, h, new AbortController().signal);
  devices.dispatchEvent(new Event('devicechange'));
  const refreshSignal = h.reacquireMic.mock.calls[0][0] as AbortSignal;
  await old.close(); expect(refreshSignal.aborted).toBe(true);
  const restored = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal, undefined, true);
  const stale = { stop: vi.fn() };
  finish({ getTracks: () => [stale] } as unknown as MediaStream);
  for (let i = 0; i < 10; i++) await Promise.resolve();
  expect(stale.stop).toHaveBeenCalledOnce();
  const activeCapture = nodes.filter(n => n.name === 'voice-pcm')[1];
  activeCapture.port.onmessage({ data: { pcm: new Int16Array([12000]).buffer, generation: 0 } });
  expect(sockets[1].send).toHaveBeenCalledOnce(); expect(sockets[1].close).not.toHaveBeenCalled();
  await restored.close();
 });
 it('applies boosted volume during playback and keeps mute independent', async () => {
  const { setVoiceVolume } = await import('./voiceVolume');
  setVoiceVolume(100);
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  const gain = contexts[0].gains[0].gain;
  expect(gain.value).toBe(1);
  setVoiceVolume(250); expect(gain.value).toBe(2.5);
  stream.muteOutput(true); setVoiceVolume(300); expect(gain.value).toBe(0);
  stream.muteOutput(false); expect(gain.value).toBe(3);
  await stream.close(); setVoiceVolume(50); expect(gain.value).toBe(3);
  setVoiceVolume(100);
 });
 it('keeps the same socket and microphone across lock and unlock, resuming suspended audio', async () => {
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const h = handlers();
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, h, new AbortController().signal);
  const context = contexts[0], socket = sockets[0], microphone = capture();
  context.resume.mockClear(); context.state = 'suspended';
  visibility.mockReturnValue('hidden');
  document.dispatchEvent(new Event('visibilitychange'));
  expect(context.resume).not.toHaveBeenCalled();
  expect(socket.close).not.toHaveBeenCalled();
  visibility.mockReturnValue('visible');
  document.dispatchEvent(new Event('visibilitychange'));
  expect(context.resume).toHaveBeenCalledOnce();
  context.state = 'running';
  document.dispatchEvent(new Event('visibilitychange'));
  window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
  expect(context.resume).toHaveBeenCalledOnce();
  expect(sockets).toEqual([socket]);
  expect(capture()).toBe(microphone);
  microphone.port.onmessage({ data: { pcm: new Int16Array([12000]).buffer, generation: 0 } });
  expect(socket.send).toHaveBeenCalledOnce();
  expect(socket.close).not.toHaveBeenCalled();
  expect(h.closed).not.toHaveBeenCalled();
  await stream.close();
 });
 it('tolerates a denied audio resume without hanging up or replacing the socket', async () => {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const h = handlers();
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, h, new AbortController().signal);
  contexts[0].state = 'suspended';
  contexts[0].resume.mockRejectedValueOnce(new Error('not allowed'));
  document.dispatchEvent(new Event('visibilitychange'));
  await Promise.resolve();
  expect(h.closed).not.toHaveBeenCalled();
  expect(sockets[0].close).not.toHaveBeenCalled();
  await stream.close();
 });
 it('passes on the server status while it restores the provider connection', async () => {
  const h = { ...handlers(), reconnecting: vi.fn() };
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, h, new AbortController().signal);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'status', state: 'reconnecting' }) });
  sockets[0].onmessage({ data: JSON.stringify({ type: 'status', state: 'live' }) });
  expect(h.reconnecting.mock.calls).toEqual([[true], [false]]);
  expect(h.closed).not.toHaveBeenCalled();
  await stream.close();
 });
 it('opts into PC control on the audio socket only for the explicit call', async () => {
  const call = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal, undefined, false, true);
  expect(sockets[0].url).toBe('ws://localhost/api/v1/voice/sessions/owner/audio?computer_control=1');
  await call.close();
 });
 it('requires explicit control and confirmed PC sound, including a spontaneous stop', async () => {
  vi.useFakeTimers();
  const h = { ...handlers(), pcAudio: vi.fn() };
  const talk = await openVoiceAudioStream('owner', {} as MediaStream, h, new AbortController().signal);
  expect(talk.setPcAudio(true)).toBe(false);
  expect(sockets[0].send).not.toHaveBeenCalled();
  await talk.close();
  const call = await openVoiceAudioStream('owner', {} as MediaStream, h, new AbortController().signal, undefined, false, true);
  expect(call.setPcAudio(true)).toBe(true);
  expect(JSON.parse(sockets[1].send.mock.calls[0][0])).toEqual({ type: 'pc_audio', enabled: true });
  const ack = (enabled: unknown) => sockets[1].onmessage({ data: JSON.stringify({ type: 'pc_audio', enabled }) });
  ack('false');
  expect(h.pcAudio).not.toHaveBeenCalled();
  ack(true);
  ack(false);
  expect(h.pcAudio.mock.calls).toEqual([[true], [false]]);
  await vi.advanceTimersByTimeAsync(10000);
  expect(h.closed).not.toHaveBeenCalled();
  expect(call.setPcAudio(true)).toBe(true);
  await vi.advanceTimersByTimeAsync(10000);
  expect(h.closed).toHaveBeenCalledWith(expect.stringContaining('PC sound'), 'invalid-response');
  await call.close();
 });
 it('asks the server to replace a leftover connection only when reopening a dropped call', async () => {
  const first = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  const reopened = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal, undefined, true);
  expect(sockets[0].url).toBe('ws://localhost/api/v1/voice/sessions/owner/audio');
  expect(sockets[1].url).toBe('ws://localhost/api/v1/voice/sessions/owner/audio?resume=1');
  await first.close(); await reopened.close();
 });
 it.each(['missing', 'throwing'])('admits typed attachment references on HTTP with %s randomUUID, only after acknowledgement', async (mode) => {
  vi.stubGlobal('crypto', {
   getRandomValues: crypto.getRandomValues.bind(crypto),
   randomUUID: mode === 'missing' ? undefined : () => { throw new Error('Insecure context'); },
  });
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  const sent = stream.sendText('Inspect /workspace/uploads/report.pdf');
  const event = JSON.parse(sockets[0].send.mock.calls[0][0]);
  expect(event).toMatchObject({ type: 'input_text', text: 'Inspect /workspace/uploads/report.pdf' });
  expect(event.id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  let settled = false; void sent.then(() => { settled = true; });
  await Promise.resolve(); expect(settled).toBe(false);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'text.accepted', id: event.id }) });
  expect(await sent).toBe(true);
  await stream.close();
 });
 it('carries attachments as fields beside the words', async () => {
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  const reference = { owner_id: 'w', event_id: 'e', index: 0, path: '/uploads/old.pdf' };
  const sent = stream.sendText('Read @/uploads/new.pdf', { paths: ['/uploads/new.pdf'], references: [reference] });
  const event = JSON.parse(sockets[0].send.mock.calls[0][0]);
  expect(event).toMatchObject({ type: 'input_text', text: 'Read @/uploads/new.pdf', upload_paths: ['/uploads/new.pdf'], upload_references: [reference] });
  sockets[0].onmessage({ data: JSON.stringify({ type: 'text.accepted', id: event.id }) });
  expect(await sent).toBe(true);
  await stream.close();
 });
 it('bounds text acknowledgement and ignores a late acceptance without resending', async () => {
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  vi.useFakeTimers();
  try {
   const sent = stream.sendText('Keep until confirmed');
   const event = JSON.parse(sockets[0].send.mock.calls[0][0]);
   const settled = vi.fn();
   void sent.then(settled, settled);
   await vi.advanceTimersByTimeAsync(9999);
   expect(settled).not.toHaveBeenCalled();
   await vi.advanceTimersByTimeAsync(1);
   expect(settled).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ message: 'Could not confirm message delivery. Check the conversation before retrying.' }));
   sockets[0].onmessage({ data: JSON.stringify({ type: 'text.accepted', id: event.id }) });
   await vi.advanceTimersByTimeAsync(0);
   expect(settled).toHaveBeenCalledTimes(1);
   expect(sockets[0].send).toHaveBeenCalledTimes(1);
  } finally { await stream.close(); }
 });
 it('keeps rejected messages and pending messages on disconnect', async () => {
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  const rejected = stream.sendText('Keep this');
  const event = JSON.parse(sockets[0].send.mock.calls[0][0]);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'text.rejected', id: event.id, message: 'Backend busy. Keep your draft.' }) });
  await expect(rejected).rejects.toThrow('Backend busy');
  const pending = stream.sendText('Still here');
  await stream.close(); expect(await pending).toBe(false);
 });
 it('drops queued speech during mute and across a fast unmute, while text remains usable', async () => {
  const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers(), new AbortController().signal);
  const pcm = new Int16Array([12000]).buffer;
  stream.muteInput(true);
  capture().port.onmessage({ data: { pcm, generation: 0 } });
  capture().port.onmessage({ data: { pcm, generation: 1 } });
  expect(sockets[0].send).not.toHaveBeenCalled();
  const text = stream.sendText('Typed while muted');
  const event = JSON.parse(sockets[0].send.mock.calls[0][0]);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'text.accepted', id: event.id }) });
  expect(await text).toBe(true);
  sockets[0].send.mockClear();
  stream.muteInput(false);
  capture().port.onmessage({ data: { pcm, generation: 0 } });
  capture().port.onmessage({ data: { pcm, generation: 1 } });
  expect(sockets[0].send).not.toHaveBeenCalled();
  capture().port.onmessage({ data: { pcm, generation: 2 } });
  expect(sockets[0].send).toHaveBeenCalledExactlyOnceWith(pcm);
  expect(capture().port.postMessage.mock.calls.map(([m]: any[]) => m)).toEqual([
   { type: 'mute', muted: true, generation: 1 }, { type: 'mute', muted: false, generation: 2 }
  ]);
  await stream.close();
 });

 it('starts only after provider readiness, sends PCM and receives captions/audio', async () => {
  const callbacks = handlers();
  const stream = await openVoiceAudioStream('session-1', {} as MediaStream, callbacks, new AbortController().signal);
  expect(sockets[0].url).toBe('ws://localhost/api/v1/voice/sessions/session-1/audio');
  expect(contexts[0].audioWorklet.addModule).toHaveBeenCalledWith('/voice-pcm.js');
  expect(contexts[0].audioWorklet.addModule).toHaveBeenCalledWith('/voice-playback.js');
  const pcm = new Int16Array([3000, -3000]).buffer; // speech level, above the microphone gate
  capture().port.onmessage({ data: { pcm, generation: 0 } });
  expect(sockets[0].send).toHaveBeenCalledWith(pcm);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'caption', id: 'u1', role: 'user', delta: 'Hi' }) });
  expect(callbacks.caption).toHaveBeenCalledWith('u1', 'user', 'Hi');
  // Speech goes to the audio thread untouched; it reports when it plays.
  const speech = new Int16Array([3000, -3000]).buffer;
  sockets[0].onmessage({ data: speech });
  expect(playback().port.postMessage).toHaveBeenCalledWith({ type: 'pcm', pcm: speech }, [speech]);
  playback().port.onmessage({ data: { type: 'speaking', active: true } });
  expect(callbacks.speaking).toHaveBeenLastCalledWith(true);
  playback().port.onmessage({ data: { type: 'speaking', active: false } });
  expect(callbacks.speaking).toHaveBeenLastCalledWith(false);
  await stream.close();
  expect(contexts[0].close).toHaveBeenCalledOnce();
  expect(capture().disconnect).toHaveBeenCalledOnce();
  expect(playback().disconnect).toHaveBeenCalledOnce();
 });
 it('closes the audio graph when a connecting or live call is cancelled', async () => {
  const controller = new AbortController();
  await openVoiceAudioStream('s', {} as MediaStream, handlers(), controller.signal);
  controller.abort();
  await vi.waitFor(() => expect(contexts[0].close).toHaveBeenCalledOnce());
  expect(sockets[0].close).toHaveBeenCalledOnce();
 });
 it('does not acquire a socket for a cancelled start', async () => {
  const controller = new AbortController(); controller.abort();
  await expect(openVoiceAudioStream('s', {} as MediaStream, handlers(), controller.signal)).rejects.toThrow('cancelled');
  expect(sockets).toHaveLength(0);
 });
 it('drops stale microphone audio behind a stalled upload and keeps the call up', async () => {
  const callbacks = handlers();
  const info = vi.spyOn(console, 'info').mockImplementation(() => {});
  const stream = await openVoiceAudioStream('s', {} as MediaStream, callbacks, new AbortController().signal);
  sockets[0].bufferedAmount = MAX_UPLOAD_BUFFER + 1;
  for (let i = 0; i < 3; i++) capture().port.onmessage({ data: { pcm: new Int16Array(1920).buffer, generation: 0 } });
  expect(sockets[0].send).not.toHaveBeenCalled();
  expect(info).toHaveBeenCalledOnce();
  // Once the socket drains, the microphone flows again on the same call.
  sockets[0].bufferedAmount = 0;
  capture().port.onmessage({ data: { pcm: new Int16Array(1920).buffer, generation: 0 } });
  expect(sockets[0].send).toHaveBeenCalledOnce();
  expect(sockets[0].close).not.toHaveBeenCalled();
  expect(callbacks.closed).not.toHaveBeenCalled();
  info.mockRestore();
  await stream.close();
 });
 // #1671: every unrequested end names its cause.
 it('names a provider that ended the session', async () => {
  const callbacks = handlers();
  const stream = await openVoiceAudioStream('s', {} as MediaStream, callbacks, new AbortController().signal);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'ended', reason: 'provider-closed' }) });
  sockets[0].onclose({ code: 1000 });
  expect(callbacks.closed).toHaveBeenCalledExactlyOnceWith('The voice provider ended the call.', 'provider-closed');
  await stream.close();
 });
 it.each([
  [1000, 'The voice server ended the call.', 'server-closed'],
  [1006, 'The voice connection dropped.', 'connection-dropped'],
  // #741: the server's inactivity end is its own, recoverable reason, not a hangup.
  [CLIENT_INACTIVE_CLOSE_CODE, 'The voice server ended the call after it stopped hearing from this device.', 'client-inactive'],
 ])('never reports an unexplained close (code %i) as a silent end', async (code, message, reason) => {
  const callbacks = handlers();
  const stream = await openVoiceAudioStream('s', {} as MediaStream, callbacks, new AbortController().signal);
  sockets[0].onclose({ code });
  expect(callbacks.closed).toHaveBeenCalledExactlyOnceWith(message, reason);
  await stream.close();
 });
 // #1671/#1824: switching sessions mid-reply stalls the main thread while the
 // agent keeps talking. The frames held in the socket then arrive together.
 // They used to be thinned frame by frame (fast, garbled speech, lost final
 // words); now every frame reaches the playback buffer in order.
 it('passes a burst of speech after a main-thread stall to playback whole and in order', async () => {
  const callbacks = handlers();
  const stream = await openVoiceAudioStream('s', {} as MediaStream, callbacks, new AbortController().signal);
  const frames = Array.from({ length: 50 }, (_, i) => new Int16Array(2400).fill(i + 1).buffer); // 5 s
  for (const data of frames) sockets[0].onmessage({ data });
  const sent = playback().port.postMessage.mock.calls.map(([m]: any[]) => m.pcm);
  expect(sent).toEqual(frames);
  expect(callbacks.closed).not.toHaveBeenCalled();
  expect(sockets[0].close).not.toHaveBeenCalled();
  await stream.close();
 });
 it('keeps the call up when a UI handler throws on a valid event', async () => {
  const callbacks = handlers();
  callbacks.caption.mockImplementation(() => { throw new Error('unmounted view'); });
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  const stream = await openVoiceAudioStream('s', {} as MediaStream, callbacks, new AbortController().signal);
  sockets[0].onmessage({ data: JSON.stringify({ type: 'caption', id: 'a1', role: 'assistant', delta: 'Hi' }) });
  expect(sockets[0].close).not.toHaveBeenCalled();
  expect(callbacks.closed).not.toHaveBeenCalled();
  expect(warn).toHaveBeenCalled();
  sockets[0].onmessage({ data: 'not json' });
  expect(callbacks.closed).toHaveBeenCalledWith('Invalid voice response.', 'invalid-response');
  warn.mockRestore();
  await stream.close();
 });
 it('sends quiet microphone input as silence without dropping frames', async () => {
  const stream = await openVoiceAudioStream('s', {} as MediaStream, handlers(), new AbortController().signal, -42);
  const breath = new Int16Array(1920).fill(120); // about -49 dBFS
  capture().port.onmessage({ data: { pcm: breath.buffer, generation: 0 } });
  const sent = new Int16Array(sockets[0].send.mock.calls[0][0]);
  expect(sent).toHaveLength(1920); // continuous audio: the provider still hears time pass
  expect(sent.every(v => v === 0)).toBe(true);
  await stream.close();
 });
});

describe('microphone gate', () => {
 const frame = (value: number, length = 1920) => new Int16Array(length).fill(value);
 const silent = (pcm: Int16Array) => pcm.every(v => v === 0);
 it('passes speech unchanged and silences breath-level noise', () => {
  const gate = createInputGate(DEFAULT_MIC_THRESHOLD_DB);
  expect(silent(gate(frame(120)))).toBe(true);
  const speech = frame(3000);
  expect(gate(speech)).toBe(speech);
 });
});

// #1824: a call that stops hearing its caller says so and tries to recover.
describe('microphone watchdog', () => {
 const fakeTime = () => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'performance', 'Date'] });
 const micStream = (state = 'live') => ({ getAudioTracks: () => [{ readyState: state }] }) as unknown as MediaStream;
 const speak = () => capture().port.onmessage({ data: { pcm: new Int16Array(1920).fill(3000).buffer, generation: 0 } });
 afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });
 const quiet = () => { vi.spyOn(console, 'warn').mockImplementation(() => {}); vi.spyOn(console, 'info').mockImplementation(() => {}); };

 it('reads the microphone state from capture, track, audio context and server', () => {
  const base = { now: 10_000, graceUntil: 0, trackEnded: false, contextState: 'running', lastCaptureAt: 9_900, serverMicAgeMs: 100, serverHealthAt: 9_500 };
  expect(micProblem(base)).toBeNull();
  expect(micProblem({ ...base, graceUntil: 20_000, trackEnded: true })).toBeNull();
  expect(micProblem({ ...base, trackEnded: true })).toBe('track-ended');
  expect(micProblem({ ...base, contextState: 'suspended' })).toBe('audio-suspended');
  expect(micProblem({ ...base, lastCaptureAt: 10_000 - MIC_SILENT_MS })).toBe('no-capture');
  expect(micProblem({ ...base, serverMicAgeMs: MIC_SILENT_MS })).toBe('not-reaching-server');
  // An old reading, or a server that sends none, is never taken as a problem.
  expect(micProblem({ ...base, serverMicAgeMs: MIC_SILENT_MS, serverHealthAt: 0 })).toBeNull();
  expect(micProblem({ ...base, serverMicAgeMs: null })).toBeNull();
 });

 it('reports the call figures to the server for its health log', async () => {
  fakeTime(); quiet();
  const stream = await openVoiceAudioStream('s', micStream(), handlers(), new AbortController().signal);
  await vi.advanceTimersByTimeAsync(CLIENT_STATS_MS);
  expect(sockets[0].send).not.toHaveBeenCalled(); // An older server would reject the report.
  sockets[0].onmessage({ data: JSON.stringify({ type: 'health', mic_age_ms: 50, mic_frames: 1 }) });
  speak();
  playback().port.onmessage({ data: { type: 'stats', underruns: 2, droppedMs: 0, depthMs: 140, maxDepthMs: 300, targetMs: 200, maxLeadMs: 21500 } });
  await vi.advanceTimersByTimeAsync(CLIENT_STATS_MS);
  const reports = sockets[0].send.mock.calls.map(([m]: any[]) => m).filter((m: unknown) => typeof m === 'string').map((m: string) => JSON.parse(m));
  expect(reports).toHaveLength(1);
  expect(reports[0]).toMatchObject({ type: 'client_stats', stats: {
   captured: 1, sent: 1, underruns: 2, depth_ms: 140, max_depth_ms: 300, target_ms: 200, max_lead_ms: 21500, muted: false, context: 'running', rate: 48000, track: 'live',
  } });
  await stream.close();
 });
});

// #741: a locked phone's call went quiet and the server ended it; the page must
// say what it was doing, keep reporting while muted, and notice a dead socket.
describe('page lifecycle and keepalive', () => {
 const micStream = () => ({ getAudioTracks: () => [{ readyState: 'live' }] }) as unknown as MediaStream;
 const reports = () => sockets[0].send.mock.calls.map(([m]: any[]) => m).filter((m: unknown) => typeof m === 'string')
  .map((m: string) => JSON.parse(m)).filter((m: any) => m.type === 'client_stats');
 const health = () => sockets[0].onmessage({ data: JSON.stringify({ type: 'health', mic_age_ms: 50, mic_frames: 1 }) });
 // The stream reads a health time of 0 as "no health reports yet"; start the clock first.
 const fakeTime = () => { vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'performance', 'Date'] }); vi.advanceTimersByTime(1000); };
 const quiet = () => { vi.spyOn(console, 'warn').mockImplementation(() => {}); vi.spyOn(console, 'info').mockImplementation(() => {}); };
 afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

 it('reports freeze, resume, visibility and network changes at once with the page state', async () => {
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const online = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true);
  const stream = await openVoiceAudioStream('s', micStream(), handlers(), new AbortController().signal);
  health();
  visibility.mockReturnValue('hidden');
  document.dispatchEvent(new Event('visibilitychange'));
  document.dispatchEvent(new Event('freeze'));
  document.dispatchEvent(new Event('resume'));
  online.mockReturnValue(false);
  window.dispatchEvent(new Event('offline'));
  online.mockReturnValue(true);
  window.dispatchEvent(new Event('online'));
  const sent = reports().map((r: any) => r.stats);
  expect(sent.map((r: any) => r.event)).toEqual(['hidden', 'freeze', 'resume', 'offline', 'online']);
  expect(sent[1]).toMatchObject({ visibility: 'hidden', online: true, last_event: 'freeze', freezes: 1, offlines: 0 });
  expect(sent[3]).toMatchObject({ online: false, offlines: 1 });
  // Every key and text value passes the server's sanitizer, within its 32-key limit.
  for (const report of sent) {
   expect(Object.keys(report).length).toBeLessThanOrEqual(32);
   for (const [key, value] of Object.entries(report)) {
    expect(key).toMatch(/^[a-z0-9_]{1,32}$/);
    if (typeof value === 'string') expect(value).toMatch(/^[a-z0-9-]{0,24}$/);
   }
  }
  await stream.close();
  sockets[0].send.mockClear();
  window.dispatchEvent(new Event('online'));
  expect(sockets[0].send).not.toHaveBeenCalled(); // Listeners are gone after hangup.
 });
});

// Phone report: the call transcribed the caller while its waveform stayed flat.
// A streamed call's meter must come from the PCM it actually sends, and
// "hearing" must be the gate's own decision about what reaches the provider.
describe('caller meter', () => {
 const frameOf = (pcm: Int16Array) => ({ data: { pcm: pcm.buffer, generation: 0 } });
 const frame = (value: number) => frameOf(new Int16Array(1920).fill(value));
 /** Silence with one 10 ms gate block just above the -42 dBFS gate (about -38 dBFS). */
 const shortBlock = () => { const pcm = new Int16Array(1920); pcm.fill(400, 960, 1200); return pcm; };
 const meterHandlers = () => ({ ...handlers(), level: vi.fn<(level: number, hearing: boolean) => void>() });
 const open = async (callbacks: ReturnType<typeof meterHandlers>) =>
  openVoiceAudioStream('s', { getAudioTracks: () => [{ readyState: 'live' }] } as unknown as MediaStream, callbacks, new AbortController().signal, DEFAULT_MIC_THRESHOLD_DB);

 it('says "hearing" exactly while the gate sends audio, including its hangover', async () => {
  const callbacks = meterHandlers();
  const stream = await open(callbacks);
  capture().port.onmessage(frameOf(shortBlock()));
  expect(callbacks.level).toHaveBeenLastCalledWith(expect.closeTo(0.265, 2), true); // about -47.3 dBFS over the frame
  const sent = new Int16Array(sockets[0].send.mock.calls.at(-1)[0]);
  expect(sent.some(sample => sample !== 0)).toBe(true);
  // Room noise after it stays open for the gate's 600 ms hangover, then closes.
  let frames = 0;
  for (; frames < 20; frames++) {
   capture().port.onmessage(frame(100));
   const heard = callbacks.level.mock.lastCall![1];
   const passed = new Int16Array(sockets[0].send.mock.calls.at(-1)[0]).some(sample => sample !== 0);
   expect(heard).toBe(passed);
   if (!heard) break;
  }
  // 600 ms from the loud block (mid-frame): its frame tail plus 8 more frames.
  expect(frames).toBe(8);
  stream.muteInput(true);
  expect(callbacks.level).toHaveBeenLastCalledWith(0, false);
  const calls = callbacks.level.mock.calls.length;
  capture().port.onmessage(frame(3000)); // a queued pre-mute frame
  expect(callbacks.level).toHaveBeenCalledTimes(calls);
  await stream.close();
 });

 it('does not count audio dropped behind a stalled upload as heard', async () => {
  vi.spyOn(console, 'info').mockImplementation(() => {});
  const callbacks = meterHandlers();
  const stream = await open(callbacks);
  sockets[0].bufferedAmount = MAX_UPLOAD_BUFFER + 1;
  capture().port.onmessage(frame(3000));
  expect(callbacks.level).toHaveBeenLastCalledWith(expect.closeTo(0.817, 2), false);
  await stream.close();
 });
});
