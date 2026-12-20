import { afterEach, describe, expect, it, vi } from 'vitest';
import { startSttStream, SttUnsupportedError } from './sttStream';

vi.mock('$app/env', () => ({ browser: true }));
class FakeSocket {
	static OPEN = 1;
	static last: FakeSocket;
	/** Sent as soon as the socket exists; null leaves the handshake to the test. */
	static ready: object | null = { type: 'ready' };
	readyState = 1;
	bufferedAmount = 0;
	onmessage?: (event: { data: string }) => void;
	onclose?: (event: { code: number; reason: string }) => void;
	send = vi.fn();
	close = vi.fn();
	constructor() { FakeSocket.last = this; queueMicrotask(() => { if (FakeSocket.ready) this.emit(FakeSocket.ready); }); }
	emit(message: object) { this.onmessage?.({ data: JSON.stringify(message) }); }
}
const node = () => ({ connect: vi.fn(), disconnect: vi.fn(), gain: { value: 0 }, frequencyBinCount: 128 });
class FakeAudioContext {
	static processor: ReturnType<typeof node> & { onaudioprocess?: (event: { inputBuffer: { getChannelData: () => Float32Array } }) => void };
	state = 'running'; sampleRate = 24000; destination = {};
	createMediaStreamSource = node; createAnalyser = node; createGain = node;
	createScriptProcessor = () => (FakeAudioContext.processor = node());
	close = vi.fn().mockResolvedValue(undefined);
}
afterEach(() => { FakeSocket.ready = { type: 'ready' }; vi.unstubAllGlobals(); vi.useRealTimers(); });

describe('GPT Live Transcribe startup failures', () => {
	function setup(getUserMedia: () => Promise<unknown>) {
		vi.stubGlobal('WebSocket', FakeSocket);
		vi.stubGlobal('AudioContext', FakeAudioContext);
		vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });
		vi.stubGlobal('requestAnimationFrame', vi.fn());
		vi.stubGlobal('cancelAnimationFrame', vi.fn());
	}
	it('releases a late microphone and preserves the model rejection after an early ready', async () => {
		let openMic!: (value: unknown) => void;
		const stop = vi.fn();
		setup(() => new Promise(resolve => { openMic = resolve; }));
		const onCapture = vi.fn();
		const started = startSttStream({ onCapture });
		const rejection = expect(started).rejects.toThrow('GPT Live Transcribe is unavailable');
		await Promise.resolve();
		FakeSocket.last.emit({ type: 'error', fatal: true, message: 'GPT Live Transcribe is unavailable' });
		FakeSocket.last.emit({ type: 'closed' });
		await rejection;
		openMic({ getTracks: () => [{ stop }] });
		await Promise.resolve();
		expect(stop).toHaveBeenCalledOnce();
		expect(onCapture).not.toHaveBeenCalled();
	});
	it('retains the typed batch fallback when the socket rejects an unsupported model', async () => {
		setup(async () => ({ getTracks: () => [{ stop: vi.fn() }] }));
		const started = startSttStream();
		FakeSocket.last.onclose?.({ code: 4003, reason: 'Batch-only model' });
		await expect(started).rejects.toBeInstanceOf(SttUnsupportedError);
	});
	it('closes capture immediately on a fatal model event even if the peer stays open', async () => {
		const stop = vi.fn();
		setup(async () => ({ getTracks: () => [{ stop }] }));
		const onClosed = vi.fn();
		const session = await startSttStream({ onClosed });
		FakeSocket.last.emit({ type: 'error', fatal: true, message: 'Model unavailable' });
		expect(stop).toHaveBeenCalledOnce();
		expect(onClosed).toHaveBeenCalledOnce();
		await expect(session.stop()).rejects.toThrow('Model unavailable');
	});
});

describe('stream session stop drain', () => {
	it.each([false, true])('detects local PCM speech only when server VAD is %s', async (serverVad) => {
		FakeSocket.ready = { type: 'ready', server_vad: serverVad };
		vi.stubGlobal('WebSocket', FakeSocket);
		vi.stubGlobal('AudioContext', FakeAudioContext);
		vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] }) } });
		vi.stubGlobal('requestAnimationFrame', vi.fn()); vi.stubGlobal('cancelAnimationFrame', vi.fn());
		const onSpeech = vi.fn(); const onReady = vi.fn();
		const session = await startSttStream({ onSpeech, onReady });
		const process = FakeAudioContext.processor.onaudioprocess!;
		const sample = (value: number) => process({ inputBuffer: { getChannelData: () => new Float32Array(2048).fill(value) } });
		sample(0); sample(0.1); sample(0.1); sample(0); sample(0);
		expect(onReady).toHaveBeenCalledWith(expect.objectContaining({ serverVad }));
		expect(onSpeech.mock.calls).toEqual(serverVad ? [] : [[true], [false]]);
		expect(FakeSocket.last.send).toHaveBeenCalledTimes(5);
		session.abort(); sample(0.1);
		expect(onSpeech.mock.calls).toEqual(serverVad ? [] : [[true], [false]]);
		expect(FakeSocket.last.send).toHaveBeenCalledTimes(5);
	});
	it('publishes words before stopping and waits past the first final for all tail turns', async () => {
		vi.useFakeTimers();
		vi.stubGlobal('WebSocket', FakeSocket);
		vi.stubGlobal('AudioContext', FakeAudioContext);
		vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] }) } });
		vi.stubGlobal('requestAnimationFrame', vi.fn()); vi.stubGlobal('cancelAnimationFrame', vi.fn());
		const onTranscript = vi.fn();
		const session = await startSttStream({ onTranscript });
		const socket = FakeSocket.last;
		socket.emit({ type: 'item_started', item_id: 'a' });
		socket.emit({ type: 'delta', item_id: 'a', text: 'First' });
		expect(onTranscript).toHaveBeenLastCalledWith('First');
		socket.emit({ type: 'item_started', item_id: 'b' });
		const stopped = session.stop();
		socket.emit({ type: 'final', item_id: 'a', text: 'First sentence.' });
		await Promise.resolve();
		expect(socket.close).not.toHaveBeenCalled();
		socket.emit({ type: 'final', item_id: 'b', text: 'Last words.' });
		socket.emit({ type: 'closed' });
		expect(await stopped).toBe('First sentence. Last words.');
	});
});

