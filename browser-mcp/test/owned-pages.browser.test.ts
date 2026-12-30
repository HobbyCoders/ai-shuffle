/**
 * Which tabs a runtime owns, against a real Chromium: its popups close with it,
 * and the app's record names every tab for when cleanup never runs.
 */
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { spawn, execSync, type ChildProcess } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { stopBrowser } from "./browser-process.js";
import { BrowserManager } from "../src/browser.js";
import { Session } from "../src/session.js";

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
  const pages = async () =>
    ((await (await fetch(`${endpoint}/json/list`)).json()) as Array<{ id: string; type: string }>)
      .filter((t) => t.type === "page").map((t) => t.id).sort();

  beforeAll(async () => {
    dir = mkdtempSync(join(tmpdir(), "browser-mcp-owned-"));
    proc = spawn(browserPath!, ["--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
      "--remote-debugging-port=0", `--user-data-dir=${dir}`, "about:blank"], { stdio: "ignore", detached: process.platform !== "win32" });
    await vi.waitFor(() => { if (!existsSync(join(dir, "DevToolsActivePort"))) throw new Error("not up yet"); }, { timeout: 15000 });
    endpoint = `http://127.0.0.1:${readFileSync(join(dir, "DevToolsActivePort"), "utf8").split("\n")[0]}`;
  }, 30000);
  afterAll(async () => {
    await stopBrowser(proc);
    rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
  });

  it.each([[false], [true]])("closes its popups and records its tabs (record file: %s)", async (recorded) => {
    const file = join(dir, "runtime-1");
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

  it("keeps one page no runtime owns, also when two runtimes end together", async () => {
    const records = join(dir, "records");
    mkdirSync(records);
    const chat = async (name: string) => {
      process.env._AIS_BROWSER_PAGES_FILE = join(records, name);
      const manager = new BrowserManager({ endpoint });
      delete process.env._AIS_BROWSER_PAGES_FILE;
      await new Session(manager).ensurePage();
      return manager;
    };
    const version = async () => ((await (await fetch(`${endpoint}/json/version`)).json()) as { webSocketDebuggerUrl: string }).webSocketDebuggerUrl;
    const browser = await version();
    const initial = await pages();
    const first = await Promise.all([chat("a"), chat("b")]);
    for (const id of initial) await fetch(`${endpoint}/json/close/${id}`);
    await expect.poll(async () => (await pages()).length).toBe(2);
    await Promise.all(first.map((manager) => manager.cleanup()));
    await expect.poll(async () => (await pages()).length).toBeLessThanOrEqual(2);
    const spare = await pages();
    expect(spare.length).toBeGreaterThan(0);
    // The page stays, so later runtimes do not add another one.
    for (const names of [["c", "d"], ["e", "f"]]) {
      await Promise.all((await Promise.all(names.map(chat))).map((manager) => manager.cleanup()));
      await expect.poll(pages).toEqual(spare);
    }
    expect(await version()).toBe(browser);
  }, 30000);
});
