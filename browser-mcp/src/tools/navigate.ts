/**
 * browser_navigate — url or "back"/"forward". Doubles as session bootstrap: the
 * first call acquires the page. Returns {url, title} plus an interactive-filtered
 * snapshot so the model has an immediate map of the landing page. snapshot_stale
 * refers to the pre-navigation refs, not the fresh refs returned alongside it.
 */

import { raceWithTimeout, type Session } from "../session.js";
import { runWait } from "./wait.js";
import { collectRefs, parseAriaYaml } from "../snapshot.js";
import { contentWarning, jsonResult, type McpToolResult } from "./result.js";
import { CAPTCHA_AGENT_NOTE } from "../captcha.js";
import {
  EGRESS_REFUSAL_HEADER,
  EGRESS_REFUSED_NET_ERRORS,
  RETRYABLE_NET_ERRORS,
  behindEgressProxy,
  egressRefusal,
  isLoopbackUrl,
  loopbackGuidance,
  loopbackHost,
  rewriteLoopback,
  tunnelRefusal,
} from "../loopback.js";

/** Extract the host from a URL string, or "" if it has none / is unparseable. */
function hostOf(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return "";
  }
}

/** Extract the origin from a URL string, or "" if it is unparseable. */
function originOf(url: string): string {
  try {
    return new URL(url).origin;
  } catch {
    return "";
  }
}

/**
 * A cross-origin landing is the shape of an auth wall: the browser carries no
 * session cookies for the operator's own apps, so an app URL that answers with
 * a redirect to an identity provider is a sign-in demand, not a page. It still
 * reports ok:true (the navigation did happen), so the flag is what makes it
 * visible without the model having to diff hostnames itself.
 */
export const AUTH_WALL_NOTE =
  "landed on a different origin than requested — usually a sign-in redirect. " +
  "This browser holds no session cookies for your apps, so it cannot log itself " +
  "in. Never type credentials yourself: ask the user to sign in through the live " +
  "Browser panel and then choose Return control there, or use an endpoint that " +
  "does not need a session.";

/**
 * Turn a failed navigation into the most actionable error we can state.
 *
 * Loopback comes first: it is the failure an agent hits while trying to look at
 * a server it just started itself, and both shapes of it (refused by policy,
 * refused by the network) have the same remedy. Otherwise the SSRF guard's own
 * reason replaces Chromium's opaque ERR_BLOCKED_BY_CLIENT.
 */
function navigationFailure(session: Session, requested: string, err: unknown): Error {
  const message = err instanceof Error ? err.message : String(err);
  const host = hostOf(requested);
  if (EGRESS_REFUSED_NET_ERRORS.test(message)) {
    return new Error(
      behindEgressProxy()
        ? egressRefusal(requested, host ? session.ssrfBlockReason(host) : undefined)
        : tunnelRefusal(requested, message),
    );
  }
  if (!RETRYABLE_NET_ERRORS.test(message)) return err instanceof Error ? err : new Error(message);
  const reason = host ? session.ssrfBlockReason(host) : undefined;
  if (isLoopbackUrl(requested)) {
    return new Error(loopbackGuidance(requested, loopbackHost(), reason));
  }
  if (reason) return new Error(`blocked by SSRF policy: ${reason}`);
  return err instanceof Error ? err : new Error(message);
}

/**
 * Schemes browser_navigate opens. Browser-internal schemes (chrome:,
 * chrome-untrusted:, devtools:, chrome-extension:, view-source:, javascript:,
 * …) are refused: they expose the browser's own settings, command line and
 * profile rather than a web page, and no agent task needs them.
 */
const NAVIGABLE_SCHEMES = new Set(["http:", "https:", "file:", "about:", "data:"]);

/** Refusal message for a URL whose scheme browser_navigate will not open, else undefined. */
export function refusedScheme(url: string): string | undefined {
  let protocol: string;
  try {
    protocol = new URL(url).protocol.toLowerCase();
  } catch {
    return undefined; // let page.goto report the malformed URL itself
  }
  if (NAVIGABLE_SCHEMES.has(protocol)) return undefined;
  return `refusing to open a ${protocol} URL: browser_navigate opens http(s), file, about and data URLs only`;
}

export function normalizeUrl(input: string): string {
  const trimmed = input.trim();
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)) return trimmed;
  if (trimmed.startsWith("about:") || trimmed.startsWith("data:")) return trimmed;
  // Bare domain / path → assume https.
  return `https://${trimmed}`;
}

