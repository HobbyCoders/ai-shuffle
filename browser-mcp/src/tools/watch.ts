import { raceWithTimeout, type Session } from "../session.js";
import { errorResult, jsonResult, type McpToolResult } from "./result.js";

type Clip = {
  error?: string;
  frames?: string[];
  pcm?: string;
  [key: string]: unknown;
};

/** Runs in an isolated world on the top document. Keep the player and the
 * capture graph private, including from page overrides of media/DOM APIs.
 * No URL input, fetching, device capture, seeking or playback changes. */
function beginWatch(seconds: number): (abort?: boolean) => Clip | null {
  function visible(m: HTMLMediaElement): boolean {
    if (document.hidden || !m.isConnected || !m.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    const r = m.getBoundingClientRect();
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    return r.width >= 32 && r.height >= 16 && document.elementFromPoint(x, y) === m;
  }
  const elements = document.querySelectorAll<HTMLMediaElement>("video,audio");
  if (elements.length > 64) return () => ({ error: "Too many players. Open the video on its own page." });
  const players = Array.from(elements).filter(visible);
  const playing = players.filter(p => !p.paused && !p.ended);
  const media = playing[0] ?? players[0];
  if (!media) return () => ({ error: "No visible video or audio player in the main document." });
  if (playing.length > 1) return () => ({ error: "More than one visible player is playing. Pause the others first." });
  const src = media.currentSrc;
  if (media.mediaKeys || media.srcObject || !src || location.origin === "null" ||
      !["https:", "http:"].includes(location.protocol) || new URL(src).origin !== location.origin) {
    return () => ({ error: "Only loaded, unprotected same-origin media is supported. Live device streams are excluded." });
  }

  const start = media.currentTime;
  const rate = media.playbackRate;
  const started = performance.now();
  const frames: string[] = [], times: number[] = [];
  const captions = new Set<string>();
  let videoReason: string | undefined;
  let audioReason: string | undefined;
  let stream: MediaStream | undefined;
  let context: AudioContext | undefined;
  let processor: ScriptProcessorNode | undefined;
  let result: Clip | null = null;
  const pcm = new DataView(new ArrayBuffer(Math.floor(seconds * 24000) * 2));
  let samples = 0, audible = false;
  const round = (t: number) => Math.round(t * 1000) / 1000;

  function observe() {
    for (let t = 0; t < Math.min(media.textTracks.length, 8); t++) {
      const track = media.textTracks[t];
      if (track.mode !== "showing" || !["subtitles", "captions"].includes(track.kind)) continue;
      const cues = track.activeCues;
      for (let i = 0; cues && i < Math.min(cues.length, 8) && captions.size < 16; i++) {
        const cue = cues[i];
        if (cue instanceof VTTCue) captions.add(`[${round(cue.startTime)}s] ${cue.text.slice(0, 240)}`);
      }
    }
    if (!(media instanceof HTMLVideoElement) || videoReason || !media.videoWidth || frames.length >= 6 ||
        performance.now() - started < frames.length * Math.max(1000, seconds * 1000 / 6)) return;
    try {
      const canvas = document.createElement("canvas");
      const scale = Math.min(1, 640 / Math.max(media.videoWidth, media.videoHeight));
      canvas.width = Math.max(1, Math.round(media.videoWidth * scale));
      canvas.height = Math.max(1, Math.round(media.videoHeight * scale));
      const time = media.currentTime;
      canvas.getContext("2d")!.drawImage(media, 0, 0, canvas.width, canvas.height);
      const jpeg = canvas.toDataURL("image/jpeg", 0.75).split(",")[1];
      if (!jpeg || jpeg.length > 512000) throw new Error();
      frames.push(jpeg);
      times.push(round(time));
    } catch { videoReason = "Video frame unavailable or protected."; }
  }

  function finish(reason?: string, error?: string) {
    if (result) return;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", cancel);
    window.removeEventListener("pagehide", cancel);
    media.removeEventListener("seeking", cancel);
    media.removeEventListener("emptied", cancel);
    if (processor) { processor.onaudioprocess = null; processor.disconnect(); }
    stream?.getTracks().forEach(t => t.stop());
    void context?.close().catch(() => {});
    if (error) { result = { error }; return; }
    let bytes = "";
    if (audible && reason !== "stalled") {
      const data = new Uint8Array(pcm.buffer, 0, samples * 2);
      for (let i = 0; i < data.length; i += 8192) bytes += String.fromCharCode(...data.subarray(i, i + 8192));
    }
    result = {
      start_s: round(start), end_s: round(media.currentTime), playback_rate: rate, stopped: reason,
      frames, frame_times_s: times, video_unavailable: videoReason, captions: [...captions],
      ...(bytes ? { pcm: btoa(bytes), sample_rate: 24000, audio_seconds: round(samples / 24000) } :
        { audio_unavailable: audioReason ?? (samples ? "Silent audio." : "No audio samples during playback.") }),
    };
  }
  function cancel() { finish(undefined, "Playback changed or the player is no longer visible. Observe again."); }
  function check() {
    if (!visible(media) || media.currentSrc !== src || media.mediaKeys || media.srcObject ||
        media.seeking || media.playbackRate !== rate) { cancel(); return; }
    observe();
    if (media.paused || media.ended || media.error || !rate) {
      const state = media.ended ? "ended" : media.error ? "failed" : "paused";
      audioReason = `Playback ${state}.`;
      finish(state);
    }
  }
  const timer = setTimeout(() => {
    check();
    if (!result && media.currentTime === start) {
      audioReason = "Playback did not advance.";
      finish("stalled");
    } else finish();
  }, seconds * 1000);
  check();
  if (!result) {
    document.addEventListener("visibilitychange", cancel);
    window.addEventListener("pagehide", cancel);
    media.addEventListener("seeking", cancel);
    media.addEventListener("emptied", cancel);
    try {
      // Unlike createMediaElementSource, captureStream leaves the player's
      // output path alone. Only read the audio track; never play a second copy.
      stream = (media as HTMLMediaElement & { captureStream(): MediaStream }).captureStream();
      stream.getVideoTracks().forEach(t => t.stop());
      const track = stream.getAudioTracks()[0];
      if (!track) audioReason = "No audio track.";
      else {
        context = new AudioContext({ sampleRate: 24000 });
        const source = context.createMediaStreamSource(new MediaStream([track]));
        // Request mono downmix and resampling from Web Audio. A script processor
        // needs no page script URL, worklet module or change to the page CSP.
        processor = context.createScriptProcessor(1024, 1, 1);
        processor.onaudioprocess = event => {
          if (result) return;
          const channel = event.inputBuffer.getChannelData(0);
          for (let i = 0; i < channel.length && samples * 2 < pcm.byteLength; i++) {
            const v = Math.round(Math.min(32767, Math.max(-32768, channel[i] * 32768)));
            if (v) audible = true;
            pcm.setInt16(2 * samples++, v, true);
          }
        };
        source.connect(processor).connect(context.destination);
        void context.resume().catch(() => { audioReason = "Browser blocked audio capture."; });
      }
    } catch { audioReason = "Browser could not capture this audio track."; }
  }
  return abort => {
    if (!result) {
      if (abort) cancel();
      else check();
    }
    return result;
  };
}

export async function runWatch(session: Session, input: Record<string, unknown>): Promise<McpToolResult> {
  const seconds = input.seconds ?? 6;
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 1 || seconds > 12) {
    return errorResult("invalid_input: seconds must be between 1 and 12.");
  }
  const tab = session.currentTabId();
  if (!tab) return errorResult("media_unavailable: Open the page with the player first.");
  const cdp = await session.currentCDP();
  const deadline = Date.now() + seconds * 1000 + 3000;
  const bound = <T>(job: Promise<T>) => raceWithTimeout(job, Math.min(2000, deadline - Date.now()), "watch timeout");
  let objectId: string | undefined;
  function interrupted() {
    try { session.agentAdmission?.(); }
    catch { return errorResult("human_control: Viewer control requested. Watch cancelled."); }
    if (session.currentTabId() !== tab || session.pendingDialog) return errorResult("media_unavailable: Tab changed or dialog opened.");
  }
  try {
    const { frameTree } = await bound(cdp.send("Page.getFrameTree"));
    const { executionContextId } = await bound(cdp.send("Page.createIsolatedWorld", {
      frameId: frameTree.frame.id, worldName: "browser_watch",
    }));
    const stop = interrupted();
    if (stop) return stop;
    const init = await bound(cdp.send("Runtime.evaluate", {
      contextId: executionContextId, expression: `(${beginWatch})(${seconds})`, silent: true,
    }));
    objectId = init.result.objectId;
    if (!objectId || init.exceptionDetails) throw new Error();
    // Re-check admission while the workspace lock is held. A viewer can
    // request takeover before its queued command is allowed to run.
    while (Date.now() < deadline) {
      const cancelled = interrupted();
      if (cancelled) return cancelled;
      const tick = await bound(cdp.send("Runtime.callFunctionOn", {
        objectId, functionDeclaration: "function() { return this(); }", returnByValue: true, silent: true,
      }));
      if (tick.exceptionDetails) throw new Error();
      const clip = tick.result.value as Clip | null;
      if (clip) {
        const stopped = interrupted();
        if (stopped) return stopped;
        const { frames, pcm, error, ...metadata } = clip;
        if (error) return errorResult(`media_unavailable: ${error}`);
        const response = jsonResult({ ok: true, ...metadata });
        for (const data of frames ?? []) response.content.push({ type: "image", mimeType: "image/jpeg", data });
        if (pcm) response.content.push({ type: "audio", mimeType: "audio/pcm", data: pcm });
        return response;
      }
      await new Promise(resolve => setTimeout(resolve, 100));
    }
  } catch { /* Do not echo CDP errors, page data or URLs. */ }
  finally {
    if (objectId) {
      // Stop before releasing the agent lock, especially on viewer takeover.
      // The in-page timer also tears down a disconnected or stalled call.
      await raceWithTimeout(cdp.send("Runtime.callFunctionOn", {
        objectId, functionDeclaration: "function() { this(true); }", silent: true,
      }), 500, "watch cleanup timeout").catch(() => {});
      void cdp.send("Runtime.releaseObject", { objectId }).catch(() => {});
    }
  }
  return errorResult("media_unavailable: The page changed, stopped responding or did not support capture.");
}
