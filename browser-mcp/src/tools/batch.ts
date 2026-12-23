/**
 * browser_batch: run several other tools in one call, sequentially. It stops at
 * the first failed step (an error, or a body that says ok:false), and after a
 * step that changed the page it runs on only through observation steps, since
 * later actions were planned against a page that no longer exists. The result
 * says which steps ran, how the failed one ended (outcome) and how many did
 * not run. Atomic w.r.t. other sessions' calls because the dispatcher
 * runs it inside a single runExclusive turn; the inner tools are therefore
 * invoked directly (NOT re-entering runExclusive, which would deadlock).
 *
 * Encoding: to keep the schema floor intact (array-of-primitives only), each
 * action is a JSON STRING of `{"tool":"browser_...","input":{...}}`. We parse
 * and validate each server-side with the same validator the dispatcher uses. A
 * batch may not contain another batch, and is capped at {@link BATCH_MAX_ACTIONS}.
 */

import type { Session } from "../session.js";
import { jsonResult, errorResult, capText, type McpToolResult, type McpContent } from "./result.js";
import { normalizeOptionalInput, validateInput, type JsonSchema } from "../schemas.js";

export const BATCH_MAX_ACTIONS = 20;
/** Chars of each item's result text surfaced in the batch summary. */
const SUMMARY_MAX_CHARS = 400;
/** Chars of the failed step's error. One per batch, and its last sentence says what to do. */
const ERROR_MAX_CHARS = 2000;
/** Flags the server instructions tell an agent to act on, kept when a summary is cut. */
const CARRIED_FLAGS = ["unsettled", "captcha_unavailable", "redirected_to_origin", "paused_by_dialog"] as const;
/**
 * Budget for one carried text and for a step's carried events, in characters of
 * the final output (see {@link cost}). Page text fills these fields, and 20 such
 * steps must still leave room for the final observation.
 */
const CARRIED_TEXT_COST = 300;
const CARRIED_EVENTS_COST = 600;
const EVENT_TEXT_COST = 120;
const CUT = "…[cut]";
/** Shared text budget, including the summary and step labels (images are separate). */
export const BATCH_MAX_CHARS = 80000;

export interface BatchInput {
  actions: string[];
}

export interface ParsedAction {
  tool: string;
  input: Record<string, unknown>;
}

export interface BatchItemResult {
  tool: string;
  ok: boolean;
  summary?: string;
  /** What the cut-off summary may have lost ({@link carriedFields}). */
  carried?: Record<string, unknown>;
  error?: string;
  outcome?: string;
}

/**
 * Tools that only look. After a step that changed the page (navigated, opened
 * a tab or a dialog), the rest of the batch was planned against a page that is
 * gone, so the batch runs on only while the next steps are observations.
 */
const OBSERVE_TOOLS: ReadonlySet<string> = new Set([
  "browser_status", "browser_snapshot", "browser_screenshot", "browser_find",
  "browser_read_text", "browser_console", "browser_network", "browser_wait",
]);

function isObservation(action: ParsedAction): boolean {
  if (OBSERVE_TOOLS.has(action.tool)) return true;
  // browser_record start injects the recorder and throttles the tab, and mark
  // changes the recording; only stop just reads what was recorded.
  if (action.tool === "browser_record") return action.input.action === "stop";
  return action.tool === "browser_tabs" && action.input.op === "list";
}

/** Did this step leave the page different from what later steps were planned against? */
function changedPage(tool: string, input: Record<string, unknown>, body: Record<string, unknown> | undefined): boolean {
  if (tool === "browser_navigate" || tool === "browser_resize") return true;
  if (tool === "browser_tabs" && input.op !== "list") return true;
  if (!body) return false;
  return body.url_changed === true || body.paused_by_dialog === true || Array.isArray(body.events) && body.events.some(
    (e) => typeof e === "object" && e !== null && ((e as Record<string, unknown>).type === "new_tab" || (e as Record<string, unknown>).handled === "pending"),
  );
}

function parseBody(raw: string): Record<string, unknown> | undefined {
  try {
    const parsed: unknown = JSON.parse(raw);
    return typeof parsed === "object" && parsed !== null && !Array.isArray(parsed) ? parsed as Record<string, unknown> : undefined;
  } catch {
    return undefined;
  }
}

/** Characters a value takes in the output: the summary is JSON inside a JSON string. */
const cost = (value: unknown): number => JSON.stringify(JSON.stringify(value)).length;

function clip(value: string, maxCost: number): string {
  if (cost(value) <= maxCost) return value;
  let end = Math.min(value.length, maxCost);
  while (end > 0 && cost(value.slice(0, end) + CUT) > maxCost) end = Math.floor(end * 0.9);
  return capText(value, end).text + CUT;
}

