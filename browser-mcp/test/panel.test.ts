import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import type { Page } from "playwright-core";
import { reportCurrentTarget } from "../src/panel.js";

const ENV_KEYS = ["AIS_SESSION_ID", "AIS_PANEL_TOKEN", "AIS_PANEL_REGISTER_URL"] as const;

/** A stub Response. */
function fakeResponse(ok = true, status = 200): Response {
  return { ok, status } as unknown as Response;
}

/** A minimal Page stub whose CDP session yields the given targetId. */
function fakePage(url: string, targetId: string): Page {
  const cdp = {
    send: vi.fn(async () => ({ targetInfo: { targetId } })),
    detach: vi.fn(async () => undefined),
  };
  const context = { newCDPSession: vi.fn(async () => cdp) };
  return {
    url: vi.fn(() => url),
    context: vi.fn(() => context),
  } as unknown as Page;
}

function setEnv(): void {
  process.env.AIS_SESSION_ID = "sess-1";
  process.env.AIS_PANEL_TOKEN = "tok-1";
  process.env.AIS_PANEL_REGISTER_URL = "http://panel.local/register";
}

function clearEnv(): void {
  for (const k of ENV_KEYS) delete process.env[k];
}

describe("reportCurrentTarget", () => {
  let errSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    errSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
    errSpy.mockRestore();
    clearEnv();
  });

  it("posts the correct body on success for a real page", async () => {
    setEnv();
    const fetchMock = vi.fn(async () => fakeResponse(true, 200));
    vi.stubGlobal("fetch", fetchMock);
    const page = fakePage("https://example.com/app", "TARGET-123");

    reportCurrentTarget(page, "tab7");

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://panel.local/register");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("origin")).toBe(new URL(url).origin);
    expect(init.redirect).toBe("error");
    expect((init.headers as Record<string, string>)["content-type"]).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({
      session_id: "sess-1",
      token: "tok-1",
      target_id: "TARGET-123",
      tab_id: "tab7",
      url: "https://example.com/app",
    });
    expect(errSpy).not.toHaveBeenCalled();
  });

  it("posts nulls for target_id/tab_id/url when page is null", async () => {
    setEnv();
    const fetchMock = vi.fn(async () => fakeResponse(true, 200));
    vi.stubGlobal("fetch", fetchMock);

    reportCurrentTarget(null);

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      session_id: "sess-1",
      token: "tok-1",
      target_id: null,
      tab_id: null,
      url: null,
    });
  });
});
