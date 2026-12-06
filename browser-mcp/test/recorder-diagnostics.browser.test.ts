import { afterAll, beforeAll, expect, it as vitestIt } from "vitest";
import { existsSync } from "node:fs";
import { chromium, type Browser } from "playwright-core";
import { recorderSource } from "../src/recorder/driver.js";

const executablePath = process.env.CHROMIUM_PATH || [
  "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome-stable",
].find(existsSync);
// Windows has none of those paths: without CHROMIUM_PATH there is no browser, as in captcha.browser.test.ts.
const noBrowser = !executablePath && process.platform === "win32";
const it = noBrowser ? vitestIt.skip : vitestIt;
let browser: Browser;
beforeAll(async () => {
  if (noBrowser) return;
  browser = await chromium.launch({ executablePath, headless: true, args: ["--no-sandbox"] });
});
afterAll(async () => { await browser?.close(); });

it.each(["remove", "removeChild", "replaceChild", "innerHTML"])("captures a forced MessageArea ancestor remount via %s", async (method) => {
  const page = await browser.newPage();
  try {
    await page.setContent(`<main data-ui-state="chat" data-ui-mount="ChatView" data-ui-surface="active" data-ui-session="s:abc123" data-ui-messages="1">
      <section class="chat-column"><div data-ui-mount="MessageArea" style="height:100px">fixture prompt</div></section>
    </main>`);
    await page.evaluate(() => {
      const view = document.querySelector("main")!;
      (window as any).liveState = { showEmptyHero: false, isEmptyState: false, chatSurface: "active",
        presentedSurface: "active", transcriptSurface: "active", mirrorWaiting: false,
        voiceCallActive: false, session: "s:abc123", transcriptSession: "s:abc123", messages: 1, transcriptMessages: 1,
        prompt: "private text must never be copied" };
      (view as any).__flightRecorderState = () => ({ ...(window as any).liveState });
      (window as any).originalRemove = Element.prototype.remove;
      (window as any).originalRemoveChild = Node.prototype.removeChild;
    });
    await page.evaluate(recorderSource());
    // Injection alone is inert; start is the only switch.
    expect(await page.evaluate(() => Element.prototype.remove === (window as any).originalRemove)).toBe(true);
    await page.evaluate(() => (window as any).__flightRecorder.start({ persist: false }));
    await page.waitForFunction(() => (window as any).__flightRecorder.snapshot().stats.paintedSamples > 0, undefined, { timeout: 5000 });
    await page.evaluate((method) => {
      const view = document.querySelector("main")!;
      const column = view.querySelector("section")!;
      (window as any).liveState.showEmptyHero = true;
      (window as any).liveState.isEmptyState = true;
      if (method === "remove") {
        // A bare sourceURL must not leak its private directories into the stack.
        new Function("column", "column.remove();\n//# sourceURL=/home/bob/client/probe.js")(column);
      }
      else if (method === "removeChild") view.removeChild(column);
      else if (method === "replaceChild") view.replaceChild(document.createComment("gap"), column);
      else view.innerHTML = ""; // unpatched API: observer fallback must identify the removed ancestor
      // No rAF signature can see this reversal: the synchronous getter must.
      (window as any).liveState.showEmptyHero = false;
      (window as any).liveState.isEmptyState = false;
      (window as any).removedColumn = column;
    }, method);
    // Keep the gap open until the observation under test, not an assumed frame deadline.
    await page.waitForFunction(() => (window as any).__flightRecorder.snapshot().timeline.some(
      (e: any) => e.message === "MessageArea gap at pre-paint"
    ), undefined, { timeout: 5000 });
    await page.evaluate(() => document.querySelector("main")!.append((window as any).removedColumn));
    await page.waitForFunction(() => (window as any).__flightRecorder.snapshot().timeline.some(
      (e: any) => e.kind === "mount" && e.op === "mount"
    ), undefined, { timeout: 5000 });
    const rec = await page.evaluate(() => (window as any).__flightRecorder.stop());
    expect(rec.anomalies.filter((a: any) => a.kind === "remount")).toMatchObject([{ name: "MessageArea" }]);
    const mounts = rec.timeline.filter((e: any) => e.kind === "mount" && e.name === "MessageArea");
    const gone = mounts[0].diagnostic;
    const back = mounts[1].diagnostic;
    expect(gone.removed).toBe("section.chat-column");
    expect(gone.parent).toBe("main[ChatView]");
    expect(gone.source).toBe(method === "innerHTML" ? "MutationObserver (no synchronous stack)" : method);
    if (method === "innerHTML") expect(gone.state).toBeUndefined();
    else expect(gone.state).toMatchObject({ showEmptyHero: true, messages: "1", session: "s:abc123" });
    if (method !== "innerHTML") expect(gone.stack).toMatch(/<anonymous>:\d+:\d+/);
    if (method === "remove") {
      expect(gone.stack).toMatch(/probe\.js:\d+:\d+/);
      expect(gone.stack).not.toContain("/home/bob/client");
    }
    expect(gone.observed.showEmptyHero).toBe(false);
    expect(gone.visibility).toMatchObject({ document: "visible", messageAreas: 0, visibleMessageAreas: 0 });
    expect(back.state).toBeUndefined();
    expect(back.observed.showEmptyHero).toBe(false);
    expect(back.node).toBe(gone.node);
    expect(rec.anomalies.filter((a: any) => a.kind === "remount")).toHaveLength(1);
    expect(back.visibility.visibleMessageAreas).toBe(1);
    const gap = rec.timeline.find((e: any) => e.kind === "note" && e.message === "MessageArea gap at pre-paint");
    expect(gap.diagnostic.visibility.messageAreas).toBe(0);
    expect(rec.stats.internalErrors).toBe(0);
    expect(rec.text).toContain('"removed":"section.chat-column"');
    expect(JSON.stringify(rec)).not.toContain("private text");
    expect(JSON.stringify(rec)).not.toContain("fixture prompt");
    expect(await page.evaluate(() => Element.prototype.remove === (window as any).originalRemove && Node.prototype.removeChild === (window as any).originalRemoveChild)).toBe(true);
    if (method === "remove") console.log("Forced remount evidence:\n" + rec.text);
  } finally { await page.close(); }
});

