import { describe, it, expect } from "vitest";
import {
  NetworkBuffer,
  cappedConsoleEntry,
  CONSOLE_ENTRY_MAX_CHARS,
} from "../src/buffers.js";
import { compileMatcher, PATTERN_MAX_LEN } from "../src/match.js";
import { parseBatchAction, runBatch, BATCH_MAX_ACTIONS, BATCH_MAX_CHARS } from "../src/tools/batch.js";
import {
  validatePaths,
  isUnderDir,
} from "../src/tools/upload.js";
import { runNetwork, NETWORK_BODY_MAX_BYTES } from "../src/tools/network.js";
import type { Session } from "../src/session.js";
import { errorResult, type McpToolResult } from "../src/tools/result.js";
import { actionFailureReason, notActionableMessage } from "../src/tools/act.js";
import { BrowserRestartingError } from "../src/browser.js";
import type { JsonSchema } from "../src/schemas.js";

/** Identity realpath for the pure upload tests (paths are fictional, not on disk). */
const idRealpath = (p: string) => p;

function firstText(res: McpToolResult): string {
  const t = res.content.find((c) => c.type === "text");
  return t && t.type === "text" ? t.text : "";
}

describe("NetworkBuffer", () => {
  const mkResp = () => ({}) as unknown as import("playwright-core").Response;
  it("keeps ids monotonic even as old entries are evicted", () => {
    const nb = new NetworkBuffer();
    for (let i = 0; i < 600; i++) {
      nb.record({ method: "GET", url: `/${i}`, status: 200, resourceType: "fetch", response: mkResp() });
    }
    // Capacity 500: the oldest were dropped, but ids never rewound.
    expect(nb.length).toBe(500);
    expect(nb.find("req1")).toBeUndefined();
    expect(nb.find("req600")?.url).toBe("/599");
  });
});

describe("compileMatcher", () => {
  it("treats a valid regex as a regex", () => {
    const m = compileMatcher("err?or");
    expect(m("error")).toBe(true);
    expect(m("eror")).toBe(true);
    expect(m("nope")).toBe(false);
    // Regex metachar semantics apply: '.' is any char.
    expect(compileMatcher("a.c")("axc")).toBe(true);
  });
  it("falls back to substring for invalid regex", () => {
    const m = compileMatcher("[unclosed");
    expect(m("has [unclosed here")).toBe(true);
    expect(m("clean")).toBe(false);
  });
  it("treats an over-length pattern as a literal substring (ReDoS guard)", () => {
    // 202 chars, contains regex metachars. As a regex "a." means a + any char;
    // as a literal substring it means the exact text "a.a.a…".
    const literal = "a.".repeat(101);
    expect(literal.length).toBeGreaterThan(PATTERN_MAX_LEN);
    const m = compileMatcher(literal);
    expect(m(literal)).toBe(true); // literal substring present
    expect(m("axax".repeat(60))).toBe(false); // would match as regex, not as substring
  });
});

describe("cappedConsoleEntry", () => {
  it("truncates text and location longer than the per-entry cap", () => {
    const bigText = "x".repeat(CONSOLE_ENTRY_MAX_CHARS + 500);
    const bigLoc = "http://h/" + "y".repeat(CONSOLE_ENTRY_MAX_CHARS + 500);
    const e = cappedConsoleEntry("log", bigText, bigLoc);
    expect(e.level).toBe("log");
    expect(e.text.length).toBe(CONSOLE_ENTRY_MAX_CHARS);
    expect(e.location.length).toBe(CONSOLE_ENTRY_MAX_CHARS);
  });
});

describe("runNetwork body size guard", () => {
  function fakeSession(headers: Record<string, string>, onText: () => string): Session {
    const entry = {
      id: "req1",
      url: "http://h/big",
      status: 200,
      response: { headers: () => headers, text: async () => onText() },
    };
    return {
      ensurePage: async () => undefined,
      findNetworkEntry: (id: string) => (id === "req1" ? entry : undefined),
    } as unknown as Session;
  }

  it("returns a note without reading the body when content-length exceeds the cap", async () => {
    let read = false;
    const session = fakeSession(
      { "content-length": String(NETWORK_BODY_MAX_BYTES + 1) },
      () => {
        read = true;
        return "should not be read";
      },
    );
    const res = await runNetwork(session, { request_id: "req1" });
    const body = JSON.parse(firstText(res));
    expect(read).toBe(false);
    expect(body.note).toMatch(/body too large/);
    expect(body.size).toBe(NETWORK_BODY_MAX_BYTES + 1);
  });

  it("reads a small textual body normally", async () => {
    const session = fakeSession(
      { "content-type": "application/json", "content-length": "5" },
      () => '{"a":1}',
    );
    const res = await runNetwork(session, { request_id: "req1" });
    const body = JSON.parse(firstText(res));
    expect(body.ok).toBe(true);
    expect(body.truncated).toBe(false);
  });
});

