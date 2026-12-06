/**
 * Round-9 audit, item 8a: the browser tool contract stated up front, and
 * browser_act refreshing a stale screenshot instead of only erroring. The
 * contract was rewritten later (one loop, one staleness rule, error outcomes);
 * these assertions pin its current wording.
 *
 * Twelve contract errors across one audit set: stale_ref after navigation,
 * stale_screenshot after a prior act, "exactly one of ref or coordinate" on
 * scroll, condition="selector" on browser_wait. None of those rules were in
 * the tool descriptions the model reads first.
 */
import { describe, it, expect } from "vitest";
import { runAct } from "../src/tools/act.js";
import type { Session } from "../src/session.js";
import type { McpToolResult } from "../src/tools/result.js";

function texts(res: McpToolResult): string[] {
  return res.content.filter((c) => c.type === "text").map((c) => (c as { text: string }).text);
}

/** A session whose stale screenshot can or cannot be re-validated. */
function staleSession(revalidates: boolean, calls: string[]): Session {
  return {
    ensurePage: async () => ({ url: () => "http://app.test/", mouse: { click: async () => { calls.push("click"); } } }),
    bringToFront: async () => {},
    hasValidScreenshot: () => false,
    latestScreenshotId: () => "s1",
    currentTabId: () => "tab1",
    currentUrl: () => "http://app.test/",
    eventMark: () => 0,
    eventsSince: () => [],
    settleAdoptions: async () => {},
    allowScreenshotRevalidation: () => {},
    tryRevalidateViewportScreenshot: async () => { calls.push("revalidate"); return revalidates; },
    toViewportPoint: async (c: [number, number]) => c,
    invalidateScreenshot: () => {},
    beginWatch: async () => {},
    disposeWatch: async () => {},
    settle: async () => ({ urlChanged: false, domMutated: "none" }),
    resolveRef: () => { throw new Error("no refs here"); },
    checkCaptcha: async () => "none" as const,
  } as unknown as Session;
}

describe("browser_act on a stale screenshot", () => {
  it("re-validates an unchanged viewport and proceeds, saying so", async () => {
    const calls: string[] = [];
    const res = await runAct(staleSession(true, calls), { kind: "click", coordinate: [10, 10] });
    expect(res.isError).toBeFalsy();
    expect(calls).toEqual(["revalidate", "click"]);
    const body = JSON.parse(texts(res)[0]) as Record<string, unknown>;
    expect(body.ok).toBe(true);
    expect(body.screenshot_refreshed).toBe(true);
  });
  it("otherwise answers stale_screenshot with a fresh capture attached instead of a bare error", async () => {
    const calls: string[] = [];
    const session = staleSession(false, calls);
    // The fresh capture comes from runScreenshot; stub the page it needs.
    (session as unknown as { ensurePage: () => Promise<unknown> }).ensurePage = async () => ({
      url: () => "http://app.test/",
      evaluate: async () => ({ scrollW: 800, scrollH: 600, innerW: 800, innerH: 600, scrollX: 0, scrollY: 0 }),
      screenshot: async () => Buffer.from("jpeg-bytes"),
    });
    (session as unknown as { setLastScreenshot: (m: unknown) => string }).setLastScreenshot = () => "s2";
    const res = await runAct(session, { kind: "click", coordinate: [10, 10] });
    expect(res.isError).toBe(true);
    expect(calls).toEqual(["revalidate"]);
    const body = JSON.parse(texts(res)[0]) as Record<string, unknown>;
    expect(body).toMatchObject({ ok: false, code: "stale_screenshot", outcome: "not_executed" });
    expect(String(body.error)).toMatch(/^stale_screenshot: .*Nothing was done/);
    expect(String(body.error)).toMatch(/fresh viewport screenshot is attached/);
    expect(JSON.parse(texts(res)[1]).screenshot_id).toBe("s2");
    expect(res.content.some((c) => c.type === "image")).toBe(true);
  });
});