it.each(["return", "throw"])("preserves native %s when error reporting stops the recording", async (mode) => {
  const page = await browser.newPage();
  try {
    await page.setContent('<main data-ui-state="chat"><div data-ui-mount="MessageArea"></div></main>');
    await page.evaluate(recorderSource());
    const outcome = await page.evaluate((mode) => {
      const view = document.querySelector("main")!;
      const area = view.firstChild!;
      (view as any).__flightRecorderState = () => {
        throw { get message() {
          (window as any).stopped = (window as any).__flightRecorder.stop();
          throw new Error("message getter stopped the recorder");
        } };
      };
      (window as any).__flightRecorder.start({ persist: false });
      let value: boolean | string;
      try { value = (mode === "return" ? view : document.createElement("aside")).removeChild(area) === area; }
      catch (error) { value = (error as DOMException).name; }
      return { value, connected: area.isConnected, stopped: (window as any).stopped.ok, recording: (window as any).__flightRecorder.peek().recording };
    }, mode);
    expect(outcome).toEqual({ value: mode === "return" ? true : "NotFoundError", connected: mode !== "return", stopped: true, recording: false });
  } finally { await page.close(); }
});

it("does not attribute an old fetch completion to a restarted recording", async () => {
  const page = await browser.newPage();
  try {
    await page.setContent('<main data-ui-state="chat"></main>');
    await page.evaluate(() => { window.fetch = () => new Promise((resolve) => { (window as any).finishFetch = resolve; }); });
    await page.evaluate(recorderSource());
    const rec = await page.evaluate(async () => {
      const api = (window as any).__flightRecorder;
      api.start({ id: "old", persist: false });
      const pending = fetch("/fixture");
      api.start({ id: "new", restart: true, persist: false });
      (window as any).finishFetch(new Response("fixture", { status: 503 }));
      await pending;
      return api.stop();
    });
    expect(rec.id).toBe("new");
    expect(rec.stats.failedRequests).toBe(0);
    expect(rec.timeline.filter((e: any) => e.kind === "request")).toEqual([]);
  } finally { await page.close(); }
});

