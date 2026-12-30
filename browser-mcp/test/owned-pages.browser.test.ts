/**
 * Which tabs a runtime owns, against a real Chromium: its popups close with it,
 * and the app's record names every tab for when cleanup never runs.
 */
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { spawn, execSync, type ChildProcess } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { stopBrowser } from "./browser-process.js";
import { BrowserManager } from "../src/browser.js";
import { Session } from "../src/session.js";
import { compilePolicy } from "../src/ssrf.js";

function findBrowser(): string | null {
  if (process.env.CHROMIUM_PATH) return process.env.CHROMIUM_PATH;
  if (process.platform === "win32") return null;
  for (const cmd of ["chromium", "chromium-browser", "google-chrome-stable", "google-chrome"]) {
    try {
      const p = execSync(`command -v ${cmd}`, { stdio: ["ignore", "pipe", "ignore"] }).toString().trim();
      if (p) return p;
    } catch { /* not found */ }
  }
  return null;
}

const browserPath = findBrowser();

describe.skipIf(!browserPath)("tabs a runtime owns", () => {
  let proc: ChildProcess;
  let dir: string;
  let endpoint: string;
  let silent: Server; // accepts requests and never answers
  let silentUrl: string;
  const runtime = (file?: string | null) => {
    if (file) process.env._AIS_BROWSER_PAGES_FILE = file;
    const manager = new BrowserManager({ endpoint, ssrfPolicy: compilePolicy({ BROWSER_SSRF_ALLOW: "127.0.0.0/8" }) });
    delete process.env._AIS_BROWSER_PAGES_FILE;
    return { manager, session: new Session(manager) };
  };
  // What the app closes when this runtime is killed.
  const recorded = (file: string) => readFileSync(file, "utf8").trim().split("\n").sort();
  const link = () => { // an ordinary new-tab link: the page gets no handle on it
    document.body.innerHTML = '<a target="_blank">open</a>';
    const a = document.querySelector("a")!;
    a.href = (window as unknown as { silentUrl: string }).silentUrl;
    a.click();
  };
  const pages = async () =>
    ((await (await fetch(`${endpoint}/json/list`)).json()) as Array<{ id: string; type: string }>)
      .filter((t) => t.type === "page").map((t) => t.id).sort();

  beforeAll(async () => {
    dir = mkdtempSync(join(tmpdir(), "browser-mcp-owned-"));
    proc = spawn(browserPath!, ["--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage", "--disable-popup-blocking",
      "--remote-debugging-port=0", `--user-data-dir=${dir}`, "about:blank"], { stdio: "ignore", detached: process.platform !== "win32" });
    await vi.waitFor(() => { if (!existsSync(join(dir, "DevToolsActivePort"))) throw new Error("not up yet"); }, { timeout: 15000 });
    endpoint = `http://127.0.0.1:${readFileSync(join(dir, "DevToolsActivePort"), "utf8").split("\n")[0]}`;
    silent = createServer(() => undefined);
    await new Promise<void>((done) => silent.listen(0, "127.0.0.1", done));
    silentUrl = `http://127.0.0.1:${(silent.address() as AddressInfo).port}/`;
  }, 30000);
  afterAll(async () => {
    silent?.closeAllConnections();
    silent?.close();
    await stopBrowser(proc);
    rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  });

  it.each([[false], [true]])("closes its popups and records its tabs (record file: %s)", async (recorded) => {
    const file = join(dir, randomUUID());
    if (recorded) process.env._AIS_BROWSER_PAGES_FILE = file;
    const before = await pages();
    const manager = new BrowserManager({ endpoint });
    delete process.env._AIS_BROWSER_PAGES_FILE;
    const session = new Session(manager);
    const page = await session.ensurePage();
    expect(page.url()).toBe("about:blank");
    expect(await page.evaluate(() => history.length)).toBe(1);
    await page.setContent('<a href="about:blank" target="_blank" rel="noopener">open</a>');
    await page.evaluate(() => document.querySelector("a")!.click()); // a mouse click waits for frames
    await expect.poll(() => session.eventsSince(0).length).toBe(1);
    const opened = (await pages()).filter((id) => !before.includes(id));
    expect(opened).toHaveLength(2);
    if (recorded) await expect.poll(() => readFileSync(file, "utf8").trim().split("\n").sort()).toEqual(opened);
    else expect(existsSync(file)).toBe(false);
    await manager.cleanup();
    await expect.poll(pages).toEqual(before);
  }, 30000);

  it.each([
    ["stays open", 3, async () => undefined],
    ["is closed as a tab", 2, async (session: Session, tab: string) => { await session.closeTab(tab); }],
    ["closes itself", 2, async (_: Session, __: string, close: () => Promise<unknown>) => { await close(); }],
  ])("owns a popup that is still loading when its opener %s", async (_, left, end) => {
    const [file, otherFile] = [join(dir, randomUUID()), join(dir, randomUUID())];
    const initial = await pages();
    const other = runtime(otherFile); // a live chat with the same kind of popup
    const { manager, session } = runtime(file);
    // Both first: Playwright cannot connect while a popup is loading.
    for (const page of [await other.session.ensurePage(), await session.ensurePage()]) {
      await page.evaluate((url) => { Object.assign(window, { silentUrl: url }); }, silentUrl);
      await page.evaluate(link);
    }
    await expect.poll(async () => (await pages()).length).toBe(initial.length + 4);
    const theirs = recorded(otherFile);
    expect(theirs).toHaveLength(2);
    const opener = await session.ensurePage();
    const tab = session.currentTabId()!;
    await session.createTab();
    const opened = (await pages()).filter((id) => !initial.includes(id) && !theirs.includes(id));
    expect(opened).toHaveLength(3);
    await end(session, tab, () => opener.evaluate(() => window.close()).catch(() => undefined));
    // A live runtime keeps its popup, whatever happened to the opener.
    await expect.poll(async () => (await pages()).filter((id) => opened.includes(id)).length).toBe(left);
    expect(recorded(file)).toEqual(opened);
    await manager.cleanup();
    await expect.poll(pages).toEqual([...initial, ...theirs].sort());
    await other.manager.cleanup();
    await expect.poll(pages).toEqual(initial);
  }, 30000);

  it.each([["the records folder cannot be read", "missing"], ["there is no record", null]])(
    "closes a popup that is still loading when %s", async (_, folder) => {
      const before = await pages();
      const { manager, session } = runtime(folder && join(dir, folder, randomUUID()));
      const page = await session.ensurePage();
      await page.evaluate((url) => { Object.assign(window, { silentUrl: url }); }, silentUrl);
      await page.evaluate(link);
      await expect.poll(async () => (await pages()).length).toBe(before.length + 2);
      await manager.cleanup();
      await expect.poll(pages).toEqual(before);
    }, 30000);

  it("owns popups of popups that opened while the connection was down", async () => {
    const file = join(dir, randomUUID());
    const before = await pages();
    const { manager, session } = runtime(file);
    await (await session.ensurePage()).evaluate(() => {
      function chain(depth: number) { // each popup opens the next one itself
        const popup = window.open("about:blank") as Window & typeof globalThis;
        if (depth > 1) popup.setTimeout(`(${chain})(${depth - 1})`);
      }
      setTimeout(() => chain(4), 300);
    });
    await (manager as unknown as { browser: { close(): Promise<void> } }).browser.close();
    await expect.poll(async () => (await pages()).length).toBe(before.length + 5);
    expect(recorded(file)).toHaveLength(1);
    await manager.newPage();
    expect(recorded(file)).toEqual((await pages()).filter((id) => !before.includes(id)));
    await manager.cleanup();
    await expect.poll(pages).toEqual(before);
  }, 30000);

  it("keeps one page no runtime owns, also when two runtimes end together", async () => {
    const records = join(dir, "records");
    mkdirSync(records);
    const chat = async () => {
      process.env._AIS_BROWSER_PAGES_FILE = join(records, randomUUID());
      const manager = new BrowserManager({ endpoint });
      delete process.env._AIS_BROWSER_PAGES_FILE;
      await new Session(manager).ensurePage();
      return manager;
    };
    const version = async () => ((await (await fetch(`${endpoint}/json/version`)).json()) as { webSocketDebuggerUrl: string }).webSocketDebuggerUrl;
    const browser = await version();
    const initial = await pages();
    const first = await Promise.all([chat(), chat()]);
    for (const id of initial) await fetch(`${endpoint}/json/close/${id}`);
    await expect.poll(async () => (await pages()).length).toBe(2);
    await Promise.all(first.map((manager) => manager.cleanup()));
    await expect.poll(async () => (await pages()).length).toBeLessThanOrEqual(2);
    const spare = await pages();
    expect(spare.length).toBeGreaterThan(0);
    // The page stays, so later runtimes do not add another one.
    // Neither is a record: the page below must keep counting as nobody's.
    writeFileSync(join(records, "backup.txt"), spare.join("\n"));
    symlinkSync(join(records, "backup.txt"), join(records, randomUUID()));
    for (let cycle = 0; cycle < 2; cycle += 1) {
      await Promise.all((await Promise.all([chat(), chat()])).map((manager) => manager.cleanup()));
      await expect.poll(pages).toEqual(spare);
    }
    expect(await version()).toBe(browser);
  }, 30000);
});
