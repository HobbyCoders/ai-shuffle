/**
 * Live video in a voice call: the page side of the `video` contract on the
 * call's audio socket. Capture, the frame encoder and the socket are fakes;
 * the rules under test are when frames may go out and when they must not.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import type { VoiceVideoLink, VoiceVideoStatus } from './voiceAudioStream';

const desk = vi.hoisted(() => ({ bridge: null as null | { callVideo?: string[] } }));
vi.mock('./desktop', () => ({ get desktop() { return desk.bridge; } }));

import {
	applyVideoStatus, endVideo, startVideo, stopVideo, videoFrameSize, videoSourceSupported, voiceVideoState,
	MAX_VIDEO_FRAME_BYTES, VIDEO_CONFIRM_MS, VIDEO_FRAME_MS,
} from './voiceVideo';

class Track extends EventTarget {
	readyState = 'live';
	constructor(public kind: 'video' | 'audio') { super(); }
	stop = vi.fn(() => { this.readyState = 'ended'; });
}
function capture(...kinds: ('video' | 'audio')[]) {
	const tracks = (kinds.length ? kinds : ['video' as const]).map(kind => new Track(kind));
	const stream = {
		getTracks: () => [...tracks],
		getVideoTracks: () => tracks.filter(t => t.kind === 'video'),
		getAudioTracks: () => tracks.filter(t => t.kind === 'audio'),
		removeTrack: (t: Track) => { tracks.splice(tracks.indexOf(t), 1); },
	};
	return { stream: stream as unknown as MediaStream, track: tracks[0], tracks };
}
type Sent = { type: string; source?: string; data?: string };
function fakeLink() {
	const sent: Sent[] = [];
	let clock: (() => void) | null = null;
	const link = {
		sent, closed: false, busy: false,
		start: vi.fn((source: 'camera' | 'screen') => { if (link.closed) return false; sent.push({ type: 'video.start', source }); return true; }),
		stop: vi.fn(() => { if (link.closed) return false; sent.push({ type: 'video.stop' }); return true; }),
		canSendFrame: vi.fn(() => !link.closed && !link.busy),
		frame: vi.fn((data: string) => { if (link.closed) return 'closed' as const; if (link.busy) return 'busy' as const; sent.push({ type: 'video.frame', data }); return 'sent' as const; }),
		onClock: vi.fn((listener: () => void) => { clock = listener; return () => { clock = null; }; }),
		tick: () => clock?.(),
		hasClock: () => clock !== null,
	};
	return link;
}
type Link = ReturnType<typeof fakeLink>;
const asLink = (l: Link) => l as unknown as VoiceVideoLink;
const types = (l: Link) => l.sent.map(m => m.type === 'video.start' ? `start:${m.source}` : m.type.replace('video.', ''));
const status = (s: VoiceVideoStatus, l: Link) => applyVideoStatus(s, asLink(l));
const offer = (l: Link) => status({ state: 'available', mode: 'native' }, l);

let media: { getUserMedia: ReturnType<typeof vi.fn>; getDisplayMedia: ReturnType<typeof vi.fn> };
let size = { w: 1920, h: 1080, ready: 4 };
let encodeBytes = 1000;
let pendingEncodes: (() => void)[] = [];
let holdEncodes = false;
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
const advance = async (ms: number) => { await vi.advanceTimersByTimeAsync(ms); await flush(); };

beforeEach(() => {
	vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] });
	endVideo();
	desk.bridge = null;
	delete window.__SHUFFLE_MOBILE__;
	Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
	media = { getUserMedia: vi.fn(async () => capture().stream), getDisplayMedia: vi.fn(async () => capture().stream) };
	Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: media });
	size = { w: 1920, h: 1080, ready: 4 };
	encodeBytes = 1000;
	pendingEncodes = [];
	holdEncodes = false;
	Object.defineProperty(HTMLVideoElement.prototype, 'videoWidth', { configurable: true, get: () => size.w });
	Object.defineProperty(HTMLVideoElement.prototype, 'videoHeight', { configurable: true, get: () => size.h });
	Object.defineProperty(HTMLMediaElement.prototype, 'readyState', { configurable: true, get: () => size.ready });
	vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
	vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
	vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({ drawImage: vi.fn() } as unknown as CanvasRenderingContext2D);
	vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(function (callback: BlobCallback) {
		const bytes = new Uint8Array(encodeBytes).fill(0xff);
		const blob = { size: bytes.length, arrayBuffer: async () => bytes.buffer } as unknown as Blob;
		const done = () => callback(blob);
		if (holdEncodes) pendingEncodes.push(done); else done();
	});
});
afterEach(() => {
	endVideo();
	vi.useRealTimers();
	vi.restoreAllMocks();
	document.querySelectorAll('video').forEach(el => el.remove());
});

describe('frame size', () => {
	it('fits 1280x720, transposes upright frames, and never upscales', () => {
		expect(videoFrameSize(1920, 1080)).toEqual({ width: 1280, height: 720 });
		expect(videoFrameSize(1080, 1920)).toEqual({ width: 720, height: 1280 });
		expect(videoFrameSize(640, 480)).toEqual({ width: 640, height: 480 });
		expect(videoFrameSize(4000, 1000)).toEqual({ width: 1280, height: 320 });
		expect(videoFrameSize(2560, 1600)).toEqual({ width: 1152, height: 720 });
		expect(videoFrameSize(0, 720)).toBeNull();
	});
});

describe('where video can be offered', () => {
	it('needs a secure page and the browser API; phones without screen capture get only the camera', () => {
		expect(videoSourceSupported('camera')).toBe(true);
		expect(videoSourceSupported('screen')).toBe(true);
		Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: media.getUserMedia } });
		expect(videoSourceSupported('camera')).toBe(true);
		expect(videoSourceSupported('screen')).toBe(false);
		Object.defineProperty(window, 'isSecureContext', { configurable: true, value: false });
		expect(videoSourceSupported('camera')).toBe(false);
	});
	it('offers nothing in the phone apps or in desktop shells that allow audio only', () => {
		window.__SHUFFLE_MOBILE__ = { apiOrigin: 'https://worker.test', token: 'test', native: { platform: 'android', bridge: 1, capabilities: ['microphone'] } };
		expect(videoSourceSupported('camera')).toBe(false);
		delete window.__SHUFFLE_MOBILE__;
		desk.bridge = {};
		expect(videoSourceSupported('camera')).toBe(false);
		desk.bridge = { callVideo: ['screen'] };
		expect(videoSourceSupported('camera')).toBe(false);
		expect(videoSourceSupported('screen')).toBe(true);
	});
});

describe('server offer', () => {
	it('offers only the model’s native video, and a missing offer means none', () => {
		const link = fakeLink();
		expect(get(voiceVideoState).offer).toBe('none');
		startVideo('camera');
		expect(media.getUserMedia).not.toHaveBeenCalled();
		status({ state: 'available', mode: 'assisted' }, link);
		expect(get(voiceVideoState).offer).toBe('unavailable');
		status({ state: 'available' }, link);
		expect(get(voiceVideoState).offer).toBe('unavailable');
		startVideo('camera');
		expect(media.getUserMedia).not.toHaveBeenCalled();
		offer(link);
		expect(get(voiceVideoState).offer).toBe('available');
		status({ state: 'unavailable', message: 'Not on this plan' }, link);
		expect(get(voiceVideoState)).toMatchObject({ offer: 'unavailable', reason: 'Not on this plan' });
	});
});

describe('sharing', () => {
	it('captures without audio only after a press, says starting until the server confirms, and sends plain base64 frames', async () => {
		const link = fakeLink();
		offer(link);
		startVideo('camera');
		expect(media.getUserMedia).toHaveBeenCalledWith(expect.objectContaining({ audio: false, video: expect.any(Object) }));
		expect(get(voiceVideoState).phase).toBe('requesting');
		await flush();
		expect(types(link)).toEqual(['start:camera']);
		expect(get(voiceVideoState)).toMatchObject({ phase: 'starting', source: 'camera' });
		expect(get(voiceVideoState).stream).not.toBeNull();
		await advance(0);
		const frame = link.sent.find(m => m.type === 'video.frame')!;
		expect(frame.data).toMatch(/^[A-Za-z0-9+/]+=*$/);
		expect(atob(frame.data!).length).toBe(1000);
		// A late "sharing" for another source is not this share.
		status({ state: 'sharing', source: 'screen', mode: 'native' }, link);
		expect(get(voiceVideoState).phase).toBe('starting');
		status({ state: 'sharing', source: 'camera', mode: 'native' }, link);
		expect(get(voiceVideoState).phase).toBe('sharing');
	});
	it('sends at most six frames a second', async () => {
		const link = fakeLink();
		offer(link);
		startVideo('camera');
		await flush();
		await advance(2000);
		const frames = link.sent.filter(m => m.type === 'video.frame').length;
		expect(frames).toBeGreaterThanOrEqual(10);
		expect(frames).toBeLessThanOrEqual(Math.ceil(2000 / VIDEO_FRAME_MS) + 1);
	});
	it('strips any audio a capture carries', async () => {
		const link = fakeLink();
		const withAudio = capture('video', 'audio');
		media.getDisplayMedia.mockResolvedValueOnce(withAudio.stream);
		offer(link);
		startVideo('screen');
		expect(media.getDisplayMedia).toHaveBeenCalledWith(expect.objectContaining({ audio: false }));
		await flush();
		expect(withAudio.tracks.find(t => t.kind === 'audio')).toBeUndefined();
		expect(get(voiceVideoState).stream!.getAudioTracks()).toEqual([]);
	});
	it('stopping while the permission prompt is open sends nothing and releases the late capture', async () => {
		const link = fakeLink();
		let grant!: (stream: MediaStream) => void;
		media.getUserMedia.mockReturnValueOnce(new Promise(resolve => { grant = resolve; }));
		offer(link);
		startVideo('camera');
		stopVideo();
		expect(get(voiceVideoState).phase).toBe('off');
		const late = capture();
		grant(late.stream);
		await advance(1000);
		expect(late.track.stop).toHaveBeenCalled();
		expect(link.sent).toEqual([]);
		expect(get(voiceVideoState)).toMatchObject({ phase: 'off', stream: null });
	});
	it('a frame still encoding when sharing stops is never sent', async () => {
		const link = fakeLink();
		offer(link);
		holdEncodes = true;
		startVideo('camera');
		await flush();
		await advance(0);
		expect(pendingEncodes).toHaveLength(1);
		stopVideo();
		pendingEncodes.forEach(done => done());
		await advance(1000);
		expect(types(link)).toEqual(['start:camera', 'stop']);
	});
	it('drops frames while the upload is backed up instead of queueing them behind speech', async () => {
		const link = fakeLink();
		offer(link);
		link.busy = true;
		startVideo('camera');
		await flush();
		await advance(1000);
		expect(link.sent.filter(m => m.type === 'video.frame')).toEqual([]);
		expect(HTMLCanvasElement.prototype.toBlob).not.toHaveBeenCalled();
		link.busy = false;
		await advance(VIDEO_FRAME_MS);
		expect(link.sent.filter(m => m.type === 'video.frame').length).toBeGreaterThan(0);
	});
	it('never sends a frame over 200 KiB: it retries smaller, then skips', async () => {
		const link = fakeLink();
		offer(link);
		encodeBytes = MAX_VIDEO_FRAME_BYTES + 1;
		startVideo('camera');
		await flush();
		await advance(500);
		expect(link.sent.filter(m => m.type === 'video.frame')).toEqual([]);
		const qualities = vi.mocked(HTMLCanvasElement.prototype.toBlob).mock.calls.map(call => call[2] as number);
		expect(Math.min(...qualities)).toBeLessThan(qualities[0]);
	});
	it('keeps sampling on the audio clock when page timers are throttled', async () => {
		const link = fakeLink();
		offer(link);
		startVideo('camera');
		await flush();
		await advance(0);
		const frames = () => link.sent.filter(m => m.type === 'video.frame').length;
		expect(frames()).toBe(1);
		// A hidden page: its timers stop firing, the audio clock does not.
		vi.spyOn(globalThis, 'setTimeout').mockImplementation((() => 0) as unknown as typeof setTimeout);
		await advance(VIDEO_FRAME_MS);
		const afterTimers = frames();
		await advance(1000);
		expect(frames()).toBe(afterTimers);
		link.tick();
		await flush();
		expect(frames()).toBe(afterTimers + 1);
		link.tick();
		await flush();
		expect(frames()).toBe(afterTimers + 1); // too soon after the last frame
		stopVideo();
		expect(link.hasClock()).toBe(false);
	});
	it('switches source in order: stop the old one, then start the new one; the stop’s answer does not end the new share', async () => {
		const link = fakeLink();
		const camera = capture();
		media.getUserMedia.mockResolvedValueOnce(camera.stream);
		offer(link);
		startVideo('camera');
		await flush();
		status({ state: 'sharing', source: 'camera', mode: 'native' }, link);
		startVideo('screen');
		expect(camera.track.stop).toHaveBeenCalled();
		expect(get(voiceVideoState)).toMatchObject({ phase: 'requesting', source: 'screen' });
		await flush();
		// The answer to our stop, then a late one naming the old source.
		status({ state: 'stopped' }, link);
		status({ state: 'stopped', source: 'camera' }, link);
		status({ state: 'error', source: 'camera', message: 'late' }, link);
		expect(get(voiceVideoState)).toMatchObject({ phase: 'starting', source: 'screen' });
		const order = types(link).filter(t => t !== 'frame');
		expect(order).toEqual(['start:camera', 'stop', 'start:screen']);
		status({ state: 'sharing', source: 'screen', mode: 'native' }, link);
		expect(get(voiceVideoState).phase).toBe('sharing');
	});
	it('a denied or cancelled prompt explains itself and leaves the call alone', async () => {
		const link = fakeLink();
		offer(link);
		media.getUserMedia.mockRejectedValueOnce(Object.assign(new Error('denied'), { name: 'NotAllowedError' }));
		startVideo('camera');
		await flush();
		expect(get(voiceVideoState)).toMatchObject({ phase: 'off', notice: expect.stringContaining('Camera access was denied') });
		media.getDisplayMedia.mockRejectedValueOnce(Object.assign(new Error('cancel'), { name: 'NotAllowedError' }));
		startVideo('screen');
		await flush();
		expect(get(voiceVideoState).notice).toContain('Screen sharing was cancelled');
		media.getUserMedia.mockRejectedValueOnce(Object.assign(new Error('busy'), { name: 'NotReadableError' }));
		startVideo('camera');
		await flush();
		expect(get(voiceVideoState).notice).toContain('could not start');
		expect(link.sent).toEqual([]);
	});
	it('the browser’s own Stop sharing ends the share and tells the server', async () => {
		const link = fakeLink();
		const screen = capture();
		media.getDisplayMedia.mockResolvedValueOnce(screen.stream);
		offer(link);
		startVideo('screen');
		await flush();
		screen.track.dispatchEvent(new Event('ended'));
		expect(get(voiceVideoState)).toMatchObject({ phase: 'off', notice: 'Screen sharing stopped.' });
		expect(types(link).filter(t => t !== 'frame')).toEqual(['start:screen', 'stop']);
		const sent = link.sent.length;
		await advance(1000);
		expect(link.sent.length).toBe(sent);
	});
	it('a server stop, error or withdrawn offer stops sharing locally', async () => {
		for (const next of [
			{ state: 'stopped' } as VoiceVideoStatus,
			{ state: 'error', message: 'Frame rejected' } as VoiceVideoStatus,
			{ state: 'unavailable' } as VoiceVideoStatus,
		]) {
			const link = fakeLink();
			const cam = capture();
			media.getUserMedia.mockResolvedValueOnce(cam.stream);
			offer(link);
			startVideo('camera');
			await flush();
			status({ state: 'sharing', source: 'camera', mode: 'native' }, link);
			status(next, link);
			expect(get(voiceVideoState).phase).toBe('off');
			expect(cam.track.stop).toHaveBeenCalled();
			if (next.state === 'error') expect(get(voiceVideoState).notice).toBe('Video stopped: Frame rejected');
			endVideo();
		}
	});
	it('gives up when the server never confirms the first frame', async () => {
		const link = fakeLink();
		offer(link);
		startVideo('camera');
		await flush();
		await advance(VIDEO_CONFIRM_MS + 10);
		expect(get(voiceVideoState)).toMatchObject({ phase: 'off', notice: expect.stringContaining('did not confirm') });
		expect(types(link)).toContain('stop');
	});
	it('a hang-up mid-encode sends nothing more, not even to the next call', async () => {
		const first = fakeLink();
		offer(first);
		holdEncodes = true;
		const cam = capture();
		media.getUserMedia.mockResolvedValueOnce(cam.stream);
		startVideo('camera');
		await flush();
		await advance(0);
		endVideo();
		expect(cam.track.stop).toHaveBeenCalled();
		expect(get(voiceVideoState)).toMatchObject({ offer: 'none', phase: 'off', stream: null, notice: null });
		const next = fakeLink();
		offer(next);
		pendingEncodes.forEach(done => done());
		await advance(1000);
		expect(first.sent.filter(m => m.type === 'video.frame')).toEqual([]);
		expect(next.sent).toEqual([]);
	});
	it('a status from a new socket ends what the old socket was sharing', async () => {
		const old = fakeLink();
		offer(old);
		startVideo('camera');
		await flush();
		const fresh = fakeLink();
		offer(fresh);
		expect(get(voiceVideoState)).toMatchObject({ phase: 'off', offer: 'available', notice: expect.stringContaining('reconnected') });
		await advance(1000);
		expect(fresh.sent).toEqual([]);
	});
	it('a permission granted after the call dropped is released unused', async () => {
		const link = fakeLink();
		let grant!: (stream: MediaStream) => void;
		media.getUserMedia.mockReturnValueOnce(new Promise(resolve => { grant = resolve; }));
		offer(link);
		startVideo('camera');
		endVideo('dropped');
		const late = capture();
		grant(late.stream);
		await flush();
		expect(late.track.stop).toHaveBeenCalled();
		expect(link.start).not.toHaveBeenCalled();
		expect(get(voiceVideoState).notice).toBe('dropped');
	});
});
