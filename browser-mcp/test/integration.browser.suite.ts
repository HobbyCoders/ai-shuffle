/**
 * Optional integration test. Gated: it only runs when a system Chromium/Chrome
 * is discoverable. It launches that browser headless with a remote-debugging
 * port, connects over CDP exactly as the server does, and drives the core tools
 * against a static fixture. When no browser is found the whole suite is skipped
 * so `npm test` stays green in browser-less CI.
 *
 * Not a test file itself: integration.browser.<k>.test.ts each run one part
 * of it (integration-part.ts), so Vitest's workers share the suite.
 */

import { expect, onTestFailed, vi } from "vitest";
import { describe, it, beforeAll, afterAll, beforeEach, afterEach, rootDescribeSkipIf } from "./integration-part.js";
import { spawn, execSync, type ChildProcess } from "node:child_process";
import { createServer } from "node:net";
import { createServer as createHttpServer, type Server as HttpServer } from "node:http";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import type { Page } from "playwright-core";

import { stopBrowser } from "./browser-process.js";
import { renderSnapshot as reference, withoutDecoration } from "./fixtures/snapshot-reference.js";
import { BrowserManager } from "../src/browser.js";
import { compilePolicy } from "../src/ssrf.js";
import { Session, raceWithTimeout } from "../src/session.js";
import { renderSnapshot } from "../src/snapshot.js";
import { runNavigate } from "../src/tools/navigate.js";
import { runSnapshot } from "../src/tools/snapshot.js";
import { runAct, type ActInput } from "../src/tools/act.js";
import { runScreenshot } from "../src/tools/screenshot.js";
import { runFind } from "../src/tools/find.js";
import { runReadText } from "../src/tools/read_text.js";
import { runEval } from "../src/tools/eval.js";
import { runNetwork } from "../src/tools/network.js";
import { runTabs } from "../src/tools/tabs.js";
import { runResize } from "../src/tools/resize.js";
import { runUpload } from "../src/tools/upload.js";
import { runBatch } from "../src/tools/batch.js";
import { TOOL_MAP } from "../src/tools/index.js";
import type { McpToolResult } from "../src/tools/result.js";
import { observationRootStatus } from "../src/tools/observation_scope.js";
import { BrowserWorkspace } from "../src/workspace.js";
import { runWait } from "../src/tools/wait.js";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const NET_BODY_MARKER = "net-body-marker-12345";
/** HOLD_MS: how long /review/hold waits, at most, before it answers by itself. */
const HOLD_MS = 5000;
/**
 * The ref-action budget the blocked-page key tests run under
 * (setRefActionTimeoutForTests). Each of them waits a budget out, so the 2s
 * product budget would cost the CI step 2s a test.
 */
const BLOCKED_BUDGET_MS = 500;
/** Answers the /review/hold request a page is blocked on (a synchronous XHR). */
let answerHold: (() => void) | undefined;

/** Small HTTP app: an HTML page that logs to the console and fetches JSON. */
function startHttpApp(): Promise<{ server: HttpServer; url: string; holdHistoryStream: () => { request: Promise<void>; release: () => void } }> {
  // Gate the response, not a wall-clock delay: CI can take arbitrarily long to
  // dispatch history navigation, and modern Chromium caches no-store pages.
  let streamGate: { requested: () => void; released: Promise<void> } | undefined;
  function holdHistoryStream() {
    let requested!: () => void, release!: () => void;
    const request = new Promise<void>(resolve => { requested = resolve; });
    const released = new Promise<void>(resolve => { release = resolve; });
    streamGate = { requested, released };
    return { request, release: () => { streamGate = undefined; release(); } };
  }
  const html = `<!doctype html><html><head><title>net fixture</title></head>
<body><main><p id="out">pending</p></main>
<script>
console.log("http-fixture-log hi");
fetch("/api/data").then(r=>r.json()).then(d=>{document.getElementById("out").textContent=JSON.stringify(d);});
</script></body></html>`;
  const server = createHttpServer((req, res) => {
    if (req.url?.startsWith("/review/")) {
      const url = new URL(req.url, "http://fixture.test");
      if (url.pathname === "/review/history-stream") {
        res.writeHead(200, { "content-type": "text/html", "cache-control": "no-store" });
        const gate = streamGate;
        streamGate = undefined;
        res.write('<!doctype html><title>Streamed history</title><p>Early prose</p><script>window.persisted=false;addEventListener("pageshow",e=>window.persisted=e.persisted)</script>' + " ".repeat(2048));
        gate?.requested();
        void (gate?.released ?? Promise.resolve()).then(() => res.end('<button>Late streamed button</button><p>Stream finished</p>'));
        return;
      }
      if (url.pathname === "/review/hold") {
        // Held until the test answers it. The fallback answer keeps a page
        // whose action never returns from hanging the suite.
        const answer = () => { clearTimeout(fallback); if (answerHold === answer) answerHold = undefined; res.writeHead(200, { "content-type": "text/plain" }); res.end("ok"); };
        const fallback = setTimeout(answer, HOLD_MS);
        answerHold = answer;
        return;
      }
      if (url.pathname === "/review/nested-parent") {
        const child = new URL("/observation-text?text=DeepReachableMarker", `http://${req.headers.host}`).href;
        res.writeHead(200, { "content-type": "text/html" });
        res.end(`<p>Parent prose</p>${url.searchParams.has("tall") ? '<div style="height:2000px"></div>' : ""}<iframe src="${child}"></iframe>`);
        return;
      }
      const pages: Record<string, string> = {
        "/review/history-a": '<title>History A</title><button>History A</button><p id="clock">Clock</p><script>window.restores=0;addEventListener("pageshow",e=>{if(e.persisted)window.restores++});setInterval(()=>clock.textContent=String(Date.now()),100)</script>',
        "/review/history-b": '<title>History B</title><button>History B</button><script>window.restores=0;addEventListener("pageshow",e=>{if(e.persisted)window.restores++})</script>',
        "/review/single": '<title>Single</title><label>Size<select><option value="s">Small</option><option value="m">Medium</option></select></label>',
        "/review/repeated": '<title>Repeated</title><main aria-label="Repeated">' + '<button>Same</button>'.repeat(20) + '</main>',
        "/review/jsredir": '<title>Redirect</title><p>Redirecting</p><script>setTimeout(()=>location.href="/review/single",5)</script>',
        "/review/reload": '<title>Reload</title><form method="post" action="/review/reload"><button>Save</button></form>',
        "/review/slowreload": '<title>Reload</title><form method="post" action="/review/slowreload"><button>Save</button></form>',
        "/review/stalledreload": '<title>Reload</title><form method="post" action="/review/stalledreload"><button>Save</button></form>',
        "/review/latereload": '<title>Reload</title><button onclick="setTimeout(()=>location.reload(),400)">Later</button>',
        "/review/slowpage": '<title>Slow page</title><p>Slow page</p>',
      };
      let html = pages[url.pathname];
      if (url.pathname === "/review/loading") {
        const media: Record<string, string> = {
          svg: '<svg width="20" height="20"><circle r="5" cx="10" cy="10"></circle></svg>',
          img: '<img width="20" height="20" alt="" src="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22/%3E">',
          canvas: '<canvas width="20" height="20"></canvas>',
          hidden: '<button hidden>Hidden control</button>',
          spinner: '<svg width="20" height="20"><circle r="5" cx="10" cy="10"></circle></svg>',
        };
        const kind = url.searchParams.get("kind")!;
        html = `<title>Loading app</title><main id="root">${media[kind] ?? ""}${kind === "spinner" ? "" : "Loading your dashboard…"}</main><script>setTimeout(()=>root.innerHTML='<button>Hydrated</button>',600)</script>`;
      }
      const send = () => { res.writeHead(200, { "content-type": "text/html" }); res.end(html ?? "not found"); };
      if (url.pathname === "/review/slowreload" && req.method === "POST") setTimeout(send, 400);
      // Answered after the 2s ref-action budget: the click lands long before the reload.
      else if (url.pathname === "/review/stalledreload" && req.method === "POST") setTimeout(send, 2500);
      // Answered after the shortened ref-action budget its test runs under.
      else if (url.pathname === "/review/slowpage") setTimeout(send, BLOCKED_BUDGET_MS + 500);
      else send();
      return;
    }
    if (req.url === "/action-late" || req.url === "/action-pending") {
      setTimeout(() => { res.writeHead(200, { "content-type": "text/html" }); res.end('<button>Network result</button>'.repeat(15)); }, req.url === "/action-late" ? 700 : 2200);
      return;
    }
    if (req.url === "/never-observation") return; // deliberately no headers/body
    if (req.url === "/bodyless.svg") {
      res.writeHead(200, { "content-type": "image/svg+xml" });
      res.end('<svg xmlns="http://www.w3.org/2000/svg"><text>SVG text</text></svg>');
      return;
    }
    if (req.url?.startsWith("/observation-text?")) {
      res.writeHead(200, { "content-type": "text/html" });
      res.end(`<p>${new URL(req.url, "http://fixture").searchParams.get("text")}</p>`);
      return;
    }
    if (req.url === "/inner-observation") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end('<p id="cross">Cross frame text</p>');
      return;
    }
    if (req.url === "/delayed-hydration") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end('<title>Loading app</title><main id="app">Loading...</main><script>fetch("/hydrate").then(r=>r.text()).then(html=>document.getElementById("app").innerHTML=html)</script>');
      return;
    }
    if (req.url === "/hydrate") {
      setTimeout(() => { res.writeHead(200, { "content-type": "text/html" }); res.end('<button>Hydrated control</button>'); }, 350);
      return;
    }
    if (req.url === "/blank-app" || req.url === "/canvas-app" || req.url === "/prose-app") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end('<title>App</title><body>' + (req.url === "/blank-app" ? '<script>throw new Error("mount failed")</script>' : req.url === "/canvas-app" ? '<canvas width="100" height="100"></canvas>' : '<p>This page contains plain prose without any actionable controls.</p>') + '</body>');
      return;
    }
    if (req.url === "/auth-redirect") {
      res.writeHead(302, { location: `http://localhost:${req.headers.host!.split(":").pop()}/login` });
      res.end();
      return;
    }
    if (req.url === "/login") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end('<title>Sign in</title><button>Sign in</button>');
      return;
    }
    if (req.url === "/stream-page") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end('<title>stream</title><p>streaming</p><script>fetch("/stream").then(r => r.body.getReader().read())</script>');
      return;
    }
    if (req.url === "/stream") {
      // An event stream that never ends: headers and one event, then silence.
      res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache" });
      res.write("data: first\n\n");
      return;
    }
    if (req.url === "/menu-next") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end("<!doctype html><title>Next page</title>");
      return;
    }
    if (req.url === "/menu") {
      res.writeHead(200, { "content-type": "text/html" });
      res.end(`<!doctype html><title>More menu fixture</title>
        <button aria-haspopup="menu" aria-expanded="false" id="more">More</button>
        <div id="popup"></div><main id="docs" hidden><h1>Docs</h1>
          <a href="/menu-next">Next page</a></main>
        <script>
          document.getElementById("more").onclick = () => {
            document.getElementById("more").setAttribute("aria-expanded", "true");
            document.getElementById("popup").innerHTML =
              '<div role="menu" aria-label="More workspace destinations">' +
              '<button role="menuitem" id="docs-item"><span>Docs</span></button></div>';
            document.getElementById("docs-item").onclick = () => {
              document.getElementById("popup").replaceChildren();
              document.getElementById("more").setAttribute("aria-expanded", "false");
              document.getElementById("docs").hidden = false;
            };
          };
        </script>`);
      return;
    }
    if (req.url === "/api/data") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ marker: NET_BODY_MARKER }));
      return;
    }
    res.writeHead(200, { "content-type": "text/html" });
    res.end(html);
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      const port = addr && typeof addr === "object" ? addr.port : 0;
      resolve({ server, url: `http://127.0.0.1:${port}/`, holdHistoryStream });
    });
  });
}

const delay = (ms: number) => new Promise((r) => setTimeout(r, ms));

// setContent/load and a style write do not wait for a rendering opportunity.
// Geometry fixtures must reach a rendered frame before exercising the reader's
// deliberately bounded IntersectionObserver path (not a sleep or an IO retry).
async function renderFixture(page: Page): Promise<void> {
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
}

function findBrowser(): string | null {
  if (process.env.CHROMIUM_PATH) return process.env.CHROMIUM_PATH;
  if (process.platform === "win32") {
    for (const base of [process.env.PROGRAMFILES, process.env["PROGRAMFILES(X86)"], process.env.LOCALAPPDATA]) {
      if (!base) continue;
      for (const relative of ["Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"]) {
        const candidate = join(base, relative);
        if (existsSync(candidate)) return candidate;
      }
    }
    return null;
  }
  for (const cmd of ["chromium", "chromium-browser", "google-chrome-stable", "google-chrome"]) {
    try {
      const p = execSync(`command -v ${cmd}`, { stdio: ["ignore", "pipe", "ignore"] })
        .toString()
        .trim();
      if (p) return p;
    } catch {
      /* not found */
    }
  }
  return null;
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = createServer();
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      if (addr && typeof addr === "object") {
        const port = addr.port;
        srv.close(() => resolve(port));
      } else {
        srv.close(() => reject(new Error("no port")));
      }
    });
    srv.on("error", reject);
  });
}

async function waitForCdp(port: number, timeoutMs = 10000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (res.ok) return;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error("CDP endpoint did not come up");
}

function firstText(result: McpToolResult): string {
  const t = result.content.find((c) => c.type === "text");
  return t && t.type === "text" ? t.text : "";
}

const browserPath = findBrowser();
const fixtureUrl = new URL("./fixtures/basic.html", import.meta.url).href;
const uploadFixtureUrl = new URL("./fixtures/upload.html", import.meta.url).href;