describe("parseBatchAction", () => {
  it("rejects invalid JSON, non-object, bad tool, and nested batch", () => {
    expect(parseBatchAction("not json").error).toMatch(/valid JSON/);
    expect(parseBatchAction("[]").error).toMatch(/object/);
    expect(parseBatchAction('{"tool":5}').error).toMatch(/tool must be a string/);
    expect(parseBatchAction('{"tool":"browser_batch"}').error).toMatch(/cannot be nested/);
    expect(parseBatchAction('{"tool":"x","input":[]}').error).toMatch(/input must be an object/);
  });
});

describe("runBatch", () => {
  const okTool = {
    inputSchema: { type: "object", properties: {}, additionalProperties: false } as JsonSchema,
    run: async (): Promise<McpToolResult> => ({ content: [{ type: "text", text: '{"ok":true}' }] }),
  };
  const errTool = {
    inputSchema: { type: "object", properties: {}, additionalProperties: false } as JsonSchema,
    run: async (): Promise<McpToolResult> => ({
      content: [{ type: "text", text: '{"ok":false,"error":"boom"}' }],
      isError: true,
    }),
  };
  const session = {} as Session;

  it("runs actions in order and reports each", async () => {
    const res = await runBatch(
      session,
      { actions: ['{"tool":"a"}', '{"tool":"a"}'] },
      () => okTool,
    );
    const body = JSON.parse(firstText(res));
    expect(body.ok).toBe(true);
    expect(body.count).toBe(2);
    expect(body.results.every((r: { ok: boolean }) => r.ok)).toBe(true);
  });

  it("stops at the first failing tool", async () => {
    const lookup = (name: string) => (name === "bad" ? errTool : okTool);
    const res = await runBatch(
      session,
      { actions: ['{"tool":"a"}', '{"tool":"bad"}', '{"tool":"a"}'] },
      lookup,
    );
    const body = JSON.parse(firstText(res));
    expect(body.ok).toBe(false);
    expect(body.count).toBe(2); // third action never ran
    expect(body.results[1].ok).toBe(false);
  });

  it("validates each action's input against the tool schema", async () => {
    const strictTool = {
      inputSchema: {
        type: "object",
        properties: { n: { type: "integer" } },
        required: ["n"],
        additionalProperties: false,
      } as JsonSchema,
      run: okTool.run,
    };
    const res = await runBatch(session, { actions: ['{"tool":"s","input":{}}'] }, () => strictTool);
    const body = JSON.parse(firstText(res));
    expect(body.ok).toBe(false);
    expect(body.results[0].error).toMatch(/missing required/);
  });

  it("normalizes optional placeholders before dispatching a nested tool", async () => {
    let received: Record<string, unknown> | undefined;
    const tool = {
      inputSchema: {
        type: "object",
        properties: {
          kind: { type: "string" },
          ref: { type: "string" },
          coordinate: { type: "array", items: { type: "number" } },
        },
        required: ["kind"],
        additionalProperties: false,
      } as JsonSchema,
      run: async (_session: Session, input: Record<string, unknown>): Promise<McpToolResult> => {
        received = input;
        return { content: [{ type: "text", text: '{"ok":true}' }] };
      },
    };

    const res = await runBatch(
      session,
      {
        actions: [
          '{"tool":"browser_act","input":{"kind":"hover","ref":"e6","coordinate":[]}}',
        ],
      },
      () => tool,
    );

    expect(res.isError).not.toBe(true);
    expect(received).toEqual({ kind: "hover", ref: "e6" });
  });

  it("treats a body that says ok:false (a timed-out wait) as a failed step and reports what did not run", async () => {
    const timedOut = {
      inputSchema: okTool.inputSchema,
      run: async (): Promise<McpToolResult> => ({ content: [{ type: "text", text: '{"ok":false,"matched":false,"timed_out":true}' }] }),
    };
    const ran: string[] = [];
    const lookup = (name: string) => name === "browser_wait" ? timedOut : {
      inputSchema: okTool.inputSchema,
      run: async (): Promise<McpToolResult> => { ran.push(name); return okTool.run(); },
    };
    const res = await runBatch(session, { actions: ['{"tool":"browser_wait"}', '{"tool":"browser_act"}', '{"tool":"browser_act"}'] }, lookup);
    const body = JSON.parse(firstText(res));
    expect(body).toMatchObject({ ok: false, count: 1, not_run: 2 });
    expect(ran).toEqual([]);
  });

  it("passes a failed step's outcome through so the model knows whether it ran", async () => {
    const unknown = {
      inputSchema: okTool.inputSchema,
      run: async (): Promise<McpToolResult> => ({
        content: [{ type: "text", text: '{"ok":false,"code":"outcome_unknown","error":"outcome_unknown: type may have taken effect","outcome":"unknown"}' }],
        isError: true,
      }),
    };
    const res = await runBatch(session, { actions: ['{"tool":"a"}', '{"tool":"u"}', '{"tool":"a"}'] }, (name) => name === "u" ? unknown : okTool);
    const body = JSON.parse(firstText(res));
    expect(body).toMatchObject({ ok: false, count: 2, not_run: 1 });
    expect(body.results[1]).toEqual({ tool: "u", ok: false, error: "outcome_unknown: type may have taken effect", outcome: "unknown" });
  });

  it("after a step that navigated, runs only observation steps", async () => {
    const calls: string[] = [];
    const tool = (name: string, text = '{"ok":true}') => ({
      inputSchema: { type: "object", properties: { kind: { type: "string" }, ref: { type: "string" }, op: { type: "string" } }, additionalProperties: false } as JsonSchema,
      run: async (): Promise<McpToolResult> => { calls.push(name); return { content: [{ type: "text", text }] }; },
    });
    const lookup = (name: string) => name === "browser_act"
      ? tool(name, '{"ok":true,"url_changed":true,"dom_mutated":"major","snapshot_stale":true}')
      : tool(name);
    const res = await runBatch(session, { actions: [
      '{"tool":"browser_act","input":{"kind":"click","ref":"e1"}}',
      '{"tool":"browser_wait"}',
      '{"tool":"browser_tabs","input":{"op":"list"}}',
      '{"tool":"browser_act","input":{"kind":"click","ref":"e2"}}',
      '{"tool":"browser_snapshot"}',
    ] }, lookup);
    const body = JSON.parse(firstText(res));
    expect(calls).toEqual(["browser_act", "browser_wait", "browser_tabs"]);
    expect(body).toMatchObject({ ok: true, count: 3, not_run: 2 });
    expect(body.stopped).toMatch(/step 1 changed the page .* step 4 \(browser_act\)/);
  });

  it("treats a new tab or a pending dialog as a page change too", async () => {
    for (const text of [
      '{"ok":true,"url_changed":false,"events":[{"type":"new_tab","tab_id":"tab2","url":"about:blank"}]}',
      '{"ok":true,"paused_by_dialog":true,"dialog":{"type":"confirm","message":"sure?"}}',
    ]) {
      const calls: string[] = [];
      const lookup = (name: string) => ({
        inputSchema: okTool.inputSchema,
        run: async (): Promise<McpToolResult> => { calls.push(name); return { content: [{ type: "text", text: calls.length === 1 ? text : '{"ok":true}' }] }; },
      });
      const res = await runBatch(session, { actions: ['{"tool":"browser_act"}', '{"tool":"browser_act"}'] }, lookup);
      expect(calls).toHaveLength(1);
      expect(JSON.parse(firstText(res)).not_run).toBe(1);
    }
  });

  it("keeps every flag the instructions name when a step's summary is cut", async () => {
    const long = { ok: true, actual_value: "x".repeat(500) };
    const flags = {
      unsettled: true, captcha_unavailable: true, redirected_to_origin: "https://login.example", paused_by_dialog: true,
      note: "Answer it with browser_act kind=accept_dialog or dismiss_dialog", events: [{ type: "new_tab", tab_id: "t2" }],
    };
    const run = async (body: object) => JSON.parse(firstText(await runBatch(session, { actions: ['{"tool":"browser_act"}'] },
      () => ({ ...okTool, run: async () => ({ content: [{ type: "text", text: JSON.stringify(body) }] }) })))).results[0];
    const cut = await run({ ...long, ...flags });
    expect(cut.summary).not.toContain("captcha_unavailable");
    expect(cut.carried).toEqual(flags);
    expect(await run(long)).not.toHaveProperty("carried");
    expect(await run({ ok: true, unsettled: true })).not.toHaveProperty("carried"); // the summary shows it whole
  });
  it("leaves room for the final snapshot whatever twenty steps carry", async () => {
    const size = (res: McpToolResult) => JSON.stringify(res.content[0]).length
      + res.content.slice(1).reduce((n, c) => n + (c.type === "text" ? c.text.length : 0), 0);
    const tree = `- button "Final" [ref=e1]\n${"x".repeat(5000)}`;
    const flags = { unsettled: true, captcha_unavailable: true, redirected_to_origin: "https://login.example", paused_by_dialog: false };
    const alerts = (message: string) => Array.from({ length: 10 }, () => ({ type: "dialog", tab_id: "t1", dialog_type: "alert", message, handled: "accepted" }));
    const run = async (clicks: number, page: string, trees: boolean) => {
      const act: McpToolResult = { content: [{ type: "text", text: JSON.stringify({ ok: true, actual_value: page.repeat(500), snapshot_stale: trees,
        ...flags, note: `opened http://192.0.2.1/${page.repeat(5000)}`, events: alerts(page.repeat(500)) }) },
        ...(trees ? [{ type: "text" as const, text: page.repeat(40000) }] : [])] };
      const snap: McpToolResult = { content: [{ type: "text", text: '{"ok":true}' }, { type: "text", text: tree }] };
      const actions = [...Array.from({ length: clicks }, () => '{"tool":"browser_act"}'), '{"tool":"browser_snapshot"}'];
      return runBatch(session, { actions }, (name) => ({ ...okTool, run: async () => name === "browser_snapshot" ? snap : act }));
    };
    const res = await run(13, "a", false);
    expect(size(res)).toBeLessThanOrEqual(BATCH_MAX_CHARS);
    expect(res.content.at(-1)).toEqual({ type: "text", text: tree });
    for (const step of JSON.parse(firstText(res)).results.slice(0, 13)) {
      expect(step.ok).toBe(true);
      expect(step.carried).toMatchObject(flags);
      expect(step.carried.note).toMatch(/^opened http.*\[cut\]$/);
      expect(step.carried.events[0].message).toMatch(/^a+…\[cut\]$/);
      expect(step.carried.events.length + step.carried.events_cut).toBe(10);
    }
    // A new tab is kept ahead of the alerts before it.
    const tab = JSON.stringify({ ok: true, events: [...alerts("a".repeat(500)), { type: "new_tab", tab_id: "t2", url: "https://new.example" }] });
    const opened = await runBatch(session, { actions: ['{"tool":"browser_act"}'] }, () => ({ ...okTool, run: async () => ({ content: [{ type: "text", text: tab }] }) }));
    expect(JSON.parse(firstText(opened)).results[0].carried.events[0]).toMatchObject({ type: "new_tab", tab_id: "t2" });
    // The worst case: every character escaped, and a tree in every step.
    for (const page of ['"', "\\", "\u0001"]) {
      const worst = await run(19, page, true);
      expect(size(worst)).toBeLessThanOrEqual(BATCH_MAX_CHARS);
      expect((worst.content.at(-1) as { text: string }).text).toContain('button "Final" [ref=e1]');
      expect(JSON.parse(firstText(worst)).results[18].carried).toMatchObject(flags);
    }
  });
  it("caps a thrown error like a returned one", async () => {
    const res = await runBatch(session, { actions: ['{"tool":"browser_act"}'] }, () => ({ ...okTool, run: async () => { throw new Error("e".repeat(100000)); } }));
    expect(JSON.parse(firstText(res)).results[0].error).toHaveLength(2000);
  });
  it("keeps the next step at the end of a failed step's error", async () => {
    const run = async (tool: () => Promise<McpToolResult>) => JSON.parse(firstText(await runBatch(session,
      { actions: ['{"tool":"browser_act"}'] }, () => ({ ...okTool, run: tool })))).results[0].error;
    const covered = notActionableMessage("e5", "click", actionFailureReason(["x".repeat(400)]));
    expect(covered.length).toBeGreaterThan(400);
    expect(await run(async () => errorResult(covered))).toBe(covered);
    expect(await run(async () => { throw new BrowserRestartingError(); })).toBe("browser_restarting: the browser is starting again. Wait briefly, then retry.");
  });

  it("rejects empty and over-cap action lists", async () => {
    expect((await runBatch(session, { actions: [] }, () => okTool)).isError).toBe(true);
    const many = Array.from({ length: BATCH_MAX_ACTIONS + 1 }, () => '{"tool":"a"}');
    expect((await runBatch(session, { actions: many }, () => okTool)).isError).toBe(true);
  });

  it("re-emits image blocks from sub-results (screenshot inside a batch)", async () => {
    const imageTool = {
      inputSchema: okTool.inputSchema,
      run: async (): Promise<McpToolResult> => ({
        content: [
          { type: "image", data: "aGVsbG8=", mimeType: "image/jpeg" },
          { type: "text", text: '{"screenshot_id":"s1","width":1280,"height":720}' },
        ],
      }),
    };
    const lookup = (name: string) => (name === "shot" ? imageTool : okTool);
    const res = await runBatch(
      session,
      { actions: ['{"tool":"a"}', '{"tool":"shot"}'] },
      lookup,
    );
    const body = JSON.parse(firstText(res));
    expect(body.ok).toBe(true);
    const images = res.content.filter((c) => c.type === "image");
    expect(images).toEqual([{ type: "image", data: "aGVsbG8=", mimeType: "image/jpeg" }]);
    // summary text still comes from the sub-result's text part
    expect(body.results[1].summary).toMatch(/"width":1280/);
  });
});