/** The flags, and as much of the note and events as fits; what is left out is marked. */
function carriedFields(body: Record<string, unknown>): Record<string, unknown> {
  const carried: Record<string, unknown> = {};
  for (const key of CARRIED_FLAGS) {
    const value = body[key];
    if (value !== undefined) carried[key] = typeof value === "string" ? clip(value, CARRIED_TEXT_COST) : value;
  }
  if (typeof body.note === "string") carried.note = clip(body.note, CARRIED_TEXT_COST);
  if (Array.isArray(body.events) && body.events.length) {
    const events = (body.events as Array<Record<string, unknown>>).map((event) => Object.fromEntries(
      Object.entries(event).map(([key, value]) => [key, typeof value === "string" ? clip(value, EVENT_TEXT_COST) : value])));
    // A new tab asks for a next step; an accepted alert does not.
    events.sort((a, b) => Number(b.type === "new_tab") - Number(a.type === "new_tab"));
    const kept: typeof events = [];
    for (const event of events) {
      if (cost([...kept, event]) > CARRIED_EVENTS_COST) break;
      kept.push(event);
    }
    carried.events = kept;
    if (kept.length < events.length) carried.events_cut = events.length - kept.length;
  }
  return carried;
}

/** A tool the batch can dispatch to (subset of the full ToolDefinition). */
export interface BatchTool {
  inputSchema: JsonSchema;
  run: (session: Session, input: Record<string, unknown>) => Promise<McpToolResult>;
}

/**
 * Parse one action string into { tool, input }. Enforces: valid JSON, object
 * shape, string `tool`, object `input` (defaulting to {}), and the no-nested-
 * batch rule. Does NOT validate against the tool's schema (the caller does that
 * once it has resolved the tool).
 */
export function parseBatchAction(raw: unknown): { action?: ParsedAction; error?: string } {
  if (typeof raw !== "string") return { error: "each action must be a JSON string" };
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { error: `action is not valid JSON: ${raw.slice(0, 80)}` };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return { error: "each action must decode to an object" };
  }
  const obj = parsed as Record<string, unknown>;
  if (typeof obj.tool !== "string") {
    return { error: "action.tool must be a string" };
  }
  if (obj.tool === "browser_batch") {
    return { error: "browser_batch cannot be nested" };
  }
  // One clip per call: batching could hold the workspace for minutes.
  if (obj.tool === "browser_watch") return { error: "call browser_watch separately" };
  let input: Record<string, unknown> = {};
  if (obj.input !== undefined) {
    if (typeof obj.input !== "object" || obj.input === null || Array.isArray(obj.input)) {
      return { error: "action.input must be an object" };
    }
    input = obj.input as Record<string, unknown>;
  }
  return { action: { tool: obj.tool, input } };
}

function firstText(result: McpToolResult): string {
  const t = result.content.find((c: McpContent) => c.type === "text");
  return t && t.type === "text" ? t.text : "";
}

/**
 * Execute a batch. `lookup` resolves a tool name to its schema + handler (wired
 * by tools/index.ts to avoid an import cycle). Stops at the first failing item;
 * every attempted item appears in `results`.
 */