rootDescribeSkipIf(!browserPath)("integration: core tools over CDP", () => {
  let proc: ChildProcess;
  let userDataDir: string;
  let manager: BrowserManager;
  let session: Session;
  let httpServer: HttpServer;
  let httpUrl: string;
  let holdHistoryStream: Awaited<ReturnType<typeof startHttpApp>>["holdHistoryStream"];
  let uploadDir: string;
  let uploadFilePath: string;
  let cdpEndpoint: string;

  beforeAll(async () => {
    // The guard blocks loopback by default; the test fixtures (HTTP server and
    // file:// pages) live on 127.0.0.1, so force-allow loopback for the harness.
    // This is exactly the operator opt-in that BROWSER_SSRF_ALLOW exists for.
    process.env.BROWSER_SSRF_ALLOW = "127.0.0.0/8,::1/128";
    const app = await startHttpApp();
    httpServer = app.server;
    httpUrl = app.url;
    holdHistoryStream = app.holdHistoryStream;
    uploadDir = mkdtempSync(join(tmpdir(), "browser-mcp-up-"));
    uploadFilePath = join(uploadDir, "upload-sample.txt");
    writeFileSync(uploadFilePath, "hello upload\n");
    const port = await freePort();
    userDataDir = mkdtempSync(join(tmpdir(), "browser-mcp-it-"));
    let startupStderr = "";
    let startupFailure = "";
    proc = spawn(
      browserPath!,
      [
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        // Match the worker launcher; managed Chromium bypasses distro wrappers
        // which add this flag automatically on small container /dev/shm mounts.
        "--disable-dev-shm-usage",
        // Linux/Ozone only, as in docker/start-chrome.sh (#1791). Other platforms
        // ignore this flag; the fixed-screen regression is skipped there (#2292).
        "--ozone-override-screen-size=1920,1080",
        `--remote-debugging-port=${port}`,
        `--user-data-dir=${userDataDir}`,
        "about:blank",
      ],
      { stdio: ["ignore", "ignore", "pipe"], detached: process.platform !== "win32" },
    );
    proc.stderr?.on("data", (chunk) => {
      startupStderr = (startupStderr + chunk.toString()).slice(-4096);
    });
    proc.on("error", (error) => { startupFailure = error.message; });
    try {
      await waitForCdp(port);
    } catch (error) {
      throw new Error(`${String(error)}; browser=${browserPath}; exit=${proc.exitCode}; ${startupFailure}; ${startupStderr}`);
    }
    cdpEndpoint = `http://127.0.0.1:${port}`;
  }, 30000);

  // Keep Chromium/HTTP startup shared, never the page or Session. A failed
  // assertion must not leave delayed reloads, busy frames, viewport overrides,
  // patched browser APIs or passive observation history for the next test.
  beforeEach(async () => {
    manager = new BrowserManager({ endpoint: cdpEndpoint });
    session = new Session(manager);
    await session.ensurePage();
  });
  afterEach(async () => {
    await manager?.cleanup();
  });

  afterAll(async () => {
    delete process.env.BROWSER_SSRF_ALLOW;
    if (httpServer) {
      // Drop any keep-alive connection the browser held, else close() hangs.
      httpServer.closeAllConnections?.();
      await new Promise<void>((resolve) => httpServer.close(() => resolve()));
    }
    if (uploadDir) {
      try {
        rmSync(uploadDir, { recursive: true, force: true });
      } catch {
        /* ignore */
      }
    }
    // Wait for the browser process to actually exit before removing its profile
    // dir — SIGKILL is async and rmSync races the process releasing its files
    // (ENOTEMPTY on the still-open profile) if we don't.
    await stopBrowser(proc);
    if (userDataDir) {
      rmSync(userDataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    }
  });

  describe("action and settle regressions", () => {
    async function load(html: string, mark: (phase: string) => void = () => {}) {
      mark("fixture navigation");
      await runNavigate(session, { url: httpUrl + "prose-app" });
      mark("fixture page");
      const page = await session.ensurePage();
      mark("fixture setContent");
      await page.setContent(html);
      session.notifyNavigation();
      mark("fixture loaded");
      return page;
    }
    async function ref(name: string) {
      const snap = await session.snapshot({ filter: "all" });
      const line = snap.text.split("\n").find(line => line.includes(`"${name}"`));
      const match = line?.match(/ref=([^\]\s]+)/);
      if (!match) throw new Error(`missing ${name}: ${snap.text}`);
      return match[1];
    }
    const body = (result: McpToolResult) => JSON.parse(firstText(result));
    it.each([
      ["open", false], ["open", true], ["closed", false], ["closed", true],
    ] as const)("FOLLOWUP %s shadow slotted clipped frames (absolute: %s) stay hidden from read_text", async (mode, absolute) => {
      const page = await load('<p>Visible prose</p><div id="host"><iframe srcdoc="<p>HiddenSlottedMarker</p>"></iframe></div>');
      await page.evaluate(({ mode, absolute }) => {
        if (absolute) document.querySelector("iframe")!.style.cssText = "position:absolute;top:0;left:0";
        document.getElementById("host")!.attachShadow({ mode }).innerHTML =
          '<div style="position:relative;overflow:hidden;height:var(--clip-height,0px)"><slot></slot></div>';
      }, { mode, absolute });
      const frame = page.mainFrame().childFrames()[0];
      await frame.getByText("HiddenSlottedMarker").waitFor({ state: "attached" });
      await renderFixture(page);
      expect(await observationRootStatus({ frame, primary: false })).toBe("hidden");
      const result = await runReadText(session);
      expect(body(result)).toMatchObject({ frames_hidden: 1 });
      expect((result.content[1] as { text: string }).text).not.toContain("HiddenSlottedMarker");
      await page.evaluate(() => {
        document.getElementById("host")!.style.setProperty("--clip-height", "200px");
      });
      await renderFixture(page);
      expect(await observationRootStatus({ frame, primary: false })).toBe("included");
      expect((await runReadText(session)).content[1]).toMatchObject({ text: expect.stringContaining("HiddenSlottedMarker") });
    });
    it("FOLLOWUP non-cached history waits for a streamed document before taking refs", async () => {
      const page = await session.ensurePage();
      await runNavigate(session, { url: httpUrl + "review/history-stream" });
      await runNavigate(session, { url: httpUrl + "review/history-b" });
      // Chromium can bfcache even no-store/unload/Web Lock pages now. Changing
      // an HTTP-only cookie evicts a no-store document explicitly, without
      // disabling bfcache for the separate cached-history regression above.
      await page.context().addCookies([{ name: "history-cache-bust", value: String(performance.now()), url: httpUrl, httpOnly: true }]);
      const gate = holdHistoryStream();
      const snapshot = vi.spyOn(session, "snapshot");
      const navigation = runNavigate(session, { url: "back" });
      try {
        await raceWithTimeout(gate.request, 5000, "history did not request the streamed document");
        await page.waitForFunction(() => document.title === "Streamed history" && document.readyState === "loading");
        expect(snapshot).not.toHaveBeenCalled();
        gate.release();
        const result = await navigation;
        expect(await page.evaluate(() => (window as unknown as { persisted: boolean }).persisted)).toBe(false);
        expect(await page.evaluate(() => document.readyState)).not.toBe("loading");
        expect((result.content[1] as { text: string }).text).toContain("Late streamed button");
        expect(body(result).ref_count).toBeGreaterThan(0);
      } finally {
        gate.release();
        await navigation.catch(() => {});
        snapshot.mockRestore();
      }
    });
    it.each([
      [false, false], [true, false], [false, true], [true, true],
    ])("FOLLOWUP nested offscreen frames remain readable (cross-origin: %s, long top: %s)", async (cross, longTop) => {
      const src = new URL("review/nested-parent" + (longTop ? "" : "?tall=1"), httpUrl);
      if (cross) src.hostname = "localhost";
      const page = await load('<p>Top prose</p>' + (longTop ? '<div style="height:6000px"></div>' : "") + `<iframe style="height:150px" src="${src}"></iframe>`);
      const parent = page.mainFrame().childFrames()[0];
      await parent.frameLocator("iframe").getByText("DeepReachableMarker").waitFor({ state: "attached" });
      const child = parent.childFrames()[0];
      expect(await observationRootStatus({ frame: child, primary: false })).toBe("included");
      const result = await runReadText(session);
      expect(body(result)).toMatchObject({ frames_hidden: 0, frames_skipped: 0 });
      expect((result.content[1] as { text: string }).text).toContain("DeepReachableMarker");
    });
    it("counts only emitted navigate refs after repeated children collapse", async () => {
      const result = await runNavigate(session, { url: httpUrl + "review/repeated" });
      const tree = (result.content[1] as { text: string }).text;
      const emitted = new Set([...tree.matchAll(/\[ref=((?:f\d+)?e\d+)\]/g)].map(match => match[1]));
      expect(tree).toContain("more similar items");
      expect(body(result).ref_count).toBe(emitted.size);
      const raw = await (await session.ensurePage()).locator("body").ariaSnapshot({ mode: "ai" });
      const all = [...raw.matchAll(/\[ref=((?:f\d+)?e\d+)\]/g)].map(match => match[1]);
      expect(emitted.size).toBeLessThan(all.length);
      expect(session.refs.isKnown(all.at(-1)!)).toBe(true);
    });
    const actionTextCases = [
      { name: "rAF result count", html: `<button onclick="go()">Start</button><p id="count">0 results</p><ul id="out"></ul><script>function go(){const start=performance.now();(function tick(){const n=Math.min(20,Math.floor((performance.now()-start)/45));count.textContent=n+' results';if(n<20)requestAnimationFrame(tick);else{out.innerHTML=Array.from({length:20},(_,i)=>'<li><a href=#'+i+'>Result '+i+'</a></li>').join('');window.done=true}})()}</script>`, expected: "Result 0" },
      { name: "Saving typewriter", html: `<button onclick="go()">Start</button><p id="progress"></p><div id="out"></div><script>function go(){let n=0;const timer=setInterval(()=>{progress.textContent='Saving'+'.'.repeat(n++%4);if(n>=15){clearInterval(timer);progress.textContent='Saved';out.innerHTML='<button>View result</button>'.repeat(15);window.done=true}},60)}</script>`, expected: "View result" },
      { name: "chat token stream into an action-created paragraph", html: `<button onclick="go()">Start</button><div id="out"></div><script>function go(){out.innerHTML='<div>Question</div><div><p id="answer"></p></div>';let n=0;const timer=setInterval(()=>{answer.textContent+='token '+n+++' ';if(n>=18){clearInterval(timer);out.insertAdjacentHTML('beforeend','<button>Regenerate</button><button>Copy</button>');window.done=true}},60)}</script>`, expected: "Regenerate" },
    ];
    for (const background of [false, true]) {
      it.each(actionTextCases)(`observes action-started $name through completion (background ticker: ${background})`, async ({ name, html, expected }) => {
        // A test-level timeout otherwise points only at it.each, hiding whether
        // setup, ref lookup, action/settle or final navigation was pending. Keep
        // diagnostics Node-only so a stalled renderer cannot hang failure output.
        const began = performance.now();
        const phases: { phase: string; ms: number }[] = [];
        const mark = (phase: string) => { phases.push({ phase, ms: Math.round(performance.now() - began) }); };
        onTestFailed(() => { console.error("ACTION_TEXT_TIMEOUT_PHASES", JSON.stringify({ name, background, phases })); });
        const page = await load(html + (background ? '<span id="clock"></span><script>setInterval(()=>clock.textContent=String(Date.now()),100)</script>' : ''), mark);
        if (background) { mark("ticker baseline"); await page.waitForTimeout(200); }
        const started = Date.now();
        mark("ref lookup");
        const target = await ref("Start");
        mark("action and settle");
        const result = await runAct(session, { kind: "click", ref: target });
        mark("completion assertions");
        expect(body(result)).toMatchObject({ ok: true, dom_mutated: "major", snapshot_stale: true });
        // Settle flags travel only when they say something.
        expect(body(result).settle_capped).toBeUndefined();
        expect(body(result).text_churn_ignored).toBe(background || undefined);
        expect(await page.evaluate(() => (window as unknown as { done: boolean }).done)).toBe(true);
        expect(Date.now() - started).toBeGreaterThanOrEqual(900);
        expect(result.content[1]).toMatchObject({ text: expect.stringContaining(expected) });
        // Snapshot lists intentionally collapse after five siblings. Verify all
        // twenty produced results on the page, not just the emitted preview.
        if (expected === "Result 0") expect(await page.getByRole("link").count()).toBe(20);
        mark("final navigation");
        await page.goto("about:blank");
        mark("finished");
      });
    }
    // Each page blocks for longer than the 2s ref budget once the input reaches
    // it, so Playwright gives up before it can confirm what the input did.
    const stall = "const t=Date.now();while(Date.now()-t<2500);";
    const state = (page: Page) => page.evaluate(() => (window as unknown as { state?: unknown }).state ?? 0);
    it.each<[string, string, string, Partial<ActInput>, unknown]>([
      ["click", "Busy", `<button onclick="${stall}window.state=(window.state||0)+1">Busy</button>`, { kind: "click" }, 1],
      ["fill", "Slow", `<input aria-label="Slow" oninput="${stall}window.state=this.value">`, { kind: "fill", value: "abc" }, "abc"],
      ["select", "Pick", `<select aria-label="Pick" onchange="${stall}window.state=this.value"><option>a</option><option>b</option></select>`, { kind: "select", value: "b" }, "b"],
    ])("reports a %s the page blocked on before it was confirmed as outcome_unknown", async (_kind, name, html, input, expected) => {
      const page = await load(html);
      const result = await runAct(session, { ...input, ref: await ref(name) } as ActInput);
      expect(body(result)).toMatchObject({ ok: false, code: "outcome_unknown", outcome: "unknown" });
      // The input did reach the page, once.
      await expect.poll(() => state(page), { timeout: 5000 }).toBe(expected);
    }, 10000);
    it("reports an unknown key pressed after a modifier as outcome_unknown, and one pressed first as not executed", async () => {
      const page = await load(`<input aria-label="Entry" onkeydown="window.state=(window.state||'')+event.key+' '">`);
      const entry = await ref("Entry");
      // Nothing is down when the first key of the chord is the unknown one.
      expect(body(await runAct(session, { kind: "key", ref: entry, key: "NoSuchKey+a" }))).toMatchObject({ code: "invalid_input", outcome: "not_executed" });
      expect(await state(page)).toBe(0);
      // Playwright pressed Control before it reached the key it does not know.
      const result = await runAct(session, { kind: "key", ref: entry, key: "NoSuchKey", modifiers: ["Control"] });
      expect(body(result)).toMatchObject({ ok: false, code: "outcome_unknown", outcome: "unknown" });
      expect(firstText(result)).toContain("Unknown key");
      expect(await state(page)).toBe("Control ");
    });
    // A key press that fails part way must not leave its keys down for the
    // actions after it (#1423). The field logs every key event it receives.
    const keyLog = `onkeydown="(window.keys=window.keys||[]).push('down '+event.key+(event.ctrlKey?' ctrl':'')+(event.repeat?' repeat':''))" onkeyup="(window.keys=window.keys||[]).push('up '+event.key+(event.ctrlKey?' ctrl':''))"`;
    const keyEvents = (page: Page, key: string) => page.evaluate(k => ((window as unknown as { keys?: string[] }).keys ?? []).filter(e => e.split(" ")[1] === k), key);
    // The fixture page without browser_navigate's settle wait, as other tests
    // here open it: these cases need only a fresh same-origin document.
    async function quickLoad(html: string) {
      const page = await session.ensurePage();
      await page.goto(new URL("prose-app", httpUrl).href);
      await page.setContent(html);
      session.notifyNavigation();
      return page;
    }
    it.each<[string, Partial<ActInput>, string[], boolean]>([
      ["Control+Foo", { key: "Foo", modifiers: ["Control"] }, ["Control"], true],
      ["a+Foo", { key: "a+Foo" }, ["a"], true],
      ["Control+Foo without a ref", { key: "Foo", modifiers: ["Control"] }, ["Control"], false],
    ])("releases the keys %s pressed before its unknown key", async (_name, chord, pressed, byRef) => {
      const page = await quickLoad(`<input aria-label="Entry" ${keyLog}>`);
      if (!byRef) await page.focus("input");
      const target = async () => byRef ? { ref: await ref("Entry") } : {};
      expect(body(await runAct(session, { kind: "key", ...await target(), ...chord } as ActInput))).toMatchObject({ code: "outcome_unknown", outcome: "unknown" });
      for (const key of pressed) expect((await keyEvents(page, key)).at(-1)).toBe(`up ${key}`);
      expect(body(await runAct(session, { kind: "key", ...await target(), key: "c" }))).toMatchObject({ ok: true });
      expect(await keyEvents(page, "c")).toEqual(["down c", "up c"]);
      expect(await page.inputValue("input")).toMatch(/c$/);
    });
    // Key events as the document sees them, with the field each one reached.
    const docKeyLog = `<script>const log=e=>(window.keys=window.keys||[]).push(e.type.slice(3)+' '+e.key+(e.ctrlKey?' ctrl':'')+' '+(e.target.getAttribute('aria-label')||'page'));addEventListener("keydown",log,true);addEventListener("keyup",log,true)</script>`;
    it("sends a chord's keys where the page moved focus between them, as Playwright's press does", async () => {
      // Control moves focus to the second field, so Control+A selects its text.
      const page = await quickLoad(`<input aria-label="Source" value="xx"><input aria-label="Other" value="yyy">${docKeyLog}<script>document.querySelector("[aria-label=Source]").addEventListener("keydown",e=>{if(e.key==="Control")document.querySelector("[aria-label=Other]").focus()})</script>`);
      expect(body(await runAct(session, { kind: "key", ref: await ref("Source"), key: "a", modifiers: ["Control"] }))).toMatchObject({ ok: true });
      expect(await page.evaluate(() => (window as unknown as { keys: string[] }).keys)).toEqual(["down Control ctrl Source", "down a ctrl Other", "up a ctrl Other", "up Control Other"]);
      expect(await page.evaluate(() => { const other = document.querySelector<HTMLInputElement>("[aria-label=Other]")!; return [document.activeElement === other, other.selectionStart, other.selectionEnd]; })).toEqual([true, 0, 3]);
    });
    it("does not count a click Playwright blocked and retried as done", async () => {
      // The cover appears as the pointer arrives, so Playwright withholds the
      // click, retries against the covered button and runs out its budget.
      const page = await load(`<button style="position:fixed;left:333px;top:277px" onmouseenter="cover.style.display='block'" onclick="window.clicks=(window.clicks||0)+1">Guarded</button><div id="cover" style="display:none;position:fixed;inset:0"></div>`);
      const result = await runAct(session, { kind: "click", ref: await ref("Guarded") });
      expect(body(result)).toMatchObject({ code: "not_actionable", outcome: "not_executed" });
      expect(firstText(result)).toContain("intercepts pointer events");
      expect(await page.evaluate(() => (window as unknown as { clicks?: number }).clicks ?? 0)).toBe(0);
    }, 10000);
    it("still caps attribute churn and wide text churn rather than treating them as a stable ticker", async () => {
      const page = await load('<button>Churn</button><div id="out"></div><script>setInterval(()=>out.dataset.tick=String(Date.now()),100)</script>');
      const result = body(await runAct(session, { kind: "click", ref: await ref("Churn") }));
      expect(result).toMatchObject({ settle_capped: true, url_changed: false, dom_mutated: "minor" });
      await page.goto("about:blank");
      await load('<button>Churn</button><div id="out">' + '<span>old</span>'.repeat(6) + '</div><script>setInterval(()=>document.querySelectorAll("span").forEach(el=>el.textContent=String(Date.now())),100)</script>');
      expect(body(await runAct(session, { kind: "click", ref: await ref("Churn") })).settle_capped).toBe(true);
      await page.goto("about:blank");
    }, 10000);
    it("waits for a timer-rendered result 700ms after the click", async () => {
      const page = await load('<button onclick="setTimeout(()=>out.innerHTML=\'<button>Result</button>\'.repeat(20),700)">Late</button><div id="out"></div>');
      const result = body(await runAct(session, { kind: "click", ref: await ref("Late") }));
      expect(result).toMatchObject({ dom_mutated: "major", snapshot_stale: true });
      expect(result.pending_timers).toBeUndefined();
      expect(await page.locator("#out button").count()).toBe(20);
    });
    it("waits for action-started network work and reports pending work at the cap", async () => {
      await load(`<button onclick="fetch('/action-late').then(r=>r.text()).then(h=>out.innerHTML=h)">Fetch</button><div id="out"></div>`);
      const result = body(await runAct(session, { kind: "click", ref: await ref("Fetch") }));
      expect(result).toMatchObject({ dom_mutated: "major", snapshot_stale: true });
      expect(result.pending_requests).toBeUndefined();
      await load(`<button onclick="fetch('/action-pending').then(r=>r.text()).then(h=>out.innerHTML=h)">Fetch</button><div id="out"></div>`);
      const pending = body(await runAct(session, { kind: "click", ref: await ref("Fetch") }));
      expect(pending.settle_capped).toBe(true);
      expect(pending.pending_requests).toBeGreaterThan(0);
    });
    it.each(["frame", "shadow"])("observes structural changes inside an open %s", async kind => {
      const page = await load('<div id="host"></div><iframe srcdoc="<button>Frame action</button><div id=out></div>"></iframe>');
      await page.evaluate(kind => {
        if (kind === "shadow") {
          const root = document.querySelector("#host")!.attachShadow({ mode: "open" });
          root.innerHTML = '<button>Shadow action</button><div id="out"></div>';
          root.querySelector("button")!.onclick = () => { root.querySelector("#out")!.innerHTML = '<button>New</button>'.repeat(20); };
        } else {
          const doc = document.querySelector("iframe")!.contentDocument!;
          doc.querySelector("button")!.onclick = () => { doc.querySelector("#out")!.innerHTML = '<button>New</button>'.repeat(20); };
        }
      }, kind);
      const result = body(await runAct(session, { kind: "click", ref: await ref(kind === "shadow" ? "Shadow action" : "Frame action") }));
      expect(result).toMatchObject({ dom_mutated: "major", snapshot_stale: true });
    });
    it("uses aliases, rejects unknown keys and malformed dates as input errors", async () => {
      const page = await load('<label>Entry<input id="entry" onkeydown="this.dataset.key=event.key"></label><label>Date<input type="date"></label><button>Not select</button>');
      const entry = await ref("Entry");
      expect(body(await runAct(session, { kind: "key", ref: entry, key: "Return" })).ok).toBe(true);
      expect(await page.locator("#entry").getAttribute("data-key")).toBe("Enter");
      expect(body(await runAct(session, { kind: "key", ref: entry, key: "Esc" })).ok).toBe(true);
      for (const input of [
        { kind: "key", ref: entry, key: "NoSuchKey" },
        { kind: "fill", ref: await ref("Date"), value: "10/20/2026" },
        { kind: "select", ref: await ref("Not select"), value: "x" },
      ] as const) expect(body(await runAct(session, input)).code).toBe("invalid_input");
    });
    it("selects an exact label from ARIA comboboxes and listboxes", async () => {
      const page = await load('<button role="combobox" aria-label="Country" aria-controls="list" onclick="list.hidden=false">Country</button><div role="listbox" aria-label="Choices" id="list" hidden><div role="option" onclick="document.body.dataset.selected=this.textContent">China</div></div>');
      expect(body(await runAct(session, { kind: "select", ref: await ref("Country"), value: "China" })).ok).toBe(true);
      expect(await page.locator("body").getAttribute("data-selected")).toBe("China");
      expect(body(await runAct(session, { kind: "select", ref: await ref("Choices"), value: "China" })).ok).toBe(true);
    });
    it("drags between refs without a screenshot, including hold/drop delay", async () => {
      const page = await load('<button style="position:absolute;left:10px;top:10px">Source</button><button style="position:absolute;left:250px;top:10px" onmouseup="this.dataset.drop=1">Destination</button>');
      const result = body(await runAct(session, { kind: "drag", ref: await ref("Source"), to_ref: await ref("Destination"), hold_ms: 20, drop_delay_ms: 20 }));
      expect(result.ok).toBe(true);
      expect(await page.getByRole("button", { name: "Destination" }).getAttribute("data-drop")).toBe("1");
    });
    it("drags through multiple screenshot waypoints and rejects odd paths", async () => {
      const page = await load('<button style="position:absolute;left:10px;top:10px" onmousedown="window.moves=[]">Source</button><script>document.onmousemove=e=>{if(e.buttons===1)moves.push([e.clientX,e.clientY])}</script>');
      const source = await ref("Source");
      const shot = JSON.parse(firstText(await runScreenshot(session, {})));
      const result = body(await runAct(session, { kind: "drag", ref: source, screenshot_id: shot.screenshot_id, path: [100, 100, 150, 60, 200, 120] }));
      expect(result.ok).toBe(true);
      const moves = await page.evaluate(() => (window as unknown as { moves: number[][] }).moves);
      expect(moves).toContainEqual([100, 100]);
      expect(moves).toContainEqual([150, 60]);
      expect(moves.at(-1)).toEqual([200, 120]);
      // Invalid input is rejected before any mouse down (source is a ref).
      expect(body(await runAct(session, { kind: "drag", ref: source, path: [1] })).code).toBe("invalid_input");
    });
    it("reports scroll position/at-end and masked fill differences", async () => {
      await load('<div role="region" aria-label="Scroller" style="height:100px;width:150px;overflow:auto"><div style="height:900px">content</div></div><label>Mask<input oninput="this.value=this.value.replace(/[^0-9]/g,\'\')"></label>');
      const scroller = await ref("Scroller");
      const scroll = body(await runAct(session, { kind: "scroll", ref: scroller, direction: "down", amount: 2000 }));
      expect(scroll.scroll.y).toBeGreaterThan(0);
      expect(scroll.scroll.at_end).toBe(true);
      const fill = body(await runAct(session, { kind: "fill", ref: await ref("Mask"), value: "12a3" }));
      expect(fill).toMatchObject({ actual_value: "123", value_matches: false });
      expect(fill.note).toContain("kind=type");
    });
  });

  it("expands every scoped child and keeps collapsed refs registered", async () => {
    const page = await session.ensurePage();
    await page.goto("about:blank");
    await page.setContent('<main aria-label="Repeated">' + '<button>Same</button>'.repeat(12) + '</main>');
    const initial = await runSnapshot(session, {});
    const tree = initial.content.filter(c => c.type === "text").map(c => c.text).join("\n");
    expect(tree).toContain("more similar items");
    const parent = /scope_ref=(e\d+)/.exec(tree)![1];
    // Hidden refs are already known, without needing another snapshot first.
    const raw = await page.locator("body").ariaSnapshot({ mode: "ai" });
    const hidden = [...raw.matchAll(/button "Same" \[ref=(e\d+)\]/g)].at(-1)![1];
    const locator = await session.resolveRef(hidden);
    expect(await locator.count()).toBe(1);
    const expanded = await runSnapshot(session, { scope_ref: parent });
    const expandedTree = expanded.content.filter(c => c.type === "text").map(c => c.text).join("\n");
    expect(expandedTree.match(/button "Same"/g)).toHaveLength(12);
    expect(expandedTree).not.toContain("more similar items");
    const capped = await runSnapshot(session, { filter: "interactive", max_chars: 300 });
    const cappedTree = capped.content.slice(1).filter(c => c.type === "text").map(c => c.text).join("\n");
    expect(JSON.parse(firstText(capped)).ref_count).toBe((cappedTree.match(/\[ref=/g) ?? []).length);
    expect(cappedTree).not.toContain("filter=interactive");
  });

  it("find locates past-budget controls by query and structured live locators, with explicit ambiguity", async () => {
    const page = await session.ensurePage();
    await page.goto("about:blank");
    await page.setContent(Array.from({ length: 1500 }, (_, i) => `<div><button>Product ${i}</button></div>`).join("") +
      '<button>Duplicate</button><button>Duplicate</button><label>Email label<input placeholder="Email placeholder" data-testid="email-id"></label>');
    const capped = await runSnapshot(session, { filter: "interactive" });
    expect(JSON.parse(firstText(capped)).truncated).toBe(true);
    expect(capped.content.map(c => c.type === "text" ? c.text : "").join("\n")).not.toContain('"Product 1499"');
    for (const input of [{ query: "Product 1499" }, { role: "button", name: "Product 1499" },
      { label: "Email label" }, { placeholder: "Email placeholder" }, { test_id: "email-id" }, { text: "Product 1499" }]) {
      const result = await runFind(session, input);
      expect(JSON.parse(firstText(result))).toMatchObject({ ok: true, match_count: 1, method: "locator", degraded: false });
      const listing = result.content[1] as { text: string };
      const ref = /^(e\d+) /m.exec(listing.text)![1];
      expect(await (await session.resolveRef(ref)).count()).toBe(1);
    }
    expect(JSON.parse(firstText(await runFind(session, { role: "button", name: "Duplicate" })))).toMatchObject({ ok: true, ambiguous: true, match_count: 2 });
    expect(JSON.parse(firstText(await runFind(session, { query: "Bottom button" })))).toMatchObject({ ok: true, match_count: 0 });
  });

  it("read_text and waits include frame and shadow text, with subtree scopes", async () => {
    const page = await session.ensurePage();
    await page.goto(new URL("prose-app", httpUrl).href);
    // A real cross-origin document, not merely a mocked consumer of frame text.
    await page.setContent(`<main aria-label="Inside"><p>Scoped prose</p><div id="host"></div>
      <iframe src="${new URL("inner-observation", httpUrl).href.replace("127.0.0.1", "localhost")}"></iframe></main><p>Outside prose</p>
      <iframe srcdoc="<p id='same'>Same frame text</p>"></iframe>`);
    await page.locator("#host").evaluate(host => { host.attachShadow({ mode: "open" }).innerHTML = '<p id="shadow">Open shadow prose</p><button>Shadow action</button>'; });
    expect(JSON.parse(firstText(await runWait(session, { condition: "text", text: "Cross frame text" })))).toMatchObject({ ok: true, matched: true });
    for (const target of [{ condition: "text", text: "Same frame text" }, { condition: "element", selector: "#cross" },
      { condition: "text", text: "Open shadow prose" }, { condition: "element", selector: "#shadow" }] as const) {
      expect(JSON.parse(firstText(await runWait(session, target)))).toMatchObject({ ok: true, matched: true });
    }
    const all = await runReadText(session);
    const allText = all.content.filter(c => c.type === "text").map(c => c.text).join("\n");
    for (const part of ["Cross frame text", "Same frame text", "Open shadow prose", "Outside prose"]) expect(allText).toContain(part);
    const snap = await runSnapshot(session, {});
    const scope = /main "Inside"[^\n]*\[ref=(e\d+)\]/.exec((snap.content[1] as { text: string }).text)![1];
    const scoped = await runReadText(session, { scope_ref: scope });
    const scopedText = scoped.content.filter(c => c.type === "text").map(c => c.text).join("\n");
    expect(scopedText).toContain("Cross frame text");
    expect(scopedText).toContain("Open shadow prose");
    expect(scopedText).not.toContain("Outside prose");
    expect(scopedText).not.toContain("Same frame text");
    expect(JSON.parse(firstText(await runWait(session, { condition: "text", text: "Same frame text", scope_ref: scope, timeout_ms: 20 })))).toMatchObject({ ok: false, timed_out: true });
    expect(JSON.parse(firstText(await runWait(session, { condition: "text", text: "Cross frame text", state: "hidden", timeout_ms: 20 })))).toMatchObject({ ok: false, timed_out: true });
    expect(JSON.parse(firstText(await runWait(session, { condition: "element", selector: "#cross", state: "detached", timeout_ms: 20 })))).toMatchObject({ ok: false, timed_out: true });
  });

  it("review: hidden, transparent, tiny and nested-hidden frame text is omitted and visible origins are labelled", async () => {
    const page = await session.ensurePage();
    await page.goto(new URL("prose-app", httpUrl).href);
    const frameUrl = (text: string) => new URL("observation-text?text=" + text, httpUrl).href.replace("127.0.0.1", "localhost");
    await page.setContent(`<p>Main content</p><iframe style="display:none" src="${frameUrl("HiddenPayload")}"></iframe>
      <iframe style="width:1px;height:1px;opacity:0" src="${frameUrl("TinyPayload")}"></iframe>
      <iframe style="width:1px;height:1px" src="${frameUrl("SizedPayload")}"></iframe>
      <div style="opacity:0"><iframe src="${frameUrl("TransparentPayload")}"></iframe></div>
      <iframe src="${frameUrl("VisiblePayload")}"></iframe>`);
    const result = await runReadText(session);
    const text = (result.content[1] as { text: string }).text;
    expect(text).toContain("Main content");
    expect(text).toContain(`[frame ${new URL(frameUrl("VisiblePayload")).origin}]\nVisiblePayload`);
    for (const hidden of ["HiddenPayload", "TinyPayload", "SizedPayload", "TransparentPayload"]) expect(text).not.toContain(hidden);
  });

  it("review: semantic find gets capped interactive context and handles icon-only descriptive queries", async () => {
    const page = await session.ensurePage(); await page.goto("about:blank");
    await page.setContent('<button>☰</button><button>🛒</button><p>PrivateProseMarker</p>' + Array.from({ length: 1800 }, (_, i) => `<button>Long control description number ${i}</button>`).join(""));
    const originalFetch = globalThis.fetch;
    const requests: string[] = [];
    const mock = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      if (String(url) !== "https://api.anthropic.com/v1/messages") return originalFetch(url, init);
      const body = JSON.parse(String(init?.body));
      const context: string = body.messages[0].content;
      requests.push(context);
      const icon = context.startsWith("Query: cart icon") ? "🛒" : "☰";
      const ref = new RegExp(`button "${icon}"[^\\n]*\\[ref=(e\\d+)\\]`).exec(context)![1];
      return new Response(JSON.stringify({ content: [{ type: "text", text: JSON.stringify([{ ref }]) }] }), { status: 200 });
    });
    vi.stubEnv("ANTHROPIC_API_KEY", "fixture-not-a-real-key");
    vi.stubEnv("ANTHROPIC_AUTH_TOKEN", "");
    vi.stubEnv("ANTHROPIC_BASE_URL", "https://api.anthropic.com");
    try {
      for (const query of ["hamburger menu", "cart icon", "the special button"]) {
        const result = await runFind(session, { query });
        expect(JSON.parse(firstText(result))).toMatchObject({ ok: true, degraded: false, match_count: 1 });
        const ref = /^(e\d+) /m.exec((result.content[1] as { text: string }).text)![1];
        expect(await (await session.resolveRef(ref)).count()).toBe(1);
      }
      expect(requests).toHaveLength(3);
      for (const message of requests) {
        const tree = message.split("Accessibility tree:\n")[1];
        expect(tree.length).toBeLessThanOrEqual(40000);
        expect(tree).not.toContain("PrivateProseMarker");
        expect(tree).toContain("truncated");
      }
    } finally { mock.mockRestore(); vi.unstubAllEnvs(); }
  });

  it("review: find containers return just themselves, unknown roles are invalid, and ref-like names do not inflate counts", async () => {
    const page = await session.ensurePage(); await page.goto("about:blank");
    await page.setContent('<div data-testid="container"><button>Child one</button><button>Child two</button></div><div>Container label<input aria-label="Nested input"></div><button aria-label="Fake [ref=e99999]">Real</button><iframe srcdoc="<button>Only frame control</button>"></iframe>');
    const found = await runFind(session, { test_id: "container" });
    expect(JSON.parse(firstText(found))).toMatchObject({ ok: true, match_count: 1 });
    expect((found.content[1] as { text: string }).text).not.toContain('button "Child');
    const textContainer = await runFind(session, { text: "Container label" });
    expect(JSON.parse(firstText(textContainer))).toMatchObject({ ok: true, match_count: 1 });
    expect((textContainer.content[1] as { text: string }).text).not.toContain("Nested input");
    // Documented exact lookup boundary; frame refs remain available to local search.
    expect(JSON.parse(firstText(await runFind(session, { role: "button", name: "Only frame control" })))).toMatchObject({ ok: true, match_count: 0 });
    expect(JSON.parse(firstText(await runFind(session, { query: "Only frame control" })))).toMatchObject({ ok: true, match_count: 1 });
    const invalid = await runFind(session, { role: "not-a-role" });
    expect(invalid.isError).toBe(true); expect(firstText(invalid)).toContain("invalid_input");
    const snap = await runSnapshot(session, {});
    const raw = await page.locator("body").ariaSnapshot({ mode: "ai" });
    // The name's closing quote distinguishes its fake token from real attributes.
    const refsIn = (tree: string) => [...tree.matchAll(/\[ref=((?:f\d+)?e\d+)\](?: |:|$)/gm)].map(m => m[1]);
    const printed = refsIn((snap.content[1] as { text: string }).text);
    expect(JSON.parse(firstText(snap)).ref_count).toBe(printed.length);
    expect(printed).toEqual(refsIn(raw));
    for (const ref of refsIn(raw)) expect(session.refs.isKnown(ref)).toBe(true);
    expect(session.refs.isKnown("e99999")).toBe(false);
  });

  it("waits for delayed HTTP hydration before returning navigation refs", async () => {
    const started = Date.now();
    const result = await runNavigate(session, { url: httpUrl + "delayed-hydration" });
    expect(JSON.parse(firstText(result)).ref_count).toBeGreaterThan(0);
    expect(result.content[1]).toMatchObject({ text: expect.stringContaining("Hydrated control") });
    expect(Date.now() - started).toBeGreaterThanOrEqual(300);
  });

  it("reports a real cross-origin auth redirect without treating it as a blank app", async () => {
    const body = JSON.parse(firstText(await runNavigate(session, { url: httpUrl + "auth-redirect" })));
    expect(body.redirected_to_origin).toBe(new URL(httpUrl.replace("127.0.0.1", "localhost")).origin);
    expect(body.ref_count).toBeGreaterThan(0);
    expect(body.warning).toBeUndefined();
  });

  it("navigate returns url/title and an interactive snapshot with refs", async () => {
    const res = await runNavigate(session, { url: fixtureUrl });
    const body = JSON.parse(firstText(res));
    expect(body.ok).toBe(true);
    expect(body.title).toBe("browser-mcp fixture");
    const snapText = res.content[1] && res.content[1].type === "text" ? res.content[1].text : "";
    expect(snapText).toContain('button "Submit"');
    expect(snapText).toMatch(/\[ref=e\d+\]/);
  });

  it("maps coordinates back through downscaling, device scale factor 2 and scroll", async () => {
    const page = await session.ensurePage();
    try {
      await session.setViewport(1600, 1000);
      await page.setContent('<style>body{margin:0;height:3000px}</style>' +
        '<button id="b" style="position:absolute;left:1180px;top:880px;width:40px;height:40px" onclick="this.dataset.hit=(+(this.dataset.hit||0))+1">x</button>' +
        '<button id="c" style="position:absolute;left:100px;top:700px;width:40px;height:40px" onclick="this.dataset.hit=1">y</button>');
      const shot = await runScreenshot(session, {});
      const meta = JSON.parse(firstText(shot));
      expect(meta).toMatchObject({ width: 1280, height: 800, scale: 0.8 });
      const res = await runAct(session, { kind: "click", coordinate: [1200 * 0.8, 900 * 0.8], screenshot_id: meta.screenshot_id });
      expect(JSON.parse(firstText(res)).ok).toBe(true);
      expect(await page.locator("#b").getAttribute("data-hit")).toBe("1");

      const cdp = await session.currentCDP();
      await cdp.send("Emulation.setDeviceMetricsOverride", { width: 800, height: 600, deviceScaleFactor: 2, mobile: false });
      expect(await page.evaluate(() => window.devicePixelRatio)).toBe(2);
      await page.evaluate(() => window.scrollTo(0, 500));
      const hiDpi = JSON.parse(firstText(await runScreenshot(session, {})));
      // Captured in CSS pixels: the image is not doubled, and the origin is the scroll offset.
      expect(hiDpi).toMatchObject({ width: 800, height: 600, scale: 1, origin: [0, 500] });
      const hit = await runAct(session, { kind: "click", coordinate: [120, 220], screenshot_id: hiDpi.screenshot_id });
      expect(JSON.parse(firstText(hit)).ok).toBe(true);
      expect(await page.locator("#c").getAttribute("data-hit")).toBe("1");
      await cdp.send("Emulation.clearDeviceMetricsOverride");
    } finally {
      await session.setViewport(1281, 720);
      await session.setViewport(1280, 720);
    }
  }, 30000);

  it("never lands a coordinate on a page that changed since the screenshot, even at the same scroll", async () => {
    const page = await session.ensurePage();
    await page.setContent('<canvas id="cv" width="300" height="100" style="position:absolute;left:0;top:200px"></canvas>' +
      '<button id="open" style="position:absolute;left:10px;top:10px;width:100px;height:40px" ' +
      'onclick="document.getElementById(\'m\').style.display=\'block\'">open</button>' +
      '<div id="m" style="display:none;position:fixed;inset:0;background:#fff">' +
      '<button id="del" style="position:absolute;left:10px;top:10px;width:100px;height:40px" onclick="this.dataset.hit=1">delete</button></div>');
    const shot = JSON.parse(firstText(await runScreenshot(session, {})));
    // A click that changes nothing keeps the screenshot usable (no extra round trip).
    expect(JSON.parse(firstText(await runAct(session, { kind: "click", coordinate: [50, 250] }))).dom_mutated).toBe("none");
    const again = JSON.parse(firstText(await runAct(session, { kind: "click", coordinate: [50, 250], screenshot_id: shot.screenshot_id })));
    expect(again).toMatchObject({ ok: true, screenshot_refreshed: true });
    // Opening the modal changes the DOM: the old screenshot no longer describes the page.
    const opened = JSON.parse(firstText(await runAct(session, { kind: "click", coordinate: [50, 30] })));
    expect(opened.dom_mutated).not.toBe("none");
    const blind = await runAct(session, { kind: "click", coordinate: [50, 30] });
    expect(blind.isError).toBe(true);
    expect(JSON.parse(firstText(blind))).toMatchObject({ code: "stale_screenshot", outcome: "not_executed" });
    expect(blind.content.some((c) => c.type === "image")).toBe(true);
    expect(await page.locator("#del").getAttribute("data-hit")).toBeNull();
  });

  it("registers and acts on refs inside an iframe", async () => {
    const page = await session.ensurePage();
    await page.setContent('<button>Top</button><iframe srcdoc="<button onclick=&quot;document.body.dataset.hit=1&quot;>Inner</button>"></iframe>');
    await page.frames()[1]?.waitForSelector("button");
    const snap = await runSnapshot(session, {});
    const ref = /button "Inner" \[ref=(f\d+e\d+)\]/.exec(snap.content[1].type === "text" ? snap.content[1].text : "")?.[1];
    expect(ref).toBeTruthy();
    const res = await runAct(session, { kind: "click", ref: ref! });
    expect(JSON.parse(firstText(res)).ok).toBe(true);
    expect(await page.frames()[1].evaluate(() => document.body.dataset.hit)).toBe("1");
  });

  it("pauses on a confirm dialog, gates other tools, and returns the paused action's result when answered", async () => {
    const page = await session.ensurePage();
    await page.setContent('<button id="c" onclick="document.title=String(confirm(\'Delete it?\'))">Delete</button>' +
      '<button id="p" onclick="document.title=String(prompt(\'Name?\', \'x\'))">Name</button>' +
      '<button id="a" onclick="alert(\'Saved\'); document.title=\'after-alert\'">Alert</button>');
    const snap = await session.snapshot({ filter: "interactive" });
    const refOf = (name: string) => new RegExp(`button "${name}" \\[ref=(e\\d+)\\]`).exec(snap.text)![1];
    const run = (name: string, input: Record<string, unknown>) => session.runAgentExclusive(() => TOOL_MAP.get(name)!.run(session, input));

    const paused = JSON.parse(firstText(await run("browser_act", { kind: "click", ref: refOf("Delete") })));
    expect(paused).toMatchObject({ ok: true, paused_by_dialog: true, dialog: { type: "confirm", message: "Delete it?" } });
    const gated = JSON.parse(firstText(await run("browser_snapshot", {})));
    expect(gated).toMatchObject({ code: "dialog_open", outcome: "not_executed" });
    expect(JSON.parse(firstText(await run("browser_status", {}))).pending_dialog).toMatchObject({ type: "confirm" });
    const answered = JSON.parse(firstText(await run("browser_act", { kind: "accept_dialog" })));
    expect(answered).toMatchObject({ dialog_handled: "accepted", ok: true, url_changed: false });
    expect(await page.title()).toBe("true");
    expect(session.pendingDialog).toBeUndefined();

    expect(JSON.parse(firstText(await run("browser_act", { kind: "click", ref: refOf("Name") }))).dialog).toMatchObject({ type: "prompt", default_value: "x" });
    expect(JSON.parse(firstText(await run("browser_act", { kind: "accept_dialog", value: "Ada" }))).dialog_handled).toBe("accepted");
    expect(await page.title()).toBe("Ada");

    const alerted = JSON.parse(firstText(await run("browser_act", { kind: "click", ref: refOf("Alert") })));
    expect(alerted.events).toEqual([{ type: "dialog", tab_id: session.currentTabId(), dialog_type: "alert", message: "Saved", handled: "accepted" }]);
    expect(await page.title()).toBe("after-alert");
  }, 30000);

  it("dismisses a pending dialog when a viewer takes control (the panel cannot show it)", async () => {
    const page = await session.ensurePage();
    await page.setContent('<button id="c" onclick="document.title=String(confirm(\'Leave?\'))">Ask</button>');
    const snap = await session.snapshot({ filter: "interactive" });
    const ref = /button "Ask" \[ref=(e\d+)\]/.exec(snap.text)![1];
    const ws = new BrowserWorkspace(session);
    try {
      const paused = JSON.parse(firstText(await session.runAgentExclusive(() => TOOL_MAP.get("browser_act")!.run(session, { kind: "click", ref }))));
      expect(paused.paused_by_dialog).toBe(true);
      const takeover = await ws.receive({ id: "dlg-1", runtime_id: ws.runtimeId, viewer_id: "v", tab_id: null, op: "takeover", args: {}, expires_at: Date.now() + 30000 });
      expect(takeover.ok).toBe(true);
      expect(session.pendingDialog).toBeUndefined();
      expect(await page.title()).toBe("false");
      expect((await ws.receive({ id: "dlg-2", runtime_id: ws.runtimeId, viewer_id: "v", tab_id: null, op: "release", args: {}, expires_at: Date.now() + 30000 })).ok).toBe(true);
    } finally {
      ws.stop();
      session.agentAdmission = undefined; session.onWorkspaceChange = undefined; session.workspaceStatus = undefined;
    }
  }, 30000);

  it("forgets the paused call when the dialog's tab closes, so a later answer never returns it", async () => {
    await session.ensurePage();
    const first = session.currentTabId()!;
    await session.createTab();
    const page = await session.ensurePage();
    const second = session.currentTabId()!;
    await page.setContent('<button onclick="confirm(\'Close me?\')">Ask</button>');
    const snap = await session.snapshot({ filter: "interactive" });
    const ref = /button "Ask" \[ref=(e\d+)\]/.exec(snap.text)![1];
    const run = (name: string, input: Record<string, unknown>) => session.runAgentExclusive(() => TOOL_MAP.get(name)!.run(session, input));
    expect(JSON.parse(firstText(await run("browser_act", { kind: "click", ref }))).paused_by_dialog).toBe(true);
    await session.closeTab(second);
    expect(session.pendingDialog).toBeUndefined();
    await session.selectTab(first);
    const other = await session.ensurePage();
    // A dialog nobody's call opened (a page timer): its answer has no paused call.
    await other.evaluate(() => { setTimeout(() => confirm("Timer?"), 0); });
    const deadline = Date.now() + 5000;
    while (!session.pendingDialog && Date.now() < deadline) await delay(20);
    expect(session.pendingDialog?.message).toBe("Timer?");
    const answered = JSON.parse(firstText(await run("browser_act", { kind: "dismiss_dialog" })));
    expect(Object.keys(answered).sort()).toEqual(["dialog_handled", "ok", "snapshot_stale"]);
  }, 30000);

  it("registers a tab the page opens and reports downloads, without switching the current tab", async () => {
    const page = await session.ensurePage();
    const before = session.currentTabId();
    await page.setContent('<a id="n" target="_blank" href="about:blank#popup">Open</a>' +
      '<a id="d" download="report.txt" href="data:text/plain,hello">Get report</a>');
    const snap = await session.snapshot({ filter: "interactive" });
    const refOf = (name: string) => new RegExp(`link "${name}" \\[ref=(e\\d+)\\]`).exec(snap.text)![1];
    const opened = JSON.parse(firstText(await runAct(session, { kind: "click", ref: refOf("Open") })));
    const newTab = (opened.events ?? []).find((e: { type: string }) => e.type === "new_tab");
    expect(newTab).toMatchObject({ type: "new_tab", tab_id: expect.stringMatching(/^tab\d+$/) });
    expect(session.currentTabId()).toBe(before);
    expect((await session.listTabs()).map((t) => t.id)).toContain(newTab.tab_id);
    await session.closeTab(newTab.tab_id);

    const got = JSON.parse(firstText(await runAct(session, { kind: "click", ref: refOf("Get report") })));
    expect(got.events).toEqual([expect.objectContaining({ type: "download", filename: "report.txt" })]);
    const deadline = Date.now() + 5000;
    while (session.downloads().at(-1)?.state === "in_progress" && Date.now() < deadline) await delay(50);
    expect(session.downloads().at(-1)).toMatchObject({ filename: "report.txt", state: "done", path: expect.any(String) });
  }, 30000);

  it("acting on a bogus ref yields a stale_ref error", async () => {
    const res = await runAct(session, { kind: "click", ref: "e99999" });
    expect(res.isError).toBe(true);
    expect(firstText(res)).toContain("stale_ref");
  });

  it("M3: two overlapping calls through the session queue both succeed", async () => {
    await runNavigate(session, { url: fixtureUrl });
    const [a, b] = await Promise.all([
      session.runExclusive(() => runSnapshot(session, { filter: "interactive" })),
      session.runExclusive(() => runSnapshot(session, { filter: "interactive" })),
    ]);
    expect(JSON.parse(firstText(a)).ok).toBe(true);
    expect(JSON.parse(firstText(b)).ok).toBe(true);
  });

  it("eval returns the last expression value and describes errors", async () => {
    await runNavigate(session, { url: fixtureUrl });

    const sum = JSON.parse(firstText(await runEval(session, { code: "1 + 2" })));
    expect(sum.ok).toBe(true);
    expect(sum.value).toBe("3");
    expect(sum.type).toBe("number");

    // Multi-statement body with top-level await and an explicit return.
    const title = JSON.parse(
      firstText(await runEval(session, { code: "const t = document.title; return t;" })),
    );
    expect(title.value).toBe('"browser-mcp fixture"');

    // A DOM node is described, not serialized as {}.
    const node = JSON.parse(firstText(await runEval(session, { code: "document.body" })));
    expect(node.value).toMatch(/\[BODY/);

    const err = await runEval(session, { code: "throw new Error('kaboom')" });
    expect(err.isError).toBe(true);
    expect(firstText(err)).toContain("kaboom");
  });

  it("a failed fetch in eval reports the response's status and content-type", async () => {
    await runNavigate(session, { url: httpUrl });
    // The classic auth-wall shape: an HTML page parsed as JSON. The thrown
    // message says nothing about HTTP, so the recorded response has to.
    const failed = await runEval(session, {
      code: "const r = await fetch('/'); return await r.json();",
    });
    expect(failed.isError).toBe(true);
    const body = JSON.parse(firstText(failed));
    expect(body.ok).toBe(false);
    expect(Array.isArray(body.recent_requests)).toBe(true);
    const html = body.recent_requests.find((r: { url: string }) => !r.url.includes("/api/"));
    expect(html.status).toBe(200);
    expect(html.content_type).toContain("text/html");
    expect(typeof html.id).toBe("string");
    // Leave the shared page's buffer as we found it: the two-phase network test
    // reads the oldest recorded /api/data response.
    session.clearNetwork();
  });

  it("network lists requests then returns a response body (two-phase)", async () => {
    await runNavigate(session, { url: httpUrl });

    // The page fetches /api/data after load; poll until it is recorded.
    let apiId: string | undefined;
    for (let i = 0; i < 20 && !apiId; i++) {
      const listed = JSON.parse(
        firstText(await runNetwork(session, { url_pattern: "/api/data" })),
      );
      apiId = listed.requests[0]?.id;
      if (!apiId) await delay(100);
    }
    expect(apiId).toBeTruthy();

    const bodyRes = await runNetwork(session, { request_id: apiId! });
    const meta = JSON.parse(firstText(bodyRes));
    expect(meta.ok).toBe(true);
    const bodyText = bodyRes.content[1] && bodyRes.content[1].type === "text" ? bodyRes.content[1].text : "";
    expect(bodyText).toContain(NET_BODY_MARKER);

    // Unknown id is a clean error.
    const missing = await runNetwork(session, { request_id: "req999999" });
    expect(missing.isError).toBe(true);
  });

  it("act(type) on a ref types a long value in full instead of timing out as stale_ref", async () => {
    await runNavigate(session, { url: fixtureUrl });
    const snap = await runSnapshot(session, { filter: "interactive" });
    const snapText = snap.content[1] && snap.content[1].type === "text" ? snap.content[1].text : "";
    const boxRef = /textbox[^\n]*\[ref=(e\d+)\]/.exec(snapText)?.[1];
    expect(boxRef).toBeTruthy();
    const value = "x".repeat(3000);
    const res = await runAct(session, { kind: "type", ref: boxRef!, value });
    expect(firstText(res)).not.toContain("stale_ref");
    expect(JSON.parse(firstText(res)).ok).toBe(true);
    const page = await session.ensurePage();
    expect((await page.inputValue("#name")).length).toBe(3000);
  }, 60_000);

  it("tabs: create/list/select/close lifecycle, cannot close the last tab", async () => {
    await runNavigate(session, { url: fixtureUrl });
    const firstTab = session.currentTabId()!;

    const created = JSON.parse(firstText(await runTabs(session, { op: "create" })));
    const newTab = created.tab_id as string;
    expect(newTab).not.toBe(firstTab);
    expect(session.currentTabId()).toBe(newTab);

    const listed = JSON.parse(firstText(await runTabs(session, { op: "list" })));
    expect(listed.tabs.length).toBeGreaterThanOrEqual(2);
    expect(listed.tabs.find((t: { id: string; current: boolean }) => t.current)?.id).toBe(newTab);

    const selected = JSON.parse(firstText(await runTabs(session, { op: "select", tab_id: firstTab })));
    expect(selected.current).toBe(firstTab);

    const closed = JSON.parse(firstText(await runTabs(session, { op: "close", tab_id: newTab })));
    expect(closed.tabs.some((t: { id: string }) => t.id === newTab)).toBe(false);

    // Down to one tab: closing it is rejected.
    const last = session.currentTabId()!;
    const rejected = await runTabs(session, { op: "close", tab_id: last });
    expect(rejected.isError).toBe(true);
    expect(firstText(rejected)).toContain("cannot close the last tab");
  });

  it("resize reports the page's own viewport, not the request", async () => {
    await runNavigate(session, { url: fixtureUrl });
    const page = await session.ensurePage();
    const body = JSON.parse(firstText(await runResize(session, { width: 412, height: 700 })));

    const inner = await page.evaluate(() => ({
      w: window.innerWidth, h: window.innerHeight, dpr: window.devicePixelRatio,
    }));
    expect(body.requested).toEqual({ width: 412, height: 700 });
    expect([body.width, body.height]).toEqual([inner.w, inner.h]);
    expect(body.device_scale_factor).toBe(inner.dpr);

    // A viewer resize behind the agent's back is reported, not papered over.
    await page.setViewportSize({ width: 369, height: 714 });
    const stale = await session.appliedViewport();
    expect([stale.width, stale.height]).toEqual([369, 714]);

    // …and the agent's pinned size is restored on its next admitted call.
    await session.runAgentExclusive(async () => undefined);
    const restored = await page.evaluate(() => window.innerWidth);
    expect(restored).toBe(412);
  });

  it("keeps the browser's screen size while the viewport is pinned (#1791)", async ({ skip }) => {
    if (process.platform !== "linux") {
      skip("#2292: --ozone-override-screen-size is only honoured on Linux/Ozone");
    }
    const screenOf = async () => (await session.ensurePage()).evaluate(() => ({
      screen: [window.screen.width, window.screen.height], inner: [window.innerWidth, window.innerHeight],
    }));
    await runNavigate(session, { url: fixtureUrl });
    await runResize(session, { width: 1280, height: 800 });
    expect(await screenOf()).toEqual({ screen: [1920, 1080], inner: [1280, 800] });

    await runResize(session, { width: 412, height: 700 });
    expect(await screenOf()).toEqual({ screen: [1920, 1080], inner: [412, 700] });

    await runTabs(session, { op: "create" });
    await runNavigate(session, { url: fixtureUrl });
    expect(await screenOf()).toEqual({ screen: [1920, 1080], inner: [412, 700] });

    // A viewer resize behind the agent's back drops the override; the pin restores it.
    const page = await session.ensurePage();
    await page.setViewportSize({ width: 369, height: 714 });
    await session.runAgentExclusive(async () => undefined);
    expect(await screenOf()).toEqual({ screen: [1920, 1080], inner: [412, 700] });
  });

  it("screenshot brings a backgrounded tab forward before capturing", async () => {
    await runNavigate(session, { url: fixtureUrl });
    const first = session.currentTabId()!;
    const opened = JSON.parse(firstText(await runTabs(session, { op: "create" })));
    await runNavigate(session, { url: fixtureUrl });
    // Back to the first tab: Chrome still has the newest one in the foreground.
    await runTabs(session, { op: "select", tab_id: first });
    try {
      const shot = await runScreenshot(session, {});
      expect(shot.isError).toBeUndefined();
      expect(shot.content.find((c) => c.type === "image")).toBeTruthy();
      const page = await session.ensurePage();
      expect(await page.evaluate(() => document.visibilityState)).toBe("visible");
    } finally {
      await runTabs(session, { op: "close", tab_id: opened.tab_id });
    }
  });

  it("upload: env-gate, not-a-file-input guard, and allowlisted happy path", async () => {
    // Non-file-input ref (a textbox) is rejected clearly once the dir is set.
    await runNavigate(session, { url: fixtureUrl });
    const basicSnap = await runSnapshot(session, { filter: "interactive" });
    const basicText =
      basicSnap.content[1] && basicSnap.content[1].type === "text" ? basicSnap.content[1].text : "";
    const boxRef = /textbox[^\n]*\[ref=(e\d+)\]/.exec(basicText)?.[1];
    expect(boxRef).toBeTruthy();

    // BROWSER_UPLOAD_DIR unset → rejected before touching the page.
    delete process.env.BROWSER_UPLOAD_DIR;
    const denied = await runUpload(session, { ref: boxRef!, paths: [uploadFilePath] });
    expect(denied.isError).toBe(true);
    expect(firstText(denied)).toContain("BROWSER_UPLOAD_DIR");

    process.env.BROWSER_UPLOAD_DIR = uploadDir;
    const notFile = await runUpload(session, { ref: boxRef!, paths: [uploadFilePath] });
    expect(notFile.isError).toBe(true);
    expect(firstText(notFile)).toContain("not a file input");

    // Real file input: an in-dir file uploads and lands on the element.
    await runNavigate(session, { url: uploadFixtureUrl });
    const upSnap = await runSnapshot(session, { filter: "all" });
    const upText = upSnap.content[1] && upSnap.content[1].type === "text" ? upSnap.content[1].text : "";
    // The file input renders as a button carrying the label's accessible name.
    const fileRef = /button "Attachment"[^\n]*\[ref=(e\d+)\]/.exec(upText)?.[1];
    expect(fileRef).toBeTruthy();

    const ok = await runUpload(session, { ref: fileRef!, paths: [uploadFilePath] });
    expect(JSON.parse(firstText(ok)).ok).toBe(true);
    const page = await session.ensurePage();
    const name = await page.evaluate(() => {
      const el = document.getElementById("file") as HTMLInputElement | null;
      return el && el.files && el.files[0] ? el.files[0].name : "";
    });
    expect(name).toBe("upload-sample.txt");

    // Out-of-dir path is rejected.
    const escape = await runUpload(session, { ref: fileRef!, paths: ["/etc/hostname"] });
    expect(escape.isError).toBe(true);
    delete process.env.BROWSER_UPLOAD_DIR;
  });

  it("upload: accepts a 27 MiB file and preserves its bytes in the browser", async () => {
    const previousDir = process.env.BROWSER_UPLOAD_DIR;
    const path = join(uploadDir, "large-bundle.aab");
    const size = 27 * 1024 * 1024;
    writeFileSync(path, Buffer.alloc(size, 0x61));
    process.env.BROWSER_UPLOAD_DIR = uploadDir;
    try {
      await runNavigate(session, { url: uploadFixtureUrl });
      const snapshot = await runSnapshot(session, { filter: "all" });
      const text = snapshot.content
        .filter((item) => item.type === "text")
        .map((item) => item.text)
        .join("\n");
      const ref = /button "Attachment"[^\n]*\[ref=(e\d+)\]/.exec(text)?.[1];
      expect(ref).toBeTruthy();
      const result = await runUpload(session, { ref: ref!, paths: [path] });
      expect(result.isError, firstText(result)).not.toBe(true);
      expect(JSON.parse(firstText(result))).toEqual({ ok: true, ref, count: 1 });
      const page = await session.ensurePage();
      const received = await page.evaluate(async () => {
        const file = (document.getElementById("file") as HTMLInputElement).files![0];
        const bytes = new Uint8Array(await file.arrayBuffer());
        return { name: file.name, size: file.size, intact: bytes.every((byte) => byte === 0x61) };
      });
      expect(received).toEqual({ name: "large-bundle.aab", size, intact: true });
    } finally {
      if (previousDir === undefined) delete process.env.BROWSER_UPLOAD_DIR;
      else process.env.BROWSER_UPLOAD_DIR = previousDir;
      rmSync(path, { force: true });
    }
    // Outlive the scaled setInputFiles timeout (84 s for 27 MiB) so a slow host fails with its message.
  }, 120000);

  it("batch runs sequentially and stops on the first error", async () => {
    await runNavigate(session, { url: fixtureUrl });
    const lookup = (name: string) => {
      const def = TOOL_MAP.get(name);
      return def ? { inputSchema: def.inputSchema, run: def.run } : undefined;
    };

    const happy = JSON.parse(
      firstText(
        await runBatch(
          session,
          {
            actions: [
              '{"tool":"browser_snapshot","input":{"filter":"interactive"}}',
              '{"tool":"browser_read_text","input":{}}',
              '{"tool":"browser_eval","input":{"code":"2*21"}}',
            ],
          },
          lookup,
        ),
      ),
    );
    expect(happy.ok).toBe(true);
    expect(happy.count).toBe(3);
    expect(happy.results.every((r: { ok: boolean }) => r.ok)).toBe(true);

    const stopEarly = JSON.parse(
      firstText(
        await runBatch(
          session,
          {
            actions: [
              '{"tool":"browser_eval","input":{"code":"1"}}',
              '{"tool":"browser_act","input":{"kind":"click","ref":"e999999"}}',
              '{"tool":"browser_eval","input":{"code":"2"}}',
            ],
          },
          lookup,
        ),
      ),
    );
    expect(stopEarly.ok).toBe(false);
    expect(stopEarly.count).toBe(2); // third action never ran
    expect(stopEarly.results[1].ok).toBe(false);
  });

  // ---- SSRF egress guard ----------------------------------------------------

  it("A6: guard aborts a loopback navigation and surfaces the friendly reason", async () => {
    // A fresh manager whose policy has NO loopback allow-override: the DEFAULT
    // guard blocks 127.0.0.1, proving request interception actually aborts and
    // navigate translates net::ERR_BLOCKED_BY_CLIENT into a clear reason.
    const guarded = new BrowserManager({
      endpoint: cdpEndpoint,
      ssrfPolicy: compilePolicy({} as NodeJS.ProcessEnv),
    });
    const guardedSession = new Session(guarded);
    try {
      // navigate rethrows on a blocked request exactly like a net error; the MCP
      // dispatcher (index.ts) turns the throw into an errorResult. The message
      // must lead with what to do and still carry the policy reason.
      const failure = await runNavigate(guardedSession, { url: httpUrl }).then(
        () => undefined,
        (err: Error) => err,
      );
      expect(failure?.message ?? "").toMatch(/^Bind the server to 0\.0\.0\.0/);
      expect(failure?.message ?? "").toMatch(/Policy detail:.*loopback/);
    } finally {
      // Close only the page we opened; leave the shared browser to the suite.
      await guarded.cleanup().catch(() => {});
    }
  });
  it("SSRF: a redirect hop to a blocked host is refused (navigation and fetch), and preflights reach the server", async () => {
    // 127.0.0.2 stands in for an internal service: this manager allows only
    // 127.0.0.1, so the redirect target is blocked while the origin is not.
    const hits: string[] = [];
    const internal = createHttpServer((req, res) => {
      hits.push(`${req.method} ${req.url}`);
      res.writeHead(200, { "content-type": "text/html" });
      res.end("<title>INTERNAL SECRET</title>");
    });
    await new Promise<void>((resolve) => internal.listen(0, "127.0.0.2", resolve));
    const internalPort = (internal.address() as { port: number }).port;
    const origin = createHttpServer((req, res) => {
      if (req.url === "/hop") {
        res.writeHead(302, { location: `http://127.0.0.2:${internalPort}/meta` });
        res.end();
        return;
      }
      hits.push(`origin ${req.method} ${req.url}`);
      if (req.method === "OPTIONS") {
        res.writeHead(204);
        res.end();
        return;
      }
      res.writeHead(200, { "content-type": "text/html" });
      res.end("<title>origin</title><p>origin page</p>");
    });
    await new Promise<void>((resolve) => origin.listen(0, "127.0.0.1", resolve));
    const originUrl = `http://127.0.0.1:${(origin.address() as { port: number }).port}`;
    const guarded = new BrowserManager({
      endpoint: cdpEndpoint,
      ssrfPolicy: compilePolicy({ BROWSER_SSRF_ALLOW: "127.0.0.1/32" } as NodeJS.ProcessEnv),
    });
    const guardedSession = new Session(guarded);
    try {
      const failure = await runNavigate(guardedSession, { url: `${originUrl}/hop` }).then(
        () => undefined,
        (err: Error) => err,
      );
      expect(failure?.message ?? "").toMatch(/127\.0\.0\.2/);
      const page = await guardedSession.ensurePage();
      // The blocked navigation commits Chromium's error page asynchronously;
      // a goto racing it is "interrupted by another navigation".
      for (let attempt = 0; ; attempt++) {
        try {
          await page.goto(`${originUrl}/`);
          break;
        } catch (err) {
          if (attempt >= 3) throw err;
          await delay(200);
        }
      }
      const fetched = await page.evaluate(
        (url) => fetch(url).then((r) => `status ${r.status}`, (e) => `error ${e}`),
        `${originUrl}/hop`,
      );
      expect(fetched).toMatch(/^error/);
      expect(hits.filter((h) => !h.startsWith("origin"))).toEqual([]);

      // A non-simple cross-origin request must be preceded by a real preflight
      // at the server (Playwright's context.route used to fake a permissive one).
      const crossOrigin = originUrl.replace("127.0.0.1", "localhost");
      await page.evaluate(
        (url) => fetch(url, { method: "PUT", headers: { "content-type": "application/json" }, body: "{}" }).catch(() => null),
        `${crossOrigin}/api/put`,
      );
      expect(hits).toContain("origin OPTIONS /api/put");
      expect(hits).not.toContain("origin PUT /api/put");
    } finally {
      await guarded.cleanup().catch(() => {});
      internal.closeAllConnections?.();
      origin.closeAllConnections?.();
      await new Promise<void>((resolve) => internal.close(() => resolve()));
      await new Promise<void>((resolve) => origin.close(() => resolve()));
    }
  });

  it("masks password field values in snapshots", async () => {
    const page = await session.ensurePage();
    await page.setContent('<label>User <input value="alice"></label><label>Pass <input type="password" id="pw"></label>');
    await page.fill("#pw", "hunter2-integration");
    const snap = await session.snapshot();
    expect(snap.text).toContain("alice");
    expect(snap.text).not.toContain("hunter2-integration");
    // Playwright quotes the whole key when a name holds ": ".
    await page.setContent('<label>Password: (required) <input type="password" id="pw"></label><button>Step 1: go</button>');
    await page.fill("#pw", "hunter2-integration");
    for (const filter of ["all", "interactive"] as const) {
      const { text } = await session.snapshot({ filter });
      expect(text).not.toContain("hunter2-integration");
    }
  });

  it("masks the value of a password field with a placeholder, and keeps ordinary fields with one", async () => {
    const page = await session.ensurePage();
    await page.setContent('<label>User <input id="user" placeholder="Name"></label><label>Pass <input type="password" id="pw" placeholder="Your password"></label><label>Again <input type="password" id="pw2" placeholder="Repeat"></label><label>Empty <input type="password" placeholder="Unused"></label>');
    await page.fill("#user", "alice");
    await page.fill("#pw2", "second-Fixture9");
    // Plain, quoted for YAML, and with whitespace the listing collapses.
    for (const value of ["hunter2-Fixture", 'p@ss: "x" #1\\', "- dash: 'q'", "  wide \t gap  ", "12345", "true"]) {
      await page.fill("#pw", value);
      const { text } = await session.snapshot();
      expect(text).toContain("- text: alice");
      expect(text).not.toContain("second-Fixture9");
      expect(text).toMatch(/textbox "Pass" \[active\] \[ref=e\d+\]:\n\s+- \/placeholder: Your password\n\s+- text: ••••••\n/);
      expect(text.match(/••••••/g)).toHaveLength(2);
      expect(text).toMatch(/textbox "Empty" \[ref=e\d+\]:\n\s+- \/placeholder: Unused$/m);
    }
  });

  it("masks password values in every page output built from a snapshot", async () => {
    const secret = "hunter2-Fixture";
    // The names of the row, cell and heading around a field are computed from its value.
    const form = '<h2>Unlock <input type="password" class="pw" placeholder="PIN"></h2><table><tr><td>User</td><td><input value="alice" placeholder="Name" aria-label="User"></td></tr><tr><td>Pass</td><td><input type="password" class="pw" aria-label="Pass" placeholder="Your password"></td></tr></table>';
    const page = await session.ensurePage();
    await page.goto(httpUrl);
    await page.setContent(`<main>${form}<button onclick="for(let i=0;i<30;i++)document.body.append(document.createElement('hr'),'more')">Grow</button><iframe srcdoc="${form.replaceAll('"', "&quot;")}"></iframe></main>`);
    const frame = page.frameLocator("iframe");
    for (const root of [page, frame]) for (const field of await root.locator(".pw").all()) await field.fill(secret);

    const outputs: Record<string, McpToolResult> = {};
    let listing = "";
    const requests: string[] = [];
    const originalFetch = globalThis.fetch;
    const mock = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      if (String(url) !== "https://api.anthropic.com/v1/messages") return originalFetch(url, init);
      requests.push(String(init?.body));
      return new Response(JSON.stringify({ content: [{ type: "text", text: "[]" }] }), { status: 200 });
    });
    vi.stubEnv("ANTHROPIC_API_KEY", "fixture-not-a-real-key");
    vi.stubEnv("ANTHROPIC_AUTH_TOKEN", "");
    vi.stubEnv("ANTHROPIC_BASE_URL", "https://api.anthropic.com");
    try {
      outputs.all = await runSnapshot(session, {});
      listing = (outputs.all.content[1] as { text: string }).text;
      outputs.interactive = await runSnapshot(session, { filter: "interactive" });
      const refs = [...listing.matchAll(/(?:table|row "Pass[^\n]*"|textbox "Pass") \[ref=(\w+)\]/g)].map(m => m[1]);
      expect(refs.length).toBeGreaterThanOrEqual(5); // both documents
      for (const scope_ref of refs) outputs[`scope ${scope_ref}`] = await runSnapshot(session, { scope_ref });
      outputs.findDescription = await runFind(session, { query: "the row for the password" });
      expect(requests).toHaveLength(1);
      expect(requests[0]).toContain("Accessibility tree");
      outputs.findCell = await runFind(session, { role: "cell" });
      outputs.readText = await runReadText(session);
      outputs.wait = await runWait(session, { condition: "text", text: "Unlock" });
      outputs.batch = await runBatch(session, { actions: ['{"tool":"browser_snapshot","input":{}}', '{"tool":"browser_read_text","input":{}}'] },
        name => TOOL_MAP.get(name) as any);
      const grow = /button "Grow" \[ref=(\w+)\]/.exec(listing)![1];
      outputs.act = await runAct(session, { kind: "click", ref: grow });
      expect(JSON.parse(firstText(outputs.act))).toMatchObject({ snapshot_stale: true });
    } finally { mock.mockRestore(); vi.unstubAllEnvs(); }
    const leaks = Object.entries({ ...outputs, subModel: requests }).filter(([, output]) => JSON.stringify(output).includes(secret)).map(([name]) => name);
    expect(leaks).toEqual([]);
    expect(listing.match(/- text: alice$/gm)).toHaveLength(2);
    expect(listing.match(/- text: ••••••$/gm)).toHaveLength(2);
    expect(listing.match(/textbox "PIN".*: ••••••$/gm)).toHaveLength(2);
    expect(listing.match(/row "Pass ••••••"/g)).toHaveLength(2);
    expect(listing.match(/heading "Unlock ••••••"/g)).toHaveLength(2);
    expect((outputs.findCell.content[1] as { text: string }).text).toContain('cell "••••••"');
  });

  it("masks a password the page changes during a snapshot or does not let us read", async () => {
    const page = await session.ensurePage();
    const form = '<label>User <input placeholder="Name" value="alice"></label><label>Pass <input type="password" placeholder="PIN" value="hunter2-Fixture"></label>';
    await page.setContent(`${form}<iframe srcdoc="${form.replaceAll('"', "&quot;")}"></iframe>`);
    await page.frameLocator("iframe").getByLabel("Pass").waitFor();
    const inner = page.frames()[1];
    const failReads = () => { document.querySelectorAll = () => { throw new Error("fixture"); }; };
    await inner.evaluate(failReads);
    const framed = (await session.snapshot()).text;
    expect(framed.match(/- text: alice$/gm)).toHaveLength(1);
    expect(framed).not.toContain("hunter2");
    await page.evaluate(failReads);
    const whole = (await session.snapshot()).text;
    expect(whole).toContain("/placeholder: Name");
    expect(whole).not.toMatch(/alice|hunter2/);

    await page.goto("about:blank"); // a new document, without the failing read
    await page.setContent(form);
    const locator = page.locator.bind(page);
    let during = "";
    const spy = vi.spyOn(page, "locator").mockImplementation((selector, options) => {
      const found = locator(selector, options);
      const take = found.ariaSnapshot.bind(found);
      const change = (value: string) => page.evaluate(next => { document.querySelector<HTMLInputElement>("[type=password]")!.value = next; }, value);
      found.ariaSnapshot = async (opts) => {
        await change(during);
        const listing = await take(opts);
        await change("");
        return listing;
      };
      return found;
    });
    try {
      for (const value of ["hunter2-Fixture", "hunter2-between-reads"]) {
        await page.fill("[type=password]", "hunter2-Fixture");
        during = value;
        const { text } = await session.snapshot();
        expect(text).toContain("- text: ••••••");
        expect(text).not.toContain("hunter2");
      }
    } finally { spy.mockRestore(); }
    expect((await session.snapshot()).text).toContain("- text: alice");
  });

  it.each([
    ["one label around two inputs", '<label>Sign in <input value="alice"><input type="password" placeholder="PIN" value="hunter2-Fixture"></label>'],
    ["a control named by the block around the field", '<div id="block">Sign in <input type="password" placeholder="PIN" value="hunter2-Fixture"></div><button aria-labelledby="block">Go</button>'],
    ["a control named by a hidden block", '<div id="block" hidden>Sign in <input type="password" value="hunter2-Fixture"></div><button aria-labelledby="block">Go</button>'],
    ["a field inside a component", '<label>Sign in <input value="alice"><x-pin></x-pin></label><script>document.querySelector("x-pin").attachShadow({ mode: "open" }).innerHTML = \'<input type="password" placeholder="PIN" value="hunter2-Fixture">\'</script>'],
  ])("masks a control's name the page builds from a password field: %s", async (_layout, html) => {
    const page = await session.ensurePage();
    await page.setContent(`${html}<p>Hint hunter2-Fixture</p><input aria-label="Other" placeholder="Any" value="Note hunter2-Fixture">`);
    const outputs = [await runSnapshot(session, {}), await runSnapshot(session, { filter: "interactive" }),
      await runFind(session, { query: "Sign in" })].map(result => (result.content[1] as { text: string }).text);
    const ref = /"Sign in [^"]*" \[ref=(\w+)\]/.exec(outputs[0])![1];
    outputs.push((await runSnapshot(session, { scope_ref: ref })).content.map(part => part.type === "text" ? part.text : "").join("\n"));
    // Text that equals the password is masked too.
    expect(outputs[0]).toContain("Hint ••••••");
    expect(outputs[0]).toContain("- text: Note ••••••");
    for (const output of outputs) {
      expect(output).not.toContain("hunter2");
      expect(output).toContain('"Sign in ••••••"');
    }
  });

  it.each(["group", "img", "generic", "heading"])("masks a password field with the role %s", async (role) => {
    const page = await session.ensurePage();
    await page.setContent(`<input type="password" role="${role}" aria-label="Pass" value="BlueFixture7"><p>Text</p>`);
    const { text } = await session.snapshot();
    expect(text).not.toContain("BlueFixture7");
    expect(text).toMatch(new RegExp(`- ${role}(?: "Pass")? \\[ref=e\\d+\\]: ••••••`));
  });

  it.each(["/", "7", "BlueFixture7"])("masks the password %s when it is a whole name", async (value) => {
    const page = await session.ensurePage();
    await page.setContent(`<table><tr><td><input type="password" value="${value}"></td></tr></table>`);
    expect((await session.snapshot()).text).toMatch(/- cell (?:"••••••"|••••••) \[ref=e\d+\]:\n\s+- textbox \[ref=e\d+\]: ••••••$/);
  });

  it.each(["/", "7", "BlueFixture7"])("masks the password %s when generated content follows it", async (value) => {
    const page = await session.ensurePage();
    await page.setContent(`<style>input{display:inline;appearance:none}input::after{content:"*"}</style><input type="password" aria-label="Pass" value="${value}">`);
    expect((await session.snapshot()).text).toMatch(/textbox "Pass" \[ref=e\d+\]: ••••••\*$/);
  });

  it("masks a password that is present only in a name", async () => {
    const page = await session.ensurePage();
    await page.setContent('<fieldset><legend hidden>Sign in <input type="password" value="BlueFixture7"></legend><button>Go</button></fieldset>');
    for (const filter of ["all", "interactive"] as const) expect((await session.snapshot({ filter })).text).toMatch(/group "Sign in ••••••"/);
  });

  it.each(["the field is cleared", "the frame is removed"])("hides a frame whose first reading fails, even when %s before the second", async (change) => {
    const page = await session.ensurePage();
    await page.setContent(`<button>Continue</button><iframe srcdoc="<label>Pass <input type='password' value='BlueFixture7'></label>"></iframe>`);
    await page.frameLocator("iframe").getByLabel("Pass").waitFor();
    const frame = page.frames()[1];
    await frame.evaluate(() => {
      const read = document.querySelectorAll;
      document.querySelectorAll = () => { document.querySelectorAll = read; throw new Error("fixture"); };
    });
    const locator = page.locator.bind(page);
    const spy = vi.spyOn(page, "locator").mockImplementation((selector, options) => {
      const found = locator(selector, options);
      const take = found.ariaSnapshot.bind(found);
      found.ariaSnapshot = async (opts) => {
        const listing = await take(opts);
        expect(listing).toContain("BlueFixture7");
        if (change === "the frame is removed") await page.evaluate(() => document.querySelector("iframe")!.remove());
        else await frame.evaluate(() => { document.querySelector("input")!.value = ""; });
        return listing;
      };
      return found;
    });
    try {
      const { text } = await session.snapshot();
      expect(text).not.toContain("BlueFixture7");
      expect(text).toContain('button "Continue"');
    } finally { spy.mockRestore(); }
    if (change === "the field is cleared") expect((await session.snapshot()).text).toContain('textbox "Pass"'); // readable again
  });

  it("hides only the frame whose passwords it cannot read", async () => {
    const page = await session.ensurePage();
    const frame = (user: string) => `<iframe style="height:120px" srcdoc="<label>User <input value='${user}'></label><label>Pass <input type='password' value='BlueFixture7'></label><button>Continue</button><input aria-label='Next' value='Continue'>"></iframe>`;
    await page.setContent(`<button>Continue</button>${frame("alice")}${frame("carol")}`);
    for (const index of [0, 1]) await page.frameLocator("iframe").nth(index).getByRole("button", { name: "Continue" }).waitFor();
    const second = (await (await page.locator("iframe").nth(1).elementHandle())!.contentFrame())!;
    await second.evaluate(() => { document.querySelectorAll = () => { throw new Error("fixture"); }; });
    const { text } = await session.snapshot();
    const [main, readable, hidden] = text.split(/^ *- iframe .*\n/m);
    expect(text).not.toContain("BlueFixture7");
    expect(main).toContain('button "Continue"');
    expect(readable).toContain('button "Continue"');
    expect(readable).toContain(": alice");
    expect(hidden).not.toMatch(/carol|Continue/);
    // A listing scoped into a frame follows that frame.
    const row = (part: string) => /textbox "[^"]*" \[ref=(\w+)\]/.exec(part)![1];
    expect((await session.snapshot({ scopeRef: row(readable) })).text).toContain(": alice");
    expect((await session.snapshot({ scopeRef: row(hidden) })).text).not.toContain("carol");
  });

  it("hides a frame that only the second scan meets, and keeps the rest of the page readable", async () => {
    const page = await session.ensurePage();
    await page.setContent(`<button>Continue</button><iframe srcdoc="<button>Sibling</button>"></iframe>`);
    await page.frameLocator("iframe").getByRole("button").waitFor();
    const sibling = page.frames()[1];
    const locator = page.locator.bind(page);
    let removed = false;
    const spy = vi.spyOn(page, "locator").mockImplementation((selector, options) => {
      const found = locator(selector, options);
      const take = found.ariaSnapshot.bind(found);
      found.ariaSnapshot = async (opts) => {
        // The first scan has listed its frames. Add one, and let the sibling answer the second scan last.
        await page.evaluate(() => {
          const frame = document.createElement("iframe");
          frame.srcdoc = "<label>Pass <input type='password' value='BlueFixture7'></label>";
          document.body.append(frame);
        });
        await locator("iframe").nth(1).contentFrame().getByLabel("Pass").waitFor();
        const listing = await take(opts);
        expect(listing).toContain("BlueFixture7");
        const added = page.frames()[2];
        const [readAdded, readSibling] = [added.evaluate.bind(added), sibling.evaluate.bind(sibling)] as Array<(fn: any) => Promise<any>>;
        let met!: () => void;
        const scanned = new Promise<void>(resolve => { met = resolve; });
        added.evaluate = async (fn: any) => { const values = await readAdded(fn); expect(values).toEqual(["BlueFixture7"]); met(); return values; };
        sibling.evaluate = async (fn: any) => {
          await scanned;
          await page.evaluate(() => document.querySelectorAll("iframe")[1].remove());
          expect(page.frames()).not.toContain(added);
          removed = true;
          return readSibling(fn);
        };
        return listing;
      };
      return found;
    });
    try {
      const { text } = await session.snapshot();
      expect(removed).toBe(true);
      expect(text).not.toContain("BlueFixture7");
      expect(text).toContain('button "Continue"');
      expect(text).toContain('button "Sibling"');
    } finally { spy.mockRestore(); }
  });

  it("withholds the listing when only the first scan for passwords fails", async () => {
    const page = await session.ensurePage();
    await page.setContent('<p>Page text</p><input type="password" aria-label="Pass" value="BlueFixture7">');
    const frames = vi.spyOn(page, "frames").mockImplementationOnce(() => { throw new Error("Page text BlueFixture7"); });
    try {
      const failed = JSON.stringify(await runSnapshot(session, {}));
      expect(failed).toContain("listing_withheld");
      expect(failed).not.toMatch(/Page text|BlueFixture7/);
    } finally { frames.mockRestore(); }
    expect((await session.snapshot()).text).toContain("Page text");
  });

  it("keeps a readable frame readable inside a document it cannot read", async () => {
    const page = await session.ensurePage();
    const form = (user: string) => `<label>User <input value='${user}'></label><label>Pass <input type='password' value='BlueFixture7'></label>`;
    await page.setContent(`${form("alice")}<iframe style="height:120px" srcdoc="${form("carol")}"></iframe><p>After</p>`);
    await page.frameLocator("iframe").getByLabel("Pass").waitFor();
    await page.evaluate(() => { document.querySelectorAll = () => { throw new Error("fixture"); }; });
    const { text } = await session.snapshot();
    expect(text).toContain(": carol");
    expect(text).not.toMatch(/alice|After|BlueFixture7/);
    const refs = [...text.matchAll(/textbox "[^"]*" \[ref=(\w+)\]/g)].map(m => m[1]);
    expect((await session.snapshot({ scopeRef: refs[0] })).text).not.toContain("alice");
    expect((await session.snapshot({ scopeRef: refs.find(ref => ref.startsWith("f"))! })).text).toContain(": carol");
  });

  it("masks a very long field value next to an ordinary password", async () => {
    const page = await session.ensurePage();
    await page.setContent('<label>Pass <input type="password" id="pw" value="BlueFixture7"></label><label>Long <input type="password" id="long" placeholder="PIN"></label><p>Page text</p>');
    await page.evaluate(() => { document.querySelector<HTMLInputElement>("#long")!.value = "Lengthy".repeat(10000); });
    const outputs = [await runSnapshot(session, {}), await runSnapshot(session, { filter: "interactive" }), await runFind(session, { query: "Pass" })];
    expect(JSON.stringify(outputs)).not.toMatch(/BlueFixture7|Lengthy/);
    expect((outputs[0].content[1] as { text: string }).text).toContain("Page text");
    expect((outputs[0].content[1] as { text: string }).text.match(/: ••••••$/gm)).toHaveLength(2);
  });

  it.each(["reading the passwords", "comparing the readings", "finding a frame", "masking a line", "registering the refs"])("withholds the listing from every caller when %s fails", async (step) => {
    const page = await session.ensurePage();
    await page.route("**/withheld-form", route => route.fulfill({ contentType: "text/html",
      body: `<title>Fixture</title><p>Page text</p><input type="password" aria-label="Pass" value="BlueFixture7"><button onclick="document.title='Clicked';for(let i=0;i<30;i++)document.body.append(document.createElement('hr'),'more')">Grow</button><iframe srcdoc="<p>Framed</p>"></iframe>` }));
    await runNavigate(session, { url: `${httpUrl}withheld-form` });
    const grow = /button "Grow" \[ref=(\w+)\]/.exec((await session.snapshot()).text)![1];
    const requests: string[] = [];
    const fetched = vi.spyOn(globalThis, "fetch").mockImplementation(async (_url, init) => { requests.push(String(init?.body)); throw new Error("fixture"); });
    vi.stubEnv("ANTHROPIC_API_KEY", "fixture-not-a-real-key");
    const logged: string[] = [];
    const log = (chunk: unknown) => { logged.push(String(chunk)); return true; };
    const streams = [vi.spyOn(process.stderr, "write").mockImplementation(log), vi.spyOn(process.stdout, "write").mockImplementation(log),
      ...(["log", "warn", "error"] as const).map(name => vi.spyOn(console, name).mockImplementation((...args) => { log(args.map(arg => arg?.stack ?? arg)); }))];
    // An error that quotes the page, in its message, stack and cause.
    const quoting = () => { throw new Error("Page text BlueFixture7", { cause: "Page text BlueFixture7" }); };
    const frames = page.frames.bind(page);
    const extraFrame = (evaluate: () => unknown) => { const extra = { evaluate } as any; return vi.spyOn(page, "frames").mockImplementation(() => [...frames(), extra]); };
    const locator = page.locator.bind(page);
    const breaks = {
      "reading the passwords": () => [vi.spyOn(page, "frames").mockImplementation(quoting)],
      "comparing the readings": () => [extraFrame(async () => [{ toJSON: quoting }])],
      "finding a frame": () => [extraFrame(quoting), vi.spyOn(page, "locator").mockImplementation((selector, options) =>
        selector.startsWith("aria-ref=") && selector !== `aria-ref=${grow}` ? quoting() : locator(selector, options))],
      "masking a line": () => [extraFrame(async () => [{ replace: quoting }])],
      "registering the refs": () => [vi.spyOn((session as any).refs, "registerSnapshot").mockImplementation(quoting)],
    }[step]!();
    const outputs: Record<string, McpToolResult> = {};
    try {
      outputs.all = await runSnapshot(session, {});
      outputs.interactive = await runSnapshot(session, { filter: "interactive" });
      outputs.find = await runFind(session, { query: "the button that grows" });
      outputs.act = await runAct(session, { kind: "click", ref: grow });
      outputs.batch = await runBatch(session, { actions: ['{"tool":"browser_snapshot","input":{}}'] }, name => TOOL_MAP.get(name) as any);
      outputs.navigate = await runNavigate(session, { url: `${httpUrl}withheld-form` });
    } finally {
      for (const spy of [...breaks, fetched, ...streams]) spy.mockRestore();
      vi.unstubAllEnvs();
    }
    expect(JSON.stringify([outputs, requests, logged])).not.toMatch(/Page text|BlueFixture7/);
    expect(requests).toEqual([]);
    for (const name of ["all", "interactive", "find"]) expect(JSON.parse(firstText(outputs[name]))).toMatchObject({ ok: false, code: "listing_withheld" });
    expect(JSON.parse(firstText(outputs.batch))).toMatchObject({ ok: false, results: [{ ok: false, error: expect.stringContaining("listing_withheld") }] });
    // The action and the navigation happened, and say so; only the listing is replaced.
    expect(JSON.parse(firstText(outputs.act))).toMatchObject({ ok: true, snapshot_stale: true });
    expect(JSON.parse(firstText(outputs.navigate))).toMatchObject({ ok: true, title: "Fixture", url: expect.stringContaining("withheld-form") });
    for (const name of ["act", "navigate"]) expect((outputs[name].content[1] as { text: string }).text).toMatch(/^listing_withheld: .*browser_screenshot\.$/);
    // Refs of the old document are refused, and the next listing works again.
    expect(firstText(await runAct(session, { kind: "click", ref: grow }))).toContain("stale_ref");
    const fresh = /button "Grow" \[ref=(\w+)\]/.exec((await session.snapshot()).text)![1];
    expect(JSON.parse(firstText(await runAct(session, { kind: "click", ref: fresh })))).toMatchObject({ ok: true });
    expect(await page.title()).toBe("Clicked");
  }, 30000);

  it("prints a page without password values exactly as Playwright's listing renders", async () => {
    const page = await session.ensurePage();
    await page.setContent(`<h1>Plans: "a" / b</h1><a href="/x?ref=e1">it's</a><label>User <input placeholder="Name: x" value="- 'alice'"></label><input type="password" aria-label="Pass" placeholder="PIN"><table><tr><td>/a/</td><td>1</td></tr></table><iframe srcdoc="<p>Framed: text</p>"></iframe>`);
    await page.frameLocator("iframe").getByText("Framed").waitFor();
    const raw = await page.locator("body").ariaSnapshot({ mode: "ai" });
    for (const filter of ["all", "interactive"] as const) expect((await session.snapshot({ filter })).text).toBe(renderSnapshot(raw, { filter }).text);
  });

  it("masks password values in the listing after a navigation and after a stale ref", async () => {
    const page = await session.ensurePage();
    await page.route("**/masked-form", route => route.fulfill({ contentType: "text/html",
      body: '<table><tr><td>Pass</td><td><input type="password" aria-label="Pass" placeholder="PIN" value="hunter2-Fixture"></td></tr></table>' }));
    const landed = await runNavigate(session, { url: `${httpUrl}masked-form` });
    expect(JSON.stringify(landed)).toContain("Pass ••••••");
    const ref = /textbox "Pass" \[ref=(\w+)\]/.exec((landed.content[1] as { text: string }).text)![1];
    await page.goto(`${httpUrl}masked-form`);
    const stale = await runAct(session, { kind: "click", ref });
    expect(firstText(stale)).toContain("stale_ref");
    const outputs = [landed, stale, await runSnapshot(session, {}), await runSnapshot(session, { filter: "interactive" })];
    expect(JSON.stringify(outputs)).not.toContain("hunter2");
    expect(JSON.stringify(outputs.slice(2)).match(/Pass ••••••/g)).toHaveLength(2);
  });

  it("masks a password field in an action's result and failure", async () => {
    const page = await session.ensurePage();
    // The field covers the button as the pointer arrives, so the failure names it.
    await page.setContent(`<input type="password" aria-label="Pass" oninput="this.value='hunter2-Fixture'"><input aria-label="Count" oninput="this.value='123'"><button onmouseenter="cover.style.display='block'">Under</button><input id="cover" type="password" value='hunter2 "/> Fixture' style="display:none;position:fixed;inset:0;width:100%;height:100%">`);
    let { text } = await session.snapshot();
    const act = async (input: Partial<ActInput>, name: string) => firstText(await runAct(session, {
      ...input, ref: new RegExp(`"${name}"(?: \\[[^\\]]*\\])*? \\[ref=(\\w+)\\]`).exec(text)![1] } as ActInput));
    const shown = await act({ kind: "fill", value: "typed" }, "Pass");
    expect(shown).not.toContain("hunter2");
    expect(JSON.parse(shown)).toMatchObject({ actual_value: "••••••", value_matches: false });
    expect(JSON.parse(await act({ kind: "fill", value: "1" }, "Count"))).toMatchObject({ actual_value: "123" });
    const blocked = await act({ kind: "click" }, "Under");
    expect(blocked).toContain("intercepts pointer events");
    expect(blocked).not.toMatch(/hunter2|Fixture/);
    // Playwright cuts a long quote before the type; the reason after it stays.
    await page.setContent(`<button onmouseenter="cover.style.display='block'">Under</button><input id="cover" type="password" value="Q7" ${Array.from({ length: 60 }, (_, i) => `data-${i}="1"`).join(" ")} style="display:none;position:fixed;inset:0;width:100%;height:100%">`);
    text = (await session.snapshot()).text;
    const cut = await act({ kind: "click" }, "Under");
    expect(cut).not.toContain("Q7");
    expect(cut).toContain("intercepts pointer events");
  }, 10000);

  it("prints the same nodes as the reference renderer for a real page, whole and scoped", async () => {
    const page = await session.ensurePage();
    await page.setContent(`<header><nav aria-label="Site"><ul><li><a href="#a">Fruit</a><ul><li><a href="#b">Apple</a></li></ul></li></ul></nav></header>
      <main><div><h2>Alice</h2><span>Already revoked</span></div><div><span>Bob</span><button style="cursor:pointer">Revoke</button></div>
      <div><label>Search <input placeholder="Name or number" value="Ann"></label></div>
      <div tabindex="0" id="focus"><div><button aria-expanded="true">Filter</button></div><label><input type="checkbox" checked> Open only</label></div>
      <ul>${Array.from({ length: 12 }, (_, i) => `<li><div><span>Order ${i}</span></div><div><button${i === 3 ? " disabled" : ""}>Delete</button></div></li>`).join("")}</ul>
      <div id="run">${"<button>Undo</button>".repeat(12)}</div><button>Step 1: go</button><div style="cursor:pointer">Card</div>
      <table><thead><tr><th>Name</th><th>Role</th></tr></thead><tbody><tr aria-selected="true"><td>Ann</td><td><select aria-label="Role"><option>Admin</option><option selected>Guest</option></select></td></tr><tr><td>Bob</td><td><button>Edit</button></td></tr></tbody></table>
      <iframe srcdoc="<div><button>Framed</button></div><div><p>Other</p></div>"></iframe></main>`);
    await page.frameLocator("iframe").getByText("Framed").waitFor();
    await page.focus("#focus");
    const raw = (selector: string) => page.locator(selector).ariaSnapshot({ mode: "ai", boxes: true });
    const boxed = await raw("body");
    expect(boxed).toContain('button "Framed" [ref=f');
    const main = /^\s*- main \[ref=(e\d+)\]/m.exec(boxed)![1];
    const scoped = await raw(`aria-ref=${main}`);
    await raw("body"); // refs resolve against the last snapshot, so make it the whole page again
    for (const filter of ["all", "interactive"] as const) {
      expect((await session.snapshot({ filter })).text).toBe(withoutDecoration(reference(boxed, { filter }).text));
      expect((await session.snapshot({ filter, boxes: true })).text).toBe(withoutDecoration(reference(boxed, { filter }).text, true));
      const whole = { filter, collapseThreshold: Infinity };
      expect((await session.snapshot({ ...whole, scopeRef: main })).text).toBe(withoutDecoration(reference(scoped, whole).text));
    }
  });

  it("shared workspace: real tabs, viewport, CDP input, stale coordinates, waits and returned control", async () => {
    const ws = new BrowserWorkspace(session);
    let n = 0;
    const send = (op: string, args = {}, tab_id: string | null = session.currentTabId() ?? null) => ws.receive({
      id: `fixture-${++n}`, runtime_id: ws.runtimeId, viewer_id: "fixture-viewer", tab_id, op, args, expires_at: Date.now() + 30000,
    });
    try {
      expect((await send("takeover", {}, null)).ok).toBe(true);
      await expect(session.runAgentExclusive(() => runTabs(session,{op:"create"}))).rejects.toThrow("human_control");
      await expect(session.runAgentExclusive(() => runAct(session, {kind:"key",key:"Escape"}))).rejects.toThrow("human_control");
      expect((await send("tabs",{action:"create",url:httpUrl},null)).ok).toBe(true);
      const created = session.currentTabId()!;
      expect((await send("viewport",{mode:"fit",width:375,height:812})).ok).toBe(true);
      await ws.refresh();
      expect(ws.state()).toMatchObject({active_tab_id:created,viewport:{mode:"fit",width:375,height:812}});
      expect(ws.state().target_id).toBeTruthy();
      const page = await session.ensurePage();
      await page.setContent('<input id="entry"><button id="button">ready</button>');
      await page.locator("#entry").focus();
      expect((await send("input",{method:"Input.insertText",params:{text:"shared hello"}})).ok).toBe(true);
      expect(await page.locator("#entry").inputValue()).toBe("shared hello");
      session.setLastScreenshot({scale:1,offsetX:0,offsetY:0});
      expect((await send("viewport",{mode:"fixed",width:1280,height:800})).ok).toBe(true);
      await expect(session.toViewportPoint([10,10])).rejects.toThrow("stale_screenshot");
      expect((await send("release",{},null)).ok).toBe(true);
      for (const input of [{condition:"url",url:httpUrl,match:"exact"}, {condition:"text",text:"ready"}, {condition:"element",selector:"#entry",state:"attached"}] as const) {
        const result = await session.runAgentExclusive(() => runWait(session,input));
        expect(JSON.parse(firstText(result)).matched).toBe(true);
      }
      const snap = await session.snapshot({filter:"interactive"});
      expect(snap.refs.length).toBeGreaterThan(0);
      expect(JSON.parse(firstText(await runWait(session,{condition:"element",ref:snap.refs[0],state:"visible"}))).matched).toBe(true);
      await session.runAgentExclusive(() => runResize(session,{preset:"tablet"}));
      await ws.refresh(); expect(ws.state().viewport).toEqual({mode:"fixed",width:768,height:1024});
      expect((await send("takeover",{},null)).ok).toBe(true);
      expect((await send("navigate",{url:httpUrl},"stale-tab")).ok).toBe(false);
      expect((await send("command",{command:"reload"})).ok).toBe(true);
      expect((await send("tabs",{action:"close",tab_id:created})).ok).toBe(true);
      await ws.refresh(); expect(ws.state().active_tab_id).not.toBe(created);
      expect((await send("release",{},null)).ok).toBe(true);
    } finally {
      ws.stop();
      session.agentAdmission = undefined; session.onWorkspaceChange = undefined; session.workspaceStatus = undefined;
    }
  }, 30000);

  it("navigation buttons traverse history, reload content, and interrupt a pending document", async () => {
    let requests = 0;
    let slowRequested!: () => void;
    const slowStarted = new Promise<void>(resolve => { slowRequested = resolve; });
    const server = createHttpServer((req, res) => {
      if (req.url === "/slow") { slowRequested(); return; }
      res.setHeader("content-type", "text/html");
      res.end(`<main>Page ${req.url}, visit ${++requests}</main>`);
    });
    await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
    const address = server.address() as { port: number };
    const url = `http://127.0.0.1:${address.port}`;
    const ws = new BrowserWorkspace(session);
    let n = 0;
    const send = (op: string, args = {}) => ws.receive({
      id: `navigation-${++n}`, runtime_id: ws.runtimeId, viewer_id: "navigation-viewer",
      tab_id: session.currentTabId() ?? null, op, args, expires_at: Date.now() + 30000,
    });
    let navigation: ReturnType<BrowserWorkspace["receive"]> | undefined;
    try {
      expect((await send("takeover")).ok).toBe(true);
      expect((await send("tabs", { action: "create" })).ok).toBe(true);
      const page = await session.ensurePage();
      expect((await send("navigate", { url: `${url}/one` })).ok).toBe(true);
      expect((await send("navigate", { url: `${url}/two` })).ok).toBe(true);
      const back = await send("command", { command: "back" });
      expect(back, JSON.stringify({ back, url: page.url(), readyState: await page.evaluate(() => document.readyState) })).toMatchObject({ ok: true });
      expect(page.url()).toBe(`${url}/one`);
      expect((await send("command", { command: "forward" })).ok).toBe(true);
      expect(page.url()).toBe(`${url}/two`);
      const beforeReload = await page.locator("main").textContent();
      expect((await send("command", { command: "reload" })).ok).toBe(true);
      expect(page.url()).toBe(`${url}/two`);
      expect(await page.locator("main").textContent()).not.toBe(beforeReload);
      navigation = send("navigate", { url: `${url}/slow` });
      await raceWithTimeout(slowStarted, 5000, "slow navigation did not reach the server");
      const stopped = await raceWithTimeout(send("command", { command: "stop" }), 2000, "Stop did not interrupt navigation");
      expect(stopped.ok).toBe(true);
      expect((await raceWithTimeout(navigation, 2000, "navigation did not settle after Stop")).ok).toBe(false);
      expect((await send("navigate", { url: `${url}/recovered` })).ok).toBe(true);
      expect(page.url()).toBe(`${url}/recovered`);
      expect((await page.locator("main").textContent())).toContain("/recovered");
    } finally {
      server.closeAllConnections();
      await new Promise<void>(resolve => server.close(() => resolve()));
      if (navigation) await navigation;
      ws.stop();
      session.agentAdmission = undefined; session.onWorkspaceChange = undefined; session.workspaceStatus = undefined;
    }
  }, 30000);

  describe("fresh More menuitem refs (#1545)", () => {
    const treeOf = (result: McpToolResult): string =>
      result.content.filter(c => c.type === "text").map(c => c.text).join("\n");
    const emitted = (result: McpToolResult, role: string, name: string): string => {
      expect(result.isError, treeOf(result)).not.toBe(true);
      const ref = new RegExp(`${role} "${name}"[^\n]*\\[ref=(e\\d+)\\]`).exec(treeOf(result))?.[1];
      expect(ref, treeOf(result)).toBeTruthy();
      return ref!;
    };
    /** Real producer: open More by its ref, then snapshot the open popup. */
    async function openMoreAndSnapshot(): Promise<{ docs: string; snapshot: McpToolResult }> {
      const nav = await runNavigate(session, { url: `${httpUrl}menu` });
      expect(nav.isError, firstText(nav)).not.toBe(true);
      const more = emitted(await runSnapshot(session, { filter: "interactive" }), "button", "More");
      const opened = await runAct(session, { kind: "click", ref: more });
      expect(opened.isError, firstText(opened)).not.toBe(true);
      const snapshot = await runSnapshot(session, { filter: "interactive", max_chars: 8000 });
      return { docs: emitted(snapshot, "menuitem", "Docs"), snapshot };
    }
    const docsOpened = async (): Promise<boolean> =>
      (await session.ensurePage()).evaluate(() =>
        !(document.querySelector("#docs") as HTMLElement).hidden && !document.querySelector("#docs-item"));

    it("keeps a fresh ref across same-document URL rewrites", async () => {
      const { docs } = await openMoreAndSnapshot();
      // An SPA router rewriting the URL between snapshot and act: Playwright
      // reports each of these as framenavigated, yet the document, the open
      // popup and the menuitem are all unchanged.
      await (await session.ensurePage()).evaluate(() => {
        history.replaceState(history.state, "", "?panel=more");
        history.pushState({}, "", "#more");
        location.hash = "menu";
      });
      const res = await runAct(session, { kind: "click", ref: docs });
      expect(res.isError, firstText(res)).not.toBe(true);
      expect(await docsOpened()).toBe(true);
      // The click really removed the menuitem: its ref is now stale.
      const again = await runAct(session, { kind: "click", ref: docs });
      expect(firstText(again)).toContain("stale_ref");
    });

    it("still rejects every ref once a new document commits", async () => {
      const { docs } = await openMoreAndSnapshot();
      const page = await session.ensurePage();
      // Same URL, new document: only the document identity can tell.
      await Promise.all([page.waitForEvent("load"), page.evaluate(() => location.reload())]);
      const res = await runAct(session, { kind: "click", ref: docs });
      expect(res.isError).toBe(true);
      expect(firstText(res)).toContain("stale_ref");
    });
  });

  it("STDIO MCP runtime authenticates bridge, reports target, and exposes status during human takeover", async () => {
    const reports: any[] = []; const paths: string[] = []; const queue: any[] = [];
    const uploadRoot = mkdtempSync(join(tmpdir(), "runtime-preflight-"));
    const uploadPath = join(uploadRoot, "bundle.aab"); writeFileSync(uploadPath, "preflight-only");
    const parentUploadDir = process.env.BROWSER_UPLOAD_DIR;
    delete process.env.BROWSER_UPLOAD_DIR;
    let runtime = "";
    const broker = createHttpServer(async (req,res) => {
      let raw = ""; for await (const part of req) raw += part;
      const body = JSON.parse(raw); paths.push(req.url!);
      if (body.token !== "fixture-token" || body.session_id !== "fixture-session") {res.writeHead(403);res.end();return;}
      res.setHeader("content-type","application/json");
      if (req.url?.endsWith("/control/register")) {runtime=body.runtime_id;res.end(JSON.stringify({ok:true}));}
      else if (req.url?.endsWith("/control/poll")) res.end(JSON.stringify({commands:queue.splice(0,16)}));
      else if (req.url?.endsWith("/control/report")) {reports.push(body);res.writeHead(204);res.end();}
      else {res.writeHead(404);res.end();}
    });
    await new Promise<void>(resolve => broker.listen(0,"127.0.0.1",resolve));
    const address = broker.address() as {port:number};
    const transport = new StdioClientTransport({command:process.execPath,args:[fileURLToPath(new URL("../dist/index.js",import.meta.url))],env:{
      PATH:process.env.PATH ?? "", CHROME_CDP_PORT:new URL(cdpEndpoint).port,
      BROWSER_UPLOAD_DIR:uploadRoot, AIS_BROWSER_MODE:"runtime", _AIS_BROWSER_RUNTIME_ID:"owned-preflight-child",
      BROWSER_SSRF_ALLOW:"127.0.0.0/8,::1/128", AIS_SESSION_ID:"fixture-session", AIS_PANEL_TOKEN:"fixture-token",
      AIS_PANEL_REGISTER_URL:`http://127.0.0.1:${address.port}/api/v1/browser/panel/register`,
    },stderr:"pipe"});
    const client = new Client({name:"workspace-fixture",version:"1"});
    const until = async (predicate:()=>boolean) => {
      const deadline = Date.now()+7000;
      while (!predicate()) {if(Date.now()>deadline) throw new Error("fixture condition timeout");await delay(25);}
    };
    try {
      await client.connect(transport);
      const tools = await client.listTools();
      expect(tools.tools.some(t=>t.name==="browser_wait")).toBe(true);
      const preflight = await client.callTool({name:"browser_status",arguments:{upload_paths:[uploadPath]}});
      const eligibility = JSON.parse((preflight.content as any[])[0].text);
      expect(process.env.BROWSER_UPLOAD_DIR).toBeUndefined();
      expect(eligibility).toMatchObject({ runtime_id:"owned-preflight-child", tabs:[], target_id:null,
        uploads:{ source:"browser_runtime", configured:true, enabled:true, check:{eligible:true,total_bytes:14} } });
      expect(JSON.stringify(eligibility)).not.toContain(uploadRoot);
      const nav = await client.callTool({name:"browser_navigate",arguments:{url:httpUrl}});
      expect(nav.isError).not.toBe(true);
      await until(()=>reports.some(r=>r.state.target_id && r.state.tabs.some((t:any)=>t.url===httpUrl)));
      const state = reports.at(-1).state;
      expect(runtime).toBeTruthy(); expect(state.runtime_id).toBe(runtime);
      queue.push({id:"human-take",runtime_id:runtime,tab_id:null,viewer_id:"human",op:"takeover",args:{},expires_at:Date.now()+30000});
      await until(()=>reports.some(r=>r.results.some((x:any)=>x.id==="human-take" && x.ok)));
      const status = await client.callTool({name:"browser_status",arguments:{upload_paths:[uploadPath]}});
      const humanStatus = JSON.parse((status.content as any[])[0].text);
      expect(humanStatus.control.owner).toBe("human");
      expect(humanStatus.uploads.check.eligible).toBe(true);
      expect(reports.every(r=>!("uploads" in r.state))).toBe(true);
      const denied = await client.callTool({name:"browser_resize",arguments:{preset:"mobile"}});
      expect(denied.isError).toBe(true); expect((denied.content as any[])[0].text).toContain("human_control");
      queue.push({id:"human-release",runtime_id:runtime,tab_id:null,viewer_id:"human",op:"release",args:{},expires_at:Date.now()+30000});
      await until(()=>reports.some(r=>r.results.some((x:any)=>x.id==="human-release" && x.ok)));
      const waited = await client.callTool({name:"browser_wait",arguments:{condition:"url",url:httpUrl,match:"exact",timeout_ms:1000}});
      expect(JSON.parse((waited.content as any[])[0].text).matched).toBe(true);
      expect(paths.every(path=>path.includes("/control/"))).toBe(true); // no legacy report race
    } finally {
      await client.close(); broker.closeAllConnections(); await new Promise<void>(resolve=>broker.close(()=>resolve()));
      rmSync(uploadRoot, { recursive:true, force:true });
      if (parentUploadDir === undefined) delete process.env.BROWSER_UPLOAD_DIR;
      else process.env.BROWSER_UPLOAD_DIR = parentUploadDir;
    }
  },30000);

});
