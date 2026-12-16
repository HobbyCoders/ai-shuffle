import { existsSync } from "node:fs";
import { chromium, type Browser, type Page } from "playwright-core";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { BrowserManager } from "../src/browser.js";
import { Session } from "../src/session.js";
import { TOOL_MAP } from "../src/tools/index.js";
import { BrowserWorkspace } from "../src/workspace.js";

const executablePath = process.env.CHROMIUM_PATH || [
  "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome-stable",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
].find(path => existsSync(path));

// Record real WebM blobs in Chromium. The player only sees the file, never
// the generating oscillator/canvas or a live MediaStream.
async function makeMedia() {
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d")!;
  const audio = new AudioContext();
  await audio.resume();
  const tone = audio.createOscillator();
  const sink = audio.createMediaStreamDestination();
  tone.frequency.value = 440;
  tone.connect(sink);
  tone.start();
  const frames = canvas.captureStream(15);
  const streams = [new MediaStream([...frames.getTracks(), ...sink.stream.getTracks()]), frames, sink.stream];
  const clips = streams.map(stream => {
    const recorder = new MediaRecorder(stream);
    const url = new Promise<string>(resolve => {
      recorder.ondataavailable = e => resolve(URL.createObjectURL(e.data));
    });
    recorder.start();
    return { recorder, url };
  });
  for (let i = 0; i < 40; i++) {
    ctx.fillStyle = `rgb(${i * 6},0,100)`;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    await new Promise(resolve => setTimeout(resolve, 80));
  }
  clips.forEach(c => c.recorder.stop());
  const urls = await Promise.all(clips.map(c => c.url));
  tone.stop();
  frames.getTracks().forEach(t => t.stop());
  await audio.close();
  return urls;
}