describe('capture before the model is ready', () => {
	function setup() {
		FakeSocket.ready = null;
		const stop = vi.fn();
		vi.stubGlobal('WebSocket', FakeSocket);
		vi.stubGlobal('AudioContext', FakeAudioContext);
		vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop }] }) } });
		vi.stubGlobal('requestAnimationFrame', vi.fn()); vi.stubGlobal('cancelAnimationFrame', vi.fn());
		return { stop };
	}
	const speak = (value: number) =>
		FakeAudioContext.processor.onaudioprocess!({ inputBuffer: { getChannelData: () => new Float32Array(2048).fill(value) } });
	/** The first sample of each PCM16 frame sent, which names the chunk it came from. */
	const sentSamples = () => FakeSocket.last.send.mock.calls
		.filter(([frame]) => frame instanceof ArrayBuffer)
		.map(([frame]) => new Int16Array(frame as ArrayBuffer)[0]);

	it('starts capture without the model and sends the held audio in order once it is ready', async () => {
		setup();
		const onCapture = vi.fn(); const onReady = vi.fn();
		const session = await startSttStream({ onCapture, onReady });
		expect(onCapture).toHaveBeenCalledOnce();
		expect(onReady).not.toHaveBeenCalled();
		speak(0.1); speak(0.2); speak(0.3);
		expect(FakeSocket.last.send).not.toHaveBeenCalled();
		FakeSocket.last.emit({ type: 'ready' });
		expect(onReady).toHaveBeenCalledOnce();
		expect(sentSamples()).toEqual([0.1, 0.2, 0.3].map(value => Math.trunc(value * 0x7fff)));
		speak(0.4);
		expect(sentSamples()).toHaveLength(4);
		session.abort();
	});

	it('reports speech heard while connecting once a model without VAD is ready', async () => {
		setup();
		const onSpeech = vi.fn();
		const session = await startSttStream({ onSpeech });
		speak(0.1); speak(0);
		expect(onSpeech).not.toHaveBeenCalled();
		FakeSocket.last.emit({ type: 'ready', server_vad: false });
		expect(onSpeech.mock.calls).toEqual([[true], [false]]);
		session.abort();
	});

	it('leaves speech to server VAD when the model that became ready has it', async () => {
		setup();
		const onSpeech = vi.fn();
		const session = await startSttStream({ onSpeech });
		speak(0.1); speak(0);
		FakeSocket.last.emit({ type: 'ready', server_vad: true });
		speak(0.1);
		expect(onSpeech).not.toHaveBeenCalled();
		session.abort();
	});

	it('a stop before ready still sends what was said and waits for its transcript', async () => {
		setup();
		const session = await startSttStream();
		speak(0.1);
		const stopped = session.stop();
		await Promise.resolve();
		const socket = FakeSocket.last;
		expect(socket.send).not.toHaveBeenCalled();
		socket.emit({ type: 'ready' });
		await vi.waitFor(() => expect(socket.send.mock.calls.map(([frame]) =>
			typeof frame === 'string' ? JSON.parse(frame).type : 'audio')).toEqual(['audio', 'stop']));
		socket.emit({ type: 'final', item_id: 'a', text: 'Said early.' });
		socket.emit({ type: 'closed' });
		expect(await stopped).toBe('Said early.');
	});

	it('ends a recording whose model is refused after capture began and says to press again', async () => {
		const { stop } = setup();
		const onError = vi.fn(); const onClosed = vi.fn();
		const session = await startSttStream({ onError, onClosed });
		speak(0.1);
		FakeSocket.last.emit({ type: 'error', fatal: true, unsupported: true, message: 'Batch-only model' });
		FakeSocket.last.onclose?.({ code: 4003, reason: 'Streaming transcription unavailable' });
		expect(onError).toHaveBeenCalledExactlyOnceWith('Voice input settings changed. Press the microphone again.', true);
		expect(onClosed).toHaveBeenCalledOnce();
		expect(stop).toHaveBeenCalledOnce();
		await expect(session.stop()).rejects.toThrow('Voice input settings changed');
	});

	it('sends nothing when a recording stopped before ready is discarded', async () => {
		setup();
		const session = await startSttStream();
		speak(0.1);
		const stopped = session.stop();
		await Promise.resolve();
		const socket = FakeSocket.last;
		session.abort();
		socket.emit({ type: 'ready' });
		await stopped;
		expect(socket.send).not.toHaveBeenCalled();
		expect(socket.close).toHaveBeenCalled();
	});

	it('reports a connection that fails after capture began as a fatal error', async () => {
		const { stop } = setup();
		const onError = vi.fn(); const onClosed = vi.fn();
		const session = await startSttStream({ onError, onClosed });
		speak(0.1);
		FakeSocket.last.onclose?.({ code: 4005, reason: 'Upstream unavailable' });
		expect(onError).toHaveBeenCalledExactlyOnceWith('Upstream unavailable', true);
		expect(onClosed).toHaveBeenCalledOnce();
		expect(stop).toHaveBeenCalledOnce();
		await expect(session.stop()).rejects.toThrow('Upstream unavailable');
	});
});