describe("upload path allowlist", () => {
  const dir = "/srv/uploads";
  const stat = (size: number, isFile = true) => () => ({ isFile: () => isFile, size });

  it("isUnderDir accepts files inside, rejects the dir itself and escapes", () => {
    expect(isUnderDir("/srv/uploads/a.png", dir)).toBe(true);
    expect(isUnderDir("/srv/uploads", dir)).toBe(false);
    expect(isUnderDir("/srv/uploads/../secret", dir)).toBe(false);
    expect(isUnderDir("/etc/passwd", dir)).toBe(false);
  });

  it("rejects everything when BROWSER_UPLOAD_DIR is unset", () => {
    const r = validatePaths(["/srv/uploads/a.png"], undefined, stat(10), idRealpath);
    expect("error" in r && r.error).toMatch(/BROWSER_UPLOAD_DIR is not set/);
  });

  it.each([10 * 1024 * 1024, 10 * 1024 * 1024 + 1, 100 * 1024 * 1024, 5 * 1024 ** 3])(
    "accepts an in-dir file of %i bytes without a size cap",
    (size) => {
      expect(validatePaths(["/srv/uploads/big.bin"], dir, stat(size), idRealpath)).toEqual({
        paths: ["/srv/uploads/big.bin"],
        totalBytes: size,
      });
    },
  );

  it("sums sizes across files into totalBytes", () => {
    const r = validatePaths(["/srv/uploads/a", "/srv/uploads/b"], dir, stat(1024), idRealpath);
    expect(r).toEqual({ paths: ["/srv/uploads/a", "/srv/uploads/b"], totalBytes: 2048 });
  });

  it("rejects out-of-dir paths regardless of size", () => {
    const result = validatePaths(["/etc/passwd"], dir, stat(100 * 1024 * 1024), idRealpath);
    expect("error" in result && result.error).toMatch(/must be under BROWSER_UPLOAD_DIR/);
  });

  it("rejects non-regular files", () => {
    const result = validatePaths(["/srv/uploads/subdir"], dir, stat(0, false), idRealpath);
    expect("error" in result && result.error).toMatch(/not a regular file/);
  });

  it("checks the allowlist on the REAL path (a symlink escaping the dir is rejected)", () => {
    // Fake realpath: the in-dir symlink resolves to a path OUTSIDE the dir.
    const realpath = (p: string) =>
      p === "/srv/uploads/escape.png" ? "/etc/shadow" : p === dir ? dir : p;
    const r = validatePaths(["/srv/uploads/escape.png"], dir, stat(10), realpath);
    expect("error" in r && r.error).toMatch(/must be under BROWSER_UPLOAD_DIR/);
  });
});
