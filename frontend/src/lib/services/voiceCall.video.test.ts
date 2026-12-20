/** Live video follows the call: offered on GPT-Live 1.2 only, ended by every drop, renewal and hang-up. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
const api = vi.hoisted(() => ({ prepareConversationCall: vi.fn(), mintVoiceSecret: vi.fn(), attachVoiceCall: vi.fn(), hangupVoiceCall: vi.fn(), getVoiceCallState: vi.fn() }));
vi.mock('$lib/api/voice', () => api);
type Handlers = { closed(message: string | null, reason: string): void; reconnecting?(active: boolean): void; video?(status: unknown, link: unknown): void };
const streams = vi.hoisted(() => ({ handlers: [] as Handlers[], opened: [] as { close: ReturnType<typeof vi.fn> }[] }));
vi.mock('./voiceAudioStream', () => ({
	openVoiceAudioStream: vi.fn(async (_session: string, _mic: unknown, handlers: Handlers) => {
		streams.handlers.push(handlers);
		const stream = { close: vi.fn(async () => {}), muteInput: vi.fn(), muteOutput: vi.fn(), setPcAudio: vi.fn(), sendText: vi.fn() };
		streams.opened.push(stream);
		return stream;
	}),
}));
import { startCall, hangup, voiceCallState } from './voiceCall';
import { startVideo, voiceVideoState } from './voiceVideo';

function link() {
	const sent: string[] = [];
	return {
		sent,
		start: vi.fn((source: string) => { sent.push(`start:${source}`); return true; }),
		stop: vi.fn(() => { sent.push('stop'); return true; }),
		canSendFrame: () => false,
		frame: vi.fn(() => 'busy'),
		onClock: () => () => {},
	};
}
const offer = { state: 'available', mode: 'native' };
let camera: { stop: ReturnType<typeof vi.fn>; readyState: string; kind: string } & EventTarget;
const flush = async () => { for (let i = 0; i < 25; i++) await Promise.resolve(); };
const latest = () => streams.handlers.at(-1)!;

beforeEach(async () => {
	await hangup();
	vi.clearAllMocks();
	streams.handlers.length = streams.opened.length = 0;
	vi.spyOn(console, 'warn').mockImplementation(() => {});
	vi.spyOn(console, 'info').mockImplementation(() => {});
	vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
	vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
	Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
	const mic = { enabled: true, stop: vi.fn(), kind: 'audio' };
	camera = Object.assign(new EventTarget(), { stop: vi.fn(), readyState: 'live', kind: 'video' });
	const cameraStream = { getTracks: () => [camera], getVideoTracks: () => [camera], getAudioTracks: () => [] };
	Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
		getUserMedia: vi.fn(async (constraints: MediaStreamConstraints) => constraints.video ? cameraStream : { getTracks: () => [mic], getAudioTracks: () => [mic] }),
		getDisplayMedia: vi.fn(),
	} });
	api.hangupVoiceCall.mockResolvedValue({ ok: true });
	api.getVoiceCallState.mockResolvedValue({ active: true });
});
afterEach(async () => { await hangup(); vi.restoreAllMocks(); vi.useRealTimers(); });

async function shareCamera(l: ReturnType<typeof link>) {
	latest().video!(offer, l);
	startVideo('camera');
	await flush();
	expect(get(voiceVideoState).phase).toBe('starting');
}

describe('video on a voice call', () => {
	it.each([['gpt-live-1.2'], ['gpt-live-1.2-codex']])('is offered on %s when the server offers it', async model => {
		await startCall('owner', { client_secret: 'x', model });
		latest().video!(offer, link());
		expect(get(voiceVideoState).offer).toBe('available');
	});
	it('ignores video statuses on older engines and on PC control', async () => {
		await startCall('owner', { client_secret: 'x', model: 'gpt-live-1' });
		latest().video!(offer, link());
		expect(get(voiceVideoState).offer).toBe('none');
		await hangup();
		await startCall('owner', { client_secret: 'x', model: 'gpt-live-1.2' }, true);
		latest().video?.(offer, link());
		expect(get(voiceVideoState).offer).toBe('none');
	});
	it('a hang-up stops the camera and clears the offer', async () => {
		await startCall('owner', { client_secret: 'x', model: 'gpt-live-1.2' });
		await shareCamera(link());
		await hangup();
		expect(camera.stop).toHaveBeenCalled();
		expect(get(voiceVideoState)).toMatchObject({ offer: 'none', phase: 'off', stream: null });
	});
	it('keeps the stop notice when the server stops sharing before announcing a reconnect', async () => {
		await startCall('owner', { client_secret: 'x', model: 'gpt-live-1.2' });
		const l = link();
		await shareCamera(l);
		latest().video!({ state: 'sharing', source: 'camera', mode: 'native' }, l);
		latest().video!({ state: 'stopped', source: 'camera' }, l);
		latest().video!({ state: 'unavailable' }, l);
		latest().reconnecting!(true);
		expect(get(voiceVideoState)).toMatchObject({ phase: 'off', stream: null, notice: expect.stringContaining('stopped') });
		latest().reconnecting!(false);
		latest().video!(offer, l);
		expect(get(voiceVideoState).notice).toContain('stopped');
		await hangup();
		expect(get(voiceVideoState).notice).toBeNull();
	});
	it('a provider renewal stops video but keeps the same audio socket talking', async () => {
		await startCall('owner', { client_secret: 'x', model: 'gpt-live-1.2' });
		const l = link();
		await shareCamera(l);
		latest().reconnecting!(true);
		expect(get(voiceCallState).status).toBe('reconnecting');
		expect(streams.opened[0].close).not.toHaveBeenCalled();
		expect(camera.stop).toHaveBeenCalled();
		expect(get(voiceVideoState)).toMatchObject({ offer: 'none', phase: 'off', notice: expect.stringContaining('reconnects') });
		latest().reconnecting!(false);
		// Video comes back only when the server offers it again and the caller chooses it.
		expect(get(voiceVideoState).offer).toBe('none');
		latest().video!(offer, l);
		expect(get(voiceVideoState)).toMatchObject({ offer: 'available', phase: 'off' });
	});
	it('a dropped socket stops video; the restored socket starts with none', async () => {
		vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
		await startCall('owner', { client_secret: 'x', model: 'gpt-live-1.2' });
		const old = link();
		await shareCamera(old);
		latest().closed('The voice connection dropped.', 'connection-dropped');
		await flush();
		expect(camera.stop).toHaveBeenCalled();
		expect(get(voiceVideoState)).toMatchObject({ offer: 'none', phase: 'off', notice: expect.stringContaining('connection dropped') });
		await vi.advanceTimersByTimeAsync(600);
		await flush();
		expect(streams.handlers).toHaveLength(2);
		expect(get(voiceCallState).status).toBe('live');
		expect(get(voiceVideoState).offer).toBe('none');
		// A late status from the old socket's handlers is ignored once it is gone.
		streams.handlers[0].video!(offer, old);
		expect(get(voiceVideoState).offer).toBe('none');
	});
});
