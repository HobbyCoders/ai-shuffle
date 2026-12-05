import { describe, it, expect } from "vitest";
import { RefRegistry, isRefToken } from "../src/refs.js";

describe("RefRegistry", () => {
  it("unions a scoped snapshot's refs onto the latest full snapshot", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"]); // full
    r.registerSnapshot(["e3"], true); // scoped — e1/e2 must stay valid
    expect(r.isKnown("e1")).toBe(true);
    expect(r.isKnown("e2")).toBe(true);
    expect(r.isKnown("e3")).toBe(true);
    expect(r.knownCount()).toBe(3);
  });

  it("prunes refs from a superseded full snapshot (bounded on SPAs)", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"]); // full
    r.registerSnapshot(["e5", "e6"]); // new full snapshot supersedes the old one
    expect(r.isKnown("e1")).toBe(false);
    expect(r.isKnown("e2")).toBe(false);
    expect(r.isKnown("e5")).toBe(true);
    expect(r.isKnown("e6")).toBe(true);
    expect(r.knownCount()).toBe(2);
  });

  it("a new full snapshot drops stale scoped refs", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"]); // full
    r.registerSnapshot(["e9"], true); // scoped — adds e9
    expect(r.isKnown("e9")).toBe(true);
    r.registerSnapshot(["e1", "e2"]); // full again — e9 is now stale
    expect(r.isKnown("e9")).toBe(false);
    expect(r.isKnown("e1")).toBe(true);
  });

  it("invalidates every ref on navigation", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"]);
    r.invalidateForNavigation();
    expect(r.isKnown("e1")).toBe(false);
    expect(r.knownCount()).toBe(0);
    // snapshot_id keeps climbing (does not reset).
    expect(r.registerSnapshot(["e9"])).toBe(2);
  });

  it("keeps refs across a same-document navigation once the document is verified", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"], false, "doc-A");
    r.noteNavigation(); // history.replaceState / pushState / hash change
    expect(r.needsVerification).toBe(true);
    r.verifyDocument("doc-A", r.navigationMark);
    expect(r.needsVerification).toBe(false);
    expect(r.isKnown("e1")).toBe(true);
    expect(r.isKnown("e2")).toBe(true);
  });

  it("drops every ref when the navigation committed a new document", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"], false, "doc-A");
    r.registerSnapshot(["e3"], true, "doc-A");
    r.noteNavigation();
    r.verifyDocument("doc-B", r.navigationMark);
    expect(r.needsVerification).toBe(false);
    expect(r.knownCount()).toBe(0);
  });

  it("treats an unreadable document identity as a new document", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1"], false, "doc-A");
    r.noteNavigation();
    r.verifyDocument(null, r.navigationMark);
    expect(r.isKnown("e1")).toBe(false);
  });

  it("a scoped snapshot of a different document drops the old full refs", () => {
    const r = new RefRegistry();
    r.registerSnapshot(["e1", "e2"], false, "doc-A");
    r.registerSnapshot(["e7"], true, "doc-B");
    expect(r.isKnown("e1")).toBe(false);
    expect(r.isKnown("e7")).toBe(true);
    // ...and a scoped re-read of the same document keeps them.
    r.registerSnapshot(["e1", "e2"], false, "doc-B");
    r.registerSnapshot(["e8"], true, "doc-B");
    expect(r.isKnown("e1")).toBe(true);
    expect(r.isKnown("e8")).toBe(true);
  });
});

describe("isRefToken", () => {
  it("accepts eN and rejects everything else", () => {
    expect(isRefToken("e1")).toBe(true);
    expect(isRefToken("e123")).toBe(true);
    expect(isRefToken("e")).toBe(false);
    expect(isRefToken("12")).toBe(false);
    expect(isRefToken("x1")).toBe(false);
    expect(isRefToken("e1 ")).toBe(false);
  });
  it("accepts iframe refs (fMeN), which Playwright's aria-ref engine resolves", () => {
    expect(isRefToken("f1e3")).toBe(true);
    expect(isRefToken("f12e7")).toBe(true);
    expect(isRefToken("f1")).toBe(false);
    expect(isRefToken("fe1")).toBe(false);
  });
});
