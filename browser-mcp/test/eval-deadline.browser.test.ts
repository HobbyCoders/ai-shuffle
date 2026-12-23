/** The disclosed deadline stops waiting, not the page's work (#683). */
import { it, expect, vi, afterEach } from "vitest";
import { Session, EVAL_TIMEOUT_MS, EvalTimeoutError } from "../src/session.js";
import { runEval } from "../src/tools/eval.js";
import type { McpToolResult } from "../src/tools/result.js";

const bodyOf = (result: McpToolResult) => {
  const content = result.content[0];
  if (content.type !== "text") throw new Error("expected text");
  return JSON.parse(content.text);
};

afterEach(() => vi.useRealTimers());

it("reports typed timeout errors as unknown, not not_executed", async () => {
  const session = {
    ensurePage: async () => undefined,
    invalidateScreenshot: () => {},
    evaluate: async () => { throw new EvalTimeoutError(EVAL_TIMEOUT_MS); },
  } as unknown as Session;
  const result = await runEval(session, { code: "doSomething()" });
  expect(result.isError).toBe(true);
  expect(bodyOf(result)).toMatchObject({ ok: false, code: "outcome_unknown",
    outcome: "unknown", timed_out: true, timeout_ms: 5000 });
  expect(bodyOf(result).error).toContain("page-side work may still be running");
});

it("passes the caller's deadline on and explains a navigation that lost the result", async () => {
  const deadlines: unknown[] = [];
  const session = {
    ensurePage: async () => undefined,
    invalidateScreenshot: () => {},
    evaluate: async (_fn: unknown, _code: unknown, ms: number) => {
      deadlines.push(ms);
      throw new Error("page.evaluate: Execution context was destroyed, most likely because of a navigation.");
    },
  } as unknown as Session;
  const result = bodyOf(await runEval(session, { code: "location.reload()", timeout_ms: 9000 }));
  await runEval(session, { code: "42" });
  expect(deadlines).toEqual([9000, EVAL_TIMEOUT_MS]);
  expect(result).toMatchObject({ ok: false, code: "outcome_unknown", outcome: "unknown" });
});

it("does not mislabel page closure as a deadline", async () => {
  const session = {
    ensurePage: async () => undefined,
    invalidateScreenshot: () => {},
    evaluate: async () => { throw new Error("Page closed"); },
  } as unknown as Session;
  const result = bodyOf(await runEval(session, { code: "42" }));
  expect(result).toMatchObject({ ok: false, error: "Page closed" });
  expect(result.timed_out).toBeUndefined();
});
