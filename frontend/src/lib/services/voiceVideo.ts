/**
 * Live camera or screen video into a voice call (GPT-Live 1.2).
 *
 * The server offers video on the call's own audio socket with
 * `{type:"video",state,source?,mode?,message?}`; this page answers only after
 * an explicit choice: `video.start`, then plain-base64 JPEG `video.frame`s at
 * most six a second (1280x720, or 720x1280 upright), then `video.stop`.
 * Speech keeps flowing on the same socket the whole time.
 *
 * Rules this module keeps:
 * - Capture starts only from the user's own press (camera or screen picker),
 *   with `audio: false`; nothing is ever captured automatically.
 * - Only `mode: "native"` (the model's own video input) is offered. Anything
 *   else stays unavailable: no frame goes to another model.
 * - "Sharing" is shown only once the server confirms a frame; before that
 *   the page says it is starting. Neither claims the model can see.
 * - A stop, a new source, a dropped or reconnecting call, or a hang-up ends
 *   sharing at once. A frame encoded before that is never sent: every send is
 *   checked against the share it was taken for, synchronously, and a link
 *   belongs to one socket only.
 * - Frames live only in memory long enough to send; none are stored or logged.
 */
import { writable, get } from 'svelte/store';
import { isBundledMobile } from '$lib/api/runtime';
import { desktop } from './desktop';
// Types only: the audio stream module is loaded with the call, not with the page.
import type { VoiceVideoLink, VoiceVideoSource, VoiceVideoStatus } from './voiceAudioStream';

export type { VoiceVideoSource } from './voiceAudioStream';

/** Largest JPEG the server accepts (200 KiB). */
export const MAX_VIDEO_FRAME_BYTES = 200 * 1024;
/** Frames a second, at most. */
export const VIDEO_FPS = 6;
export const VIDEO_FRAME_MS = Math.ceil(1000 / VIDEO_FPS);
/** Longest and shortest side of a sent frame. */
export const VIDEO_MAX_LONG = 1280;
export const VIDEO_MAX_SHORT = 720;
/** How long the server has to confirm the first frame before sharing is given up. */
export const VIDEO_CONFIRM_MS = 15_000;
/** How soon to look again when no frame could be taken (not decoding yet, upload backed up). */
const VIDEO_RETRY_MS = 50;
const QUALITY_MAX = 0.72, QUALITY_MIN = 0.4;

export type VideoPhase = 'off' | 'requesting' | 'starting' | 'sharing';

export interface VoiceVideoState {
	/** What the server offers on this call. `none`: it said nothing (an older server or engine). */
	offer: 'none' | 'available' | 'unavailable';
	/** The server's reason when video is unavailable. */
	reason: string | null;
	/** `requesting`: the browser's permission or picker is open; `starting`: frames go out, unconfirmed. */
	phase: VideoPhase;
	source: VoiceVideoSource | null;
	/** The live capture, for the preview only; never stored. */
	stream: MediaStream | null;
	/** Why sharing stopped or did not start (voice carries on). */
	notice: string | null;
}

const INITIAL: VoiceVideoState = { offer: 'none', reason: null, phase: 'off', source: null, stream: null, notice: null };
export const voiceVideoState = writable<VoiceVideoState>({ ...INITIAL });
const patch = (next: Partial<VoiceVideoState>) => voiceVideoState.update(s => ({ ...s, ...next }));

/** The frame size for a capture of `width` x `height`: never larger, upright frames transposed. */
export function videoFrameSize(width: number, height: number): { width: number; height: number } | null {
	if (!(width > 0 && height > 0)) return null;
	const [maxW, maxH] = width >= height ? [VIDEO_MAX_LONG, VIDEO_MAX_SHORT] : [VIDEO_MAX_SHORT, VIDEO_MAX_LONG];
	const scale = Math.min(1, maxW / width, maxH / height);
	return { width: Math.max(2, Math.round((width * scale) / 2) * 2), height: Math.max(2, Math.round((height * scale) / 2) * 2) };
}

/**
 * Whether this page can capture `source` at all. Insecure pages, browsers
 * without the API (phones have no screen capture) and the phone apps, which
 * grant the page no camera, show no control.
 */
