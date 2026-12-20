/** The video half of the call's audio socket: statuses in, control and frames out, speech first. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
vi.mock('./voicePcm.worklet.js?url&no-inline', () => ({ default: '/voice-pcm.js' }));
vi.mock('./voicePlayback.worklet.js?url&no-inline', () => ({ default: '/voice-playback.js' }));
vi.mock('$lib/api/runtime', () => ({ wsUrl: (path: string) => 'ws://localhost' + path, isBundledMobile: () => false }));
import { MAX_UPLOAD_BUFFER, MAX_VIDEO_FRAME_BASE64, VIDEO_SEND_BUFFER, openVoiceAudioStream, parseVideoStatus, type VoiceVideoLink, type VoiceVideoStatus } from './voiceAudioStream';

const nodes: any[] = [];
const sockets: any[] = [];
class Context {
	state = 'running'; destination = {}; sampleRate = 48000;
	audioWorklet = { addModule: vi.fn(async () => {}) };
	resume = vi.fn(async () => {});
	close = vi.fn(async () => { this.state = 'closed'; });
	createGain() { return { gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }; }
	createDynamicsCompressor() { return { threshold: {}, knee: {}, ratio: {}, attack: {}, release: {}, connect: vi.fn(), disconnect: vi.fn() }; }
	createMediaStreamSource() { return { connect: vi.fn(), disconnect: vi.fn() }; }
}
class Worklet {
	port: any = { postMessage: vi.fn() }; disconnect = vi.fn(); connect = vi.fn();
	constructor(_context: unknown, public name: string) { nodes.push(this); }
}
class Socket {
	static OPEN = 1;
	readyState = 1; bufferedAmount = 0; binaryType = '';
	onmessage: any; onclose: any; onerror: any;
	send = vi.fn();
	close = vi.fn(() => { this.readyState = 3; this.onclose?.({ code: 1000 }); });
	constructor(public url: string) {
		sockets.push(this);
		queueMicrotask(() => this.onmessage?.({ data: JSON.stringify({ type: 'ready' }) }));
	}
}
const capture = () => nodes.find(n => n.name === 'voice-pcm');
const sentJson = (socket: Socket) => socket.send.mock.calls.map(([d]) => d).filter((d): d is string => typeof d === 'string').map(d => JSON.parse(d));
beforeEach(() => {
	nodes.length = sockets.length = 0;
	vi.stubGlobal('AudioContext', Context);
	vi.stubGlobal('AudioWorkletNode', Worklet);
	vi.stubGlobal('WebSocket', Socket);
});
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

async function open() {
	const seen: { status: VoiceVideoStatus; link: VoiceVideoLink }[] = [];
	const handlers = { caption: vi.fn(), speaking: vi.fn(), closed: vi.fn(), video: (status: VoiceVideoStatus, link: VoiceVideoLink) => seen.push({ status, link }) };
	const stream = await openVoiceAudioStream('owner', {} as MediaStream, handlers, new AbortController().signal);
	const socket = sockets[0] as Socket;
	const say = (message: object) => socket.onmessage({ data: JSON.stringify(message) });
	return { stream, socket, say, seen, handlers };
}

describe('video statuses', () => {
	it('parses only known states, keeps the source and mode, and reduces text to one short line', () => {
		expect(parseVideoStatus({ type: 'video', state: 'available', mode: 'native' })).toEqual({ state: 'available', mode: 'native' });
		expect(parseVideoStatus({ type: 'video', state: 'sharing', source: 'screen', mode: 'native' })).toEqual({ state: 'sharing', source: 'screen', mode: 'native' });
		expect(parseVideoStatus({ type: 'video', state: 'recording' })).toBeNull();
		expect(parseVideoStatus({ type: 'video' })).toBeNull();
		expect(parseVideoStatus({ type: 'video', state: 'error', source: 'window', mode: 'other' })).toEqual({ state: 'error' });
		const status = parseVideoStatus({ type: 'video', state: 'error', message: 'bad\n\u0007frame\u202e ' + 'x'.repeat(400) });
		expect(status!.message).not.toMatch(/[\n\u0007\u202e]/);
		expect(status!.message!.startsWith('bad frame')).toBe(true);
		expect(status!.message!.length).toBeLessThanOrEqual(200);
	});
	it('hands each status to the call with this socket’s link; an older server sends none', async () => {
		const { stream, say, seen, handlers } = await open();
		expect(seen).toEqual([]);
		say({ type: 'video', state: 'available', mode: 'native' });
		say({ type: 'video', state: 'bogus' });
		expect(seen.map(s => s.status)).toEqual([{ state: 'available', mode: 'native' }]);
		expect(handlers.closed).not.toHaveBeenCalled();
		await stream.close();
	});
});

describe('video link', () => {
	it('sends start, frames and stop as JSON beside the binary speech, and nothing once the socket is gone', async () => {
		const { stream, socket, say, seen } = await open();
		say({ type: 'video', state: 'available', mode: 'native' });
		const link = seen[0].link;
		expect(link.frame('AAAA')).toBe('busy'); // not started
		expect(link.start('camera')).toBe(true);
		expect(link.canSendFrame()).toBe(true);
		expect(link.frame('AAAA')).toBe('sent');
		expect(link.stop()).toBe(true);
		expect(sentJson(socket)).toEqual([
			{ type: 'video.start', source: 'camera' },
			{ type: 'video.frame', data: 'AAAA' },
			{ type: 'video.stop' },
		]);
		await stream.close();
		expect(link.start('camera')).toBe(false);
		expect(link.frame('AAAA')).toBe('closed');
		expect(link.canSendFrame()).toBe(false);
	});
	it('drops frames while the upload is backed up or too large', async () => {
		const { stream, socket, say, seen } = await open();
		say({ type: 'video', state: 'available', mode: 'native' });
		const link = seen[0].link;
		link.start('screen');
		socket.bufferedAmount = VIDEO_SEND_BUFFER + 1;
		expect(link.canSendFrame()).toBe(false);
		expect(link.frame('AAAA')).toBe('busy');
		socket.bufferedAmount = 0;
		expect(link.frame('A'.repeat(MAX_VIDEO_FRAME_BASE64 + 4))).toBe('busy');
		expect(sentJson(socket).filter(m => m.type === 'video.frame')).toEqual([]);
		await stream.close();
	});
	it('a queued frame does not make the microphone drop speech', async () => {
		const { stream, socket, say, seen } = await open();
		say({ type: 'video', state: 'available', mode: 'native' });
		const link = seen[0].link;
		link.start('camera');
		const frame = 'A'.repeat(200_000);
		expect(link.frame(frame)).toBe('sent');
		socket.bufferedAmount = MAX_UPLOAD_BUFFER + 150_000; // mostly that frame
		capture().port.onmessage({ data: { pcm: new Int16Array([12000]).buffer, generation: 0 } });
		expect(socket.send.mock.calls.filter(([d]) => d instanceof ArrayBuffer)).toHaveLength(1);
		// Once video stops and the queue drains, the normal limit applies again.
		link.stop();
		socket.bufferedAmount = 0;
		capture().port.onmessage({ data: { pcm: new Int16Array([12000]).buffer, generation: 0 } });
		socket.bufferedAmount = MAX_UPLOAD_BUFFER + 1;
		capture().port.onmessage({ data: { pcm: new Int16Array([12000]).buffer, generation: 0 } });
		expect(socket.send.mock.calls.filter(([d]) => d instanceof ArrayBuffer)).toHaveLength(2);
		await stream.close();
	});
	it('ticks video on the audio clock, muted or not, until the socket closes', async () => {
		const { stream, say, seen } = await open();
		say({ type: 'video', state: 'available', mode: 'native' });
		const tick = vi.fn();
		const off = seen[0].link.onClock(tick);
		capture().port.onmessage({ data: { pcm: new Int16Array([1]).buffer, generation: 0 } });
		capture().port.onmessage({ data: { tick: true } });
		expect(tick).toHaveBeenCalledTimes(2);
		off();
		capture().port.onmessage({ data: { tick: true } });
		expect(tick).toHaveBeenCalledTimes(2);
		seen[0].link.onClock(tick);
		await stream.close();
		capture().port.onmessage({ data: { tick: true } });
		expect(tick).toHaveBeenCalledTimes(2);
	});
});