export async function runNavigate(
  session: Session,
  input: { url: string },
): Promise<McpToolResult> {
  const target = input.url.trim().toLowerCase();
  if (target !== "back" && target !== "forward") {
    const refused = refusedScheme(normalizeUrl(input.url));
    if (refused) throw new Error(refused);
  }
  const page = await session.ensurePage();

  // A committed navigation invalidates all refs.
  session.notifyNavigation();

  const dispatchStart = performance.now();
  let rewroteTo: string | undefined;
  if (target === "back" || target === "forward") {
    // Restores commit without a fresh DOMContentLoaded, but uncached history
    // must still finish parsing (a streaming response can pause longer than our
    // DOM-quiet window). Share the page's navigation budget across both waits.
    // Playwright has no public timeout getter. Prefer its resolver to preserve
    // context defaults and 0 (no timeout); fall back to Playwright's default if
    // an upgrade removes or renames this private API.
    const settings = (page as unknown as { _timeoutSettings?: { navigationTimeout?: (options: object) => number } })
      ._timeoutSettings;
    const timeout = typeof settings?.navigationTimeout === "function" ? settings.navigationTimeout({}) : 30_000;
    try {
      await (target === "back"
        ? page.goBack({ waitUntil: "commit", timeout })
        : page.goForward({ waitUntil: "commit", timeout }));
      const ready = await page.waitForFunction(() => document.readyState !== "loading", undefined,
        { polling: 100, timeout: timeout === 0 ? 0 : Math.max(1, timeout - (performance.now() - dispatchStart)) });
      await ready.dispose();
    } catch (err) {
      throw navigationFailure(session, page.url(), err);
    }
  } else {
    const requested = normalizeUrl(input.url);
    const refusal = (url: string) => {
      const host = hostOf(url);
      return new Error(egressRefusal(url, host ? session.ssrfBlockReason(host) : undefined));
    };
    // A refused tunnel is policy only behind the app's egress proxy; behind
    // anything else it is one more way for nothing to answer.
    const policyRefused = (message: string) =>
      behindEgressProxy() && EGRESS_REFUSED_NET_ERRORS.test(message);
    const retryable = (message: string) =>
      RETRYABLE_NET_ERRORS.test(message) ||
      (!behindEgressProxy() && EGRESS_REFUSED_NET_ERRORS.test(message));
    let response: Awaited<ReturnType<typeof page.goto>> | undefined;
    try {
      response = await page.goto(requested, { waitUntil: "domcontentloaded" });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      const alternative = rewriteLoopback(requested, loopbackHost());
      if (alternative && retryable(message)) {
        // The shell's loopback is not the browser's. One retry against the
        // address the app says this host answers on, then give up loudly.
        try {
          response = await page.goto(alternative, { waitUntil: "domcontentloaded" });
          rewroteTo = alternative;
        } catch (retryErr) {
          // The proxy refusing the alternative is the answer, not the first
          // attempt's "nothing answered".
          if (policyRefused(retryErr instanceof Error ? retryErr.message : String(retryErr))) {
            throw refusal(alternative);
          }
          throw navigationFailure(session, requested, err);
        }
      } else {
        throw navigationFailure(session, requested, err);
      }
    }
    // A plain-http refusal is the proxy's own 403 page, a "successful"
    // navigation (the retry's included); its marker header says it is
    // policy, not the site. The response is the redirect chain's LAST hop, so
    // the refusal names that URL: a public page that redirects to a blocked
    // address is not itself outside the policy.
    if (response?.headers()[EGRESS_REFUSAL_HEADER] === "blocked") {
      let refusedUrl = "";
      try {
        refusedUrl = response.url();
      } catch {
        /* no URL on the handle: name what we asked for */
      }
      throw refusal(refusedUrl || (rewroteTo ?? requested));
    }
  }

  const dispatchMs = performance.now() - dispatchStart;
  const settleStart = performance.now();
  let textChurnIgnored = false;
  // Readiness inspection can race a page's own redirect or a blocked main
  // thread. Fall through to the bounded locator wait, never fail navigation
  // merely because this optional page evaluate lost its execution context.
  const readiness = await raceWithTimeout(page.evaluate(() => {
    const visible = (el: Element) => {
      const rect = el.getBoundingClientRect(), style = getComputedStyle(el);
      return rect.width > 0 && rect.height > 0 && style.visibility !== "hidden" && style.display !== "none";
    };
    const body = document.body;
    const content = body?.innerText.trim() ?? "";
    const controls = Array.from(body?.querySelectorAll('button, a[href], input, select, textarea, [role="button"], [role="link"], [role="textbox"], [role="combobox"], [role="listbox"], [tabindex], [contenteditable="true"]') ?? []).some(visible);
    // Media is rendered content, not an actionable control. Small/animated
    // spinner images must not make a loading shell look hydrated.
    const renderedMedia = Array.from(body?.querySelectorAll("canvas, img") ?? []).some(el =>
      visible(el) && el.getBoundingClientRect().width >= 64 && el.getBoundingClientRect().height >= 64);
    const loading = (!content && !renderedMedia) || (content.length < 200 && /(?:^|\n)\s*(loading\b|please wait\b|redirecting\b)/i.test(content));
    return { controls, loading };
  }), 500, "navigation readiness timed out").catch(() => ({ controls: false, loading: true }));
  if (!readiness.controls) {
    if (readiness.loading) await runWait(session, {
      condition: "element",
      selector: 'button:visible, a[href]:visible, input:visible, select:visible, textarea:visible, [role="button"]:visible, [role="link"]:visible, [role="textbox"]:visible, [role="combobox"]:visible, [role="listbox"]:visible, [tabindex]:visible, [contenteditable="true"]:visible',
      timeout_ms: 1500,
    });
    else {
      // Rendered control-free pages still get a short DOM-quiet observation,
      // not an unconditional 1.5s control wait nor an immediate early return.
      await session.beginWatch(false, false);
      textChurnIgnored = (await session.settle(page.url())).textChurnIgnored;
    }
  }
  // Preserve passive pre-action text history even on pages with controls.
  await session.beginWatch(true);
  const settleMs = performance.now() - settleStart;
  session.agentAdmission?.();
  const snapshotStart = performance.now();
  const snap = await session.snapshot({ filter: "interactive" });
  const snapshotMs = performance.now() - snapshotStart;
  // The registry can include refs hidden by collapse/truncation. Count only
  // refs the caller actually received (compatible with pre-registration snapshots).
  const emittedRefCount = new Set(collectRefs(parseAriaYaml(snap.text))).size;
  // Emptiness is judged from the page, never from this interactive-filtered
  // snapshot: a login form, a canvas fixture and a prose page all have few or
  // no refs while being perfectly rendered.
  // Only zero-ref snapshots need the extra content diagnostic. Refs are not
  // proof that hydration finished or that the requested app view succeeded.
  const content = emittedRefCount === 0 && !snap.withheld ? await session.pageContent() : undefined;
  // The title comes from Playwright, which does not depend on a page eval
  // succeeding; only the body measurement does.
  const title = await page.title().catch(() => content?.title ?? "");
  const warning = content
    ? contentWarning({ ...content, title }, emittedRefCount)
    : undefined;
  const landed = page.url();
  const requestedOrigin =
    target === "back" || target === "forward"
      ? ""
      : originOf(rewroteTo ?? normalizeUrl(input.url));
  const landedOrigin = originOf(landed);
  const redirected =
    requestedOrigin !== "" && landedOrigin !== "" && requestedOrigin !== landedOrigin;
  const rewriteNote = rewroteTo
    ? `the browser cannot reach your shell's loopback, so this opened ${rewroteTo} instead — use that address for this server from now on`
    : undefined;
  // A site can withhold its captcha widget from this browser (captcha.ts).
  const captcha = (await session.checkCaptcha()) === "withheld";
  const notes = [
    ...(rewriteNote ? [rewriteNote] : []),
    ...(redirected ? [AUTH_WALL_NOTE] : []),
    ...(warning ? [warning] : []),
    ...(captcha ? [CAPTCHA_AGENT_NOTE] : []),
  ];
  return jsonResult(
    {
      ok: true,
      url: landed,
      title,
      snapshot_id: snap.snapshot_id,
      snapshot_stale: true, // refs from the previous document are never reusable
      ref_count: emittedRefCount,
      truncated: snap.truncated,
      ...(textChurnIgnored ? { unsettled: true, text_churn_ignored: true } : {}),
      timings: { dispatch_ms: Math.round(dispatchMs), settle_ms: Math.round(settleMs), snapshot_ms: Math.round(snapshotMs) },
      ...(rewroteTo ? { rewrote_loopback_to: rewroteTo, note: rewriteNote } : {}),
      ...(redirected ? { redirected_to_origin: landedOrigin } : {}),
      ...(warning ? { warning } : {}),
      ...(captcha ? { captcha_unavailable: true, captcha_note: CAPTCHA_AGENT_NOTE } : {}),
    },
    notes.length ? `${snap.text}\n[warning] ${notes.join(" ")}`.trim() : snap.text,
  );
}