export function videoSourceSupported(source: VoiceVideoSource): boolean {
	if (typeof window === 'undefined' || typeof navigator === 'undefined' || !window.isSecureContext) return false;
	const media = navigator.mediaDevices;
	if (!media) return false;
	// The Android and iOS apps grant the page the microphone only; asking would just fail.
	if (isBundledMobile()) return false;
	// The desktop app's shell decides which captures it allows; older shells allow none.
	if (desktop && !(Array.isArray(desktop.callVideo) && desktop.callVideo.includes(source))) return false;
	return source === 'camera' ? typeof media.getUserMedia === 'function' : typeof media.getDisplayMedia === 'function';
}

const CAMERA: MediaStreamConstraints = {
	audio: false,
	video: { width: { ideal: VIDEO_MAX_LONG }, height: { ideal: VIDEO_MAX_SHORT }, frameRate: { ideal: 15, max: 30 } },
};
const SCREEN: DisplayMediaStreamOptions = {
	audio: false,
	video: { frameRate: { ideal: 10, max: 15 } },
};

interface Capture {
	token: number;
	source: VoiceVideoSource;
	stream: MediaStream;
	track: MediaStreamTrack;
	el: HTMLVideoElement;
	canvas: HTMLCanvasElement;
	link: VoiceVideoLink;
	quality: number;
	lastAt: number;
	busy: boolean;
	timer: ReturnType<typeof setTimeout> | null;
	confirm: ReturnType<typeof setTimeout> | null;
	offClock: () => void;
	onEnded: () => void;
}

/** The socket the latest status came from; video goes nowhere else. */
let link: VoiceVideoLink | null = null;
/** Bumped by every start, stop and call change: a late permission or frame from an older share is dropped. */
let token = 0;
let capture: Capture | null = null;
/** Our `video.stop`s the server has not answered with `stopped` yet. */
let pendingStops = 0;

function releaseCapture(): void {
	const c = capture;
	capture = null;
	if (!c) return;
	if (c.timer) clearTimeout(c.timer);
	if (c.confirm) clearTimeout(c.confirm);
	c.offClock();
	c.track.removeEventListener('ended', c.onEnded);
	c.stream.getTracks().forEach(t => t.stop());
	c.el.pause?.();
	c.el.srcObject = null;
	c.el.remove();
	c.canvas.width = c.canvas.height = 0;
}

/** End whatever is shared or being asked for. `notify` tells the server (in order, before any next start). */
function stopLocal(notify: boolean, notice: string | null = null): void {
	token++;
	const c = capture;
	const s = get(voiceVideoState);
	if (notify && c && (s.phase === 'starting' || s.phase === 'sharing')) {
		if (c.link.stop()) pendingStops++;
	}
	releaseCapture();
	patch({ phase: 'off', source: null, stream: null, notice });
}

/** A press on the Stop control. */
export function stopVideo(): void {
	if (get(voiceVideoState).phase === 'off') return;
	stopLocal(true);
}

function requestMessage(source: VoiceVideoSource, error: unknown): string {
	const name = (error as { name?: string } | null)?.name;
	if (source === 'screen') {
		if (name === 'NotAllowedError' || name === 'AbortError') return 'Screen sharing was cancelled or blocked. The call continues.';
		return 'Could not share the screen. The call continues.';
	}
	if (name === 'NotAllowedError' || name === 'SecurityError') return 'Camera access was denied. Allow it in the browser to share video. The call continues.';
	if (name === 'NotFoundError' || name === 'OverconstrainedError') return 'No camera was found. The call continues.';
	if (name === 'NotReadableError' || name === 'AbortError') return 'The camera could not start; another app may be using it. The call continues.';
	return 'Could not start the camera. The call continues.';
}

/**
 * A press on Camera or Share screen. The browser's prompt opens within this
 * press (no await before it), as getDisplayMedia requires.
 */
export function startVideo(source: VoiceVideoSource): void {
	const s = get(voiceVideoState);
	const current = link;
	if (s.offer !== 'available' || !current || !videoSourceSupported(source) || s.phase === 'requesting') return;
	if (s.phase !== 'off' && s.source === source) return;
	// Switching: the old source stops (and the server hears so) before the new one is asked for.
	if (s.phase !== 'off') stopLocal(true);
	const mine = ++token;
	patch({ phase: 'requesting', source, stream: null, notice: null });
	let request: Promise<MediaStream>;
	try {
		request = source === 'camera' ? navigator.mediaDevices.getUserMedia(CAMERA) : navigator.mediaDevices.getDisplayMedia(SCREEN);
	} catch (error) {
		request = Promise.reject(error);
	}
	request.then(
		stream => begin(mine, current, source, stream),
		error => {
			if (mine !== token) return;
			token++;
			patch({ phase: 'off', source: null, stream: null, notice: requestMessage(source, error) });
		}
	);
}