describe.skipIf(!executablePath)("browser_watch on synthetic playback", () => {
  let browser: Browser, page: Page, session: Session, urls: string[];
  beforeAll(async () => {
    browser = await chromium.launch({ executablePath });
    session = new Session({ newPage: () => browser.newPage() } as unknown as BrowserManager);
    page = await session.ensurePage();
    await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: "<!doctype html><body>" }));
    await page.goto("https://fixture.test/");
    urls = await page.evaluate(makeMedia);
  }, 20000);
  afterAll(async () => { await browser?.close(); });

  async function play(index = 0) {
    await page.evaluate(async ({ url, audio }) => {
      const media = document.createElement(audio ? "audio" : "video");
      document.body.replaceChildren(media);
      media.controls = true;
      media.src = url;
      await media.play();
      const track = media.addTextTrack("captions");
      track.mode = "showing";
      track.addCue(new VTTCue(0, 3, "test cue"));
    }, { url: urls[index], audio: index === 2 });
  }
  async function watch(seconds = 1) {
    const { content } = await session.runAgentExclusive(() => TOOL_MAP.get("browser_watch")!.run(session, { seconds }));
    const body = JSON.parse(String(content[0].text));
    const frames = content.filter(c => c.type === "image");
    const sound = content.find(c => c.type === "audio");
    return { body, frames, sound };
  }

  it("returns distinct timed JPEGs and the 440 Hz tone as 24 kHz mono signed little-endian PCM", async () => {
    await play();
    const { body, frames, sound } = await watch(2);
    expect(body).toMatchObject({ ok: true, sample_rate: 24000 });
    expect(body.frame_times_s).toHaveLength(frames.length);
    expect(body.frame_times_s[1]).toBeGreaterThan(body.frame_times_s[0]);
    expect(frames.every(f => f.mimeType === "image/jpeg" && f.data.startsWith("/9j/"))).toBe(true);
    expect(frames[0].data !== frames[1].data).toBe(true);
    expect(sound?.mimeType).toBe("audio/pcm");
    const pcm = Buffer.from(sound!.data, "base64");
    expect(pcm.length).toBeGreaterThan(72000);
    expect(pcm.length).toBeLessThanOrEqual(96000);
    let crossings = 0;
    for (let i = 2; i < pcm.length; i += 2) {
      if (pcm.readInt16LE(i - 2) < 0 && pcm.readInt16LE(i) >= 0) crossings++;
    }
    expect(Math.abs(crossings * 48000 / pcm.length - 440)).toBeLessThan(35);
    expect(await page.locator("video").evaluate(v => (v as HTMLVideoElement).paused)).toBe(false);
  });

  it("returns sound without images for an audio player", async () => {
    await play(2);
    const { body, frames, sound } = await watch();
    expect(body).toMatchObject({ ok: true, frame_times_s: [], sample_rate: 24000 });
    expect(frames.length).toBe(0);
    expect(sound?.mimeType).toBe("audio/pcm");
  });

  it("keeps frames and active captions without an audio track", async () => {
    await play(1);
    const { body, frames, sound } = await watch();
    expect(body).toMatchObject({ ok: true, captions: ["[0s] test cue"], audio_unavailable: "No audio track." });
    expect(frames.length).toBeGreaterThan(0);
    expect(!!sound).toBe(false);
  });

  it("reports paused and ended playback without starting the player", async () => {
    await play();
    await page.evaluate(() => document.querySelector("video")!.pause());
    const paused = await watch(12);
    expect(paused.body).toMatchObject({ stopped: "paused", audio_unavailable: "Playback paused." });
    expect(paused.frames.length).toBe(1);
    await page.evaluate(async () => {
      const video = document.querySelector("video")!;
      if (!video.paused) throw new Error("Playback was restarted");
      video.playbackRate = 4;
      await video.play();
    });
    const ended = await watch(12);
    expect(ended.body.stopped).toBe("ended");
    expect(await page.evaluate(() => document.querySelector("video")!.ended)).toBe(true);
  }, 6000);

  it("rejects a hidden or covered player even if the page overrides DOM APIs", async () => {
    await play();
    await page.evaluate(() => {
      const video = document.querySelector("video")!;
      video.style.opacity = "0";
      video.checkVisibility = () => true;
      document.elementFromPoint = () => video;
    });
    expect((await watch()).body.code).toBe("media_unavailable");
    await page.evaluate(() => {
      document.querySelector("video")!.style.opacity = "1";
      const cover = document.createElement("div");
      cover.style.cssText = "position:fixed;inset:0;background:white";
      document.body.append(cover);
    });
    expect((await watch()).body.code).toBe("media_unavailable");
    await page.evaluate(() => Reflect.deleteProperty(document, "elementFromPoint"));
  });

  it("does not read a cross-origin file even when CORS allows it", async () => {
    const bytes = await page.evaluate(async url => Array.from(new Uint8Array(await (await fetch(url)).arrayBuffer())), urls[0]);
    await page.route("https://other.test/movie", route => route.fulfill({
      contentType: "video/webm", headers: { "Access-Control-Allow-Origin": "*" }, body: Buffer.from(bytes),
    }));
    await page.evaluate(async () => {
      const video = document.createElement("video");
      document.body.replaceChildren(video);
      video.crossOrigin = "anonymous";
      video.src = "https://other.test/movie";
      await video.play();
    });
    const { body, frames, sound } = await watch();
    expect(body.error).toContain("same-origin");
    expect(frames.length).toBe(0);
    expect(!!sound).toBe(false);
  });

  it("refuses a live srcObject even on the visible player", async () => {
    await page.evaluate(async () => {
      const video = document.createElement("video");
      document.body.replaceChildren(video);
      const canvas = document.createElement("canvas");
      video.srcObject = canvas.captureStream(10);
      canvas.getContext("2d")!.fillRect(0, 0, 100, 100);
      await video.play();
    });
    const { body, frames, sound } = await watch();
    expect(body.error).toContain("Live device streams are excluded");
    expect(frames.length).toBe(0);
    expect(!!sound).toBe(false);
    await page.evaluate(() => {
      const stream = document.querySelector("video")!.srcObject as MediaStream;
      stream.getTracks().forEach(track => track.stop());
    });
  });

  it("discards a clip if the player is hidden mid-call", async () => {
    await play();
    const watching = watch(2);
    await page.evaluate(() => new Promise<void>(done => setTimeout(() => {
      document.querySelector("video")!.hidden = true;
      done();
    }, 300)));
    const { body, frames, sound } = await watching;
    expect(body.code).toBe("media_unavailable");
    expect(frames.length).toBe(0);
    expect(!!sound).toBe(false);
  });

  it("drops the partial clip when a viewer requests control mid-call", async () => {
    await play();
    const workspace = new BrowserWorkspace(session);
    try {
      const watching = watch(12);
      await new Promise(resolve => setTimeout(resolve, 300));
      const takeover = workspace.receive({
        id: "a", op: "takeover", runtime_id: workspace.runtimeId, tab_id: null,
        viewer_id: "viewer", args: {}, expires_at: Date.now() + 30000,
      });
      const { body, frames, sound } = await watching;
      expect(body.code).toBe("human_control");
      expect(frames.length).toBe(0);
      expect(!!sound).toBe(false);
      expect((await takeover).ok).toBe(true);
      await expect(watch()).rejects.toThrow(/human_control/);
    } finally {
      workspace.stop();
      session.agentAdmission = session.workspaceStatus = session.onWorkspaceChange = undefined;
    }
  }, 4000);
});