export async function runBatch(
  session: Session,
  input: BatchInput,
  lookup: (name: string) => BatchTool | undefined,
): Promise<McpToolResult> {
  const actions = input.actions;
  if (actions.length === 0) {
    return errorResult("`actions` must not be empty");
  }
  if (actions.length > BATCH_MAX_ACTIONS) {
    return errorResult(`too many actions: ${actions.length} (max ${BATCH_MAX_ACTIONS})`);
  }

  const results: BatchItemResult[] = [];
  const observations: Array<{ index: number; tool: string; result: McpToolResult; important: boolean }> = [];
  let allOk = true;
  let stopped: string | undefined;
  let changedAt = -1;

  for (const [index, raw] of actions.entries()) {
    const { action, error } = parseBatchAction(raw);
    if (error || !action) {
      results.push({ tool: "?", ok: false, error: `invalid_input: ${error ?? "parse error"}`, outcome: "not_executed" });
      allOk = false;
      break;
    }
    if (changedAt >= 0 && !isObservation(action)) {
      stopped = `step ${changedAt + 1} changed the page (navigation, new tab or dialog), so step ${index + 1} ` +
        `(${action.tool}) and later steps were not run. Observe the new page, then continue.`;
      break;
    }
    const tool = lookup(action.tool);
    if (!tool) {
      results.push({ tool: action.tool, ok: false, error: `invalid_input: unknown tool: ${action.tool}`, outcome: "not_executed" });
      allOk = false;
      break;
    }
    const normalizedInput = normalizeOptionalInput(tool.inputSchema, action.input);
    const valid = validateInput(tool.inputSchema, normalizedInput);
    if (!valid.ok) {
      results.push({ tool: action.tool, ok: false, error: `invalid_input: ${valid.error ?? "invalid input"}`, outcome: "not_executed" });
      allOk = false;
      break;
    }

    let res: McpToolResult;
    try {
      session.agentAdmission?.();
      // Direct call: the batch itself already holds the runExclusive turn.
      res = await tool.run(session, normalizedInput);
    } catch (err) {
      const message = (err instanceof Error ? err.message : String(err)).slice(0, ERROR_MAX_CHARS);
      results.push({ tool: action.tool, ok: false, error: message, ...(message.startsWith("human_control") ? { outcome: "not_executed" } : {}) });
      allOk = false;
      break;
    }

    const first = firstText(res);
    const body = parseBody(first);
    const summary = first.slice(0, SUMMARY_MAX_CHARS);
    // Keep complete observations until we can allocate the shared output budget.
    // A navigate/act can carry a fresh tree too; it must not disappear just
    // because it is not classified as an observation for control flow.
    if (isObservation(action) || res.content.length > 1 || body?.snapshot_stale === true) {
      observations.push({ index, tool: action.tool, result: res,
        important: action.tool === "browser_navigate" || body?.snapshot_stale === true });
    }
    // A tool can answer without isError and still say it did not get there
    // (browser_wait timing out reports ok:false): that also ends the batch.
    if (res.isError || body?.ok === false) {
      const outcome = typeof body?.outcome === "string" ? body.outcome : undefined;
      const err = typeof body?.error === "string" ? body.error.slice(0, ERROR_MAX_CHARS) : summary || "tool error";
      results.push({ tool: action.tool, ok: false, error: err, ...(outcome ? { outcome } : {}) });
      allOk = false;
      break;
    }
    const carried = first.length > SUMMARY_MAX_CHARS && body ? carriedFields(body) : {};
    results.push({ tool: action.tool, ok: true, summary, ...(Object.keys(carried).length ? { carried } : {}) });
    if (body?.paused_by_dialog === true && index < actions.length - 1) {
      // Every later step would only be refused with dialog_open.
      stopped = `step ${index + 1} opened a dialog that waits for an answer, so later steps were not run. ` +
        "Answer it with browser_act kind=accept_dialog or dismiss_dialog.";
      break;
    }
    if (changedAt < 0 && changedPage(action.tool, normalizedInput, body)) changedAt = index;
  }

  const notRun = actions.length - results.length;
  const out = jsonResult({
    ok: allOk,
    count: results.length,
    not_run: notRun,
    ...(stopped ? { stopped } : {}),
    results,
  });
  let remaining = Math.max(0, BATCH_MAX_CHARS - JSON.stringify(out.content).length);
  const kept = new Map<number, McpContent[]>();
  // Reserve labels and screenshot metadata first so even a huge final tree
  // cannot orphan an image. Then prioritize the last observation and fresh trees.
  const labels = new Map(observations.map(o => [o.index, `Step ${o.index + 1} (${o.tool}):`]));
  remaining = Math.max(0, remaining - [...labels.values()].reduce((n, label) => n + label.length + 2, 0));
  const priority = [...observations].reverse();
  const last = priority[0];
  const images = priority.filter(o => o.result.content.some(c => c.type === "image"));
  const rest = priority.filter(o => !images.includes(o) && o !== last);
  const ordered = [...images, ...(last && !images.includes(last) ? [last] : []),
    ...rest.filter(o => o.important), ...rest.filter(o => !o.important)];
  for (const o of ordered) {
    const label = labels.get(o.index)!;
    const content: McpContent[] = [{ type: "text", text: label }];
    const reserved = ordered.slice(ordered.indexOf(o) + 1).filter(next => next.important).length * 1200;
    // What is reserved for earlier trees never takes more than half from the last one.
    const available = Math.max(0, remaining - reserved, o === last ? Math.floor(remaining / 2) : 0);
    const allowance = o === last || o.important || o.result.content.some(c => c.type === "image")
      ? available : Math.min(1200, available);
    let budget = Math.max(0, allowance);
    for (const c of o.result.content) {
      if (c.type !== "text") { content.push(c); continue; }
      const marker = "\n[batch output truncated; call this tool separately for the rest]";
      const value = c.text.length <= budget ? c.text
        : budget >= marker.length ? capText(c.text, budget - marker.length).text + marker : "";
      if (value) content.push({ ...c, text: value });
      budget -= value.length;
      remaining -= value.length;
    }
    kept.set(o.index, content);
  }
  for (const o of observations) out.content.push(...(kept.get(o.index) ?? []));
  return out;
}