function begin(mine: number, owner: VoiceVideoLink, source: VoiceVideoSource, stream: MediaStream): void {
	const track = stream.getVideoTracks()[0];
	// Stopped, switched, hung up or moved to another socket while the prompt was open.
	if (mine !== token || owner !== link || get(voiceVideoState).offer !== 'available' || !track || track.readyState === 'ended') {
		stream.getTracks().forEach(t => t.stop());
		if (mine === token) { token++; patch({ phase: 'off', source: null, stream: null, notice: track ? null : requestMessage(source, null) }); }
		return;
	}
	// Never any audio from a capture, even if a browser added it.
	stream.getAudioTracks().forEach(t => { t.stop(); stream.removeTrack(t); });
	if (!owner.start(source)) {
		stream.getTracks().forEach(t => t.stop());
		token++;
		patch({ phase: 'off', source: null, stream: null, notice: 'Could not start video on this call. The call continues.' });
		return;
	}
	const el = document.createElement('video');
	el.muted = true;
	el.playsInline = true;
	el.setAttribute('playsinline', '');
	el.setAttribute('aria-hidden', 'true');
	// Kept in the page (not display:none) so mobile browsers keep decoding it.
	el.style.cssText = 'position:fixed;left:0;top:0;width:1px;height:1px;opacity:0;pointer-events:none';
	el.srcObject = stream;
	document.body.appendChild(el);
	void el.play?.()?.catch?.(() => {});
	const c: Capture = {
		token: mine, source, stream, track, el, canvas: document.createElement('canvas'), link: owner,
		quality: QUALITY_MAX, lastAt: -Infinity, busy: false, timer: null, confirm: null, offClock: () => {},
		onEnded: () => {
			if (capture !== c) return;
			stopLocal(true, source === 'screen' ? 'Screen sharing stopped.' : 'The camera stopped. The call continues.');
		},
	};
	capture = c;
	track.addEventListener('ended', c.onEnded);
	c.confirm = setTimeout(() => {
		if (capture === c && get(voiceVideoState).phase === 'starting') stopLocal(true, 'The call did not confirm the video, so it was stopped. The call continues.');
	}, VIDEO_CONFIRM_MS);
	// Timers run the loop; the audio clock keeps it going in a hidden page, where timers are throttled.
	c.offClock = owner.onClock(() => { if (performance.now() - c.lastAt >= VIDEO_FRAME_MS * 1.5) void sample(c); });
	patch({ phase: 'starting', source, stream, notice: null });
	schedule(c, 0);
}

function schedule(c: Capture, delay: number): void {
	if (c.timer) clearTimeout(c.timer);
	c.timer = setTimeout(() => {
		c.timer = null;
		void sample(c).then(taken => {
			// Not ready, backed up or too soon: look again shortly, never in a tight loop.
			if (capture === c && c.token === token) schedule(c, taken ? Math.max(0, VIDEO_FRAME_MS - (performance.now() - c.lastAt)) : VIDEO_RETRY_MS);
		});
	}, delay);
}

function encode(canvas: HTMLCanvasElement, quality: number): Promise<Blob | null> {
	return new Promise(resolve => {
		try { canvas.toBlob(resolve, 'image/jpeg', quality); } catch { resolve(null); }
	});
}

async function base64(blob: Blob): Promise<string> {
	const bytes = new Uint8Array(await blob.arrayBuffer());
	let text = '';
	for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
	return btoa(text);
}

/** Take, encode and send one frame, unless the share moved on meanwhile. True when a frame was taken. */
async function sample(c: Capture): Promise<boolean> {
	const live = () => capture === c && c.token === token;
	if (!live() || c.busy || performance.now() - c.lastAt < VIDEO_FRAME_MS) return false;
	// Backpressure: skip this frame rather than queue it behind speech.
	if (!c.link.canSendFrame()) return false;
	const size = videoFrameSize(c.el.videoWidth, c.el.videoHeight);
	if (!size || c.el.readyState < 2) return false;
	c.busy = true;
	c.lastAt = performance.now();
	try {
		await encodeAndSend(c, size, live);
	} catch {
		/* a frame that cannot be drawn or encoded is skipped */
	} finally {
		c.busy = false;
	}
	return true;
}

