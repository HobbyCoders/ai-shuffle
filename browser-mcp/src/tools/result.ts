/**
 * Shared helpers for shaping MCP tool results. Tool text payloads are compact
 * JSON so downstream models get a stable, terse contract.
 */

export interface McpTextContent {
  type: "text";
  text: string;
  [key: string]: unknown;
}

export interface McpImageContent {
  type: "image";
  data: string;
  mimeType: string;
  [key: string]: unknown;
}

export interface McpAudioContent {
  type: "audio";
  data: string;
  mimeType: "audio/pcm";
  [key: string]: unknown;
}

export type McpContent = McpTextContent | McpImageContent | McpAudioContent;

export interface McpToolResult {
  content: McpContent[];
  isError?: boolean;
  [key: string]: unknown;
}

export function text(value: string): McpTextContent {
  return { type: "text", text: value };
}

/** JSON body plus an optional trailing human/agent-readable block (e.g. a snapshot). */
export function jsonResult(body: Record<string, unknown>, trailing?: string): McpToolResult {
  const parts: McpContent[] = [text(JSON.stringify(body))];
  if (trailing !== undefined && trailing !== "") parts.push(text(trailing));
  return { content: parts };
}

/**
 * Cap a text payload to `maxChars`, cutting at a UTF-16 boundary that never
 * splits a surrogate pair (a lone surrogate is not valid Unicode, and strict
 * JSON consumers reject its escape). Returns the (possibly shortened) text plus
 * the original length so callers can attach a self-describing truncation note
 * in their own vocabulary.
 */
export function capText(
  value: string,
  maxChars: number,
): { text: string; truncated: boolean; fullChars: number } {
  const fullChars = value.length;
  if (fullChars <= maxChars) return { text: value, truncated: false, fullChars };
  let end = maxChars;
  const last = value.charCodeAt(end - 1);
  if (end > 0 && last >= 0xd800 && last <= 0xdbff) end -= 1;
  return { text: value.slice(0, end), truncated: true, fullChars };
}

/**
 * A page that rendered nothing looks exactly like a successful read of an empty
 * page: ok:true, ref_count:0, no text. Models have shipped broken UIs off that
 * silence, so an empty result says out loud that it is suspicious. Returns the
 * warning to attach, or undefined when the page clearly rendered something.
 *
 * `renderedText` is whatever content the tool is about to return (extracted
 * prose). Below this many non-whitespace characters a page has effectively
 * painted nothing — a bare <body>, an app that failed to mount, a fetch that
 * errored before first paint.
 */
export const MEANINGFUL_CONTENT_CHARS = 40;

export function emptyContentWarning(renderedText: string): string | undefined {
  if (renderedText.replace(/\s+/g, "").length < MEANINGFUL_CONTENT_CHARS) {
    return BLANK_PAGE_WARNING;
  }
  return undefined;
}

export const BLANK_PAGE_WARNING =
  "page rendered no content — likely a blank/errored app; check browser_console " +
  "and browser_network, and confirm the page finished loading, before treating " +
  "this as success";

export const NO_REFS_NOTE =
  "no actionable refs yet (ref_count 0) — this snapshot alone does not establish " +
  "whether the app is ready or failed. It may still be loading, or show prose, " +
  "an image or canvas. Use browser_wait for a known readiness condition, " +
  "browser_read_text or browser_screenshot to inspect it; coordinates require a fresh screenshot.";

/** What the page says about itself; `textChars` < 0 means we could not measure. */
export interface PageContent {
  title: string;
  textChars: number;
  visibleMedia?: boolean;
}

/**
 * Judge emptiness from the PAGE, never from a filtered snapshot.
 *
 * The old heuristic measured the interactive-filtered snapshot, so any page
 * whose content is not clickable — a canvas fixture, a rendered login form, a
 * prose page — was announced as "rendered no content" while it was plainly
 * fine. A title alone also does not prove the app mounted. Zero refs are a
 * routing hint; describe observed content without diagnosing app failure.
 */
export function contentWarning(
  page: PageContent,
  refCount?: number,
): string | undefined {
  const measured = page.textChars >= 0;
  const blank = page.title.trim() === "" && page.textChars < MEANINGFUL_CONTENT_CHARS;
  if (refCount === 0) {
    return NO_REFS_NOTE + (measured && page.textChars === 0 && page.visibleMedia === false
      ? " No body text or visible media was observed; check browser_console and browser_network if content was expected."
      : "");
  }
  if (measured && blank) return BLANK_PAGE_WARNING;
  return undefined;
}

/**
 * Did a failed call change anything? `not_executed`: nothing happened, the
 * call can be fixed and retried. `unknown`: the action may have taken effect
 * (it failed or timed out after input was sent), so the caller must observe
 * before repeating anything.
 */
export type Outcome = "not_executed" | "unknown";

/** Stable error code: the snake_case prefix of an error message ("stale_ref: ..."). */
export function errorCode(error: string): string | undefined {
  const m = /^([a-z][a-z_]{2,40}):/.exec(error);
  return m ? m[1] : undefined;
}

export function errorResult(error: string, extra: Record<string, unknown> = {}): McpToolResult {
  const code = errorCode(error);
  return {
    content: [text(JSON.stringify({ ok: false, ...(code ? { code } : {}), error, ...extra }))],
    isError: true,
  };
}