async function encodeAndSend(c: Capture, size: { width: number; height: number }, live: () => boolean): Promise<void> {
	if (c.canvas.width !== size.width || c.canvas.height !== size.height) { c.canvas.width = size.width; c.canvas.height = size.height; }
	const ctx = c.canvas.getContext('2d');
	if (!ctx) return;
	ctx.drawImage(c.el, 0, 0, size.width, size.height);
	let blob = await encode(c.canvas, c.quality);
	if (!live()) return;
	if (blob && blob.size > MAX_VIDEO_FRAME_BYTES) {
		c.quality = QUALITY_MIN;
		blob = await encode(c.canvas, c.quality);
		if (!live()) return;
	}
	if (!blob || blob.size > MAX_VIDEO_FRAME_BYTES) return;
	// Stay well under the limit; drift back up when there is room.
	if (blob.size > MAX_VIDEO_FRAME_BYTES * 0.8) c.quality = Math.max(QUALITY_MIN, c.quality - 0.08);
	else if (blob.size < MAX_VIDEO_FRAME_BYTES * 0.4) c.quality = Math.min(QUALITY_MAX, c.quality + 0.04);
	const data = await base64(blob);
	// Checked again right before the send, with nothing in between.
	if (!live()) return;
	// The socket closed under the share; the call reports the drop itself.
	if (c.link.frame(data) === 'closed') stopLocal(false);
}

/**
 * A `video` status from the call's current socket. The call controller passes
 * only statuses for engines that may offer video.
 */
export function applyVideoStatus(status: VoiceVideoStatus, from: VoiceVideoLink): void {
	if (link && from !== link) {
		// A new socket: nothing shared on the old one carries over.
		if (get(voiceVideoState).phase !== 'off') stopLocal(false, 'Video stopped when the call reconnected. Share again to continue.');
		pendingStops = 0;
	}
	link = from;
	const s = get(voiceVideoState);
	const active = s.phase === 'starting' || s.phase === 'sharing';
	const other = !!status.source && !!s.source && status.source !== s.source;
	switch (status.state) {
		case 'available':
			if (status.mode !== 'native') {
				// Not the model's own video: offered as unavailable, never as sight.
				if (s.phase !== 'off') stopLocal(true);
				patch({ offer: 'unavailable', reason: null });
				return;
			}
			patch({ offer: 'available', reason: null });
			// The server no longer takes our frames.
			if (s.phase === 'sharing' && !pendingStops && !other) stopLocal(false, 'Video stopped. The call continues.');
			return;
		case 'unavailable':
			if (s.phase !== 'off') stopLocal(true, 'Video is no longer available on this call. The call continues.');
			patch({ offer: 'unavailable', reason: status.message ?? null });
			return;
		case 'sharing':
			if (s.phase !== 'starting' || other || !capture) return;
			if (status.mode && status.mode !== 'native') {
				stopLocal(true);
				patch({ offer: 'unavailable', reason: null });
				return;
			}
			if (capture.confirm) { clearTimeout(capture.confirm); capture.confirm = null; }
			pendingStops = 0;
			patch({ phase: 'sharing' });
			return;
		case 'stopped':
			// The answer to our own stop (in order), or about a source we already left.
			if (pendingStops > 0) { pendingStops--; return; }
			if (other) return;
			if (active) stopLocal(false, status.message ?? 'Video stopped. The call continues.');
			return;
		case 'error':
			if (other) return;
			if (s.phase !== 'off') stopLocal(false, status.message ? `Video stopped: ${status.message}` : 'Video stopped after an error. The call continues.');
			else if (status.message) patch({ notice: `Video: ${status.message}` });
			return;
	}
}

/**
 * The call's socket closed, its provider is reconnecting, or the call ended:
 * sharing stops and video stays off until the server offers it again.
 */
export function endVideo(notice: string | null = null): void {
	const s = get(voiceVideoState);
	const wasActive = s.phase !== 'off';
	if (wasActive) stopLocal(true);
	token++;
	link = null;
	pendingStops = 0;
	// Provider renewal can send `stopped` before `reconnecting`. Keep the
	// existing stop notice through reconnect, but never across a hang-up.
	const keep = notice && !wasActive ? s.notice : notice;
	voiceVideoState.set({ ...INITIAL, notice: keep });
}

/** Clear a shown notice. */
export function dismissVideoNotice(): void {
	patch({ notice: null });
}
