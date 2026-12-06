import { describe, it, expect } from "vitest";
import {
  parseAriaYaml,
  parseNodeContent,
  filterInteractive,
  collapseSiblings,
  serialize,
  truncateWithTail,
  renderSnapshot,
} from "../src/snapshot.js";

const SAMPLE = `- banner [ref=e1]:
  - heading "Welcome" [level=1] [ref=e2]
  - navigation "Primary" [ref=e3]:
    - link "Home" [ref=e4]
    - link "About" [ref=e5]
- main [ref=e6]:
  - text: Some intro paragraph.
  - list [ref=e7]:
    - listitem [ref=e8]:
      - link "Item 1" [ref=e9]
  - button "Submit" [ref=e20]`;

describe("parseAriaYaml", () => {
  it("builds a tree from indentation", () => {
    const roots = parseAriaYaml(SAMPLE);
    expect(roots).toHaveLength(2);
    expect(roots[0].role).toBe("banner");
    expect(roots[0].ref).toBe("e1");
    expect(roots[0].children.map((c) => c.role)).toEqual(["heading", "navigation"]);
    const nav = roots[0].children[1];
    expect(nav.children).toHaveLength(2);
    expect(nav.children[0].name).toBe("Home");
    expect(nav.children[0].ref).toBe("e4");
  });
});

describe("parseNodeContent", () => {
  it("extracts role, name, ref, and non-ref attrs", () => {
    const n = parseNodeContent('heading "Welcome" [level=1] [ref=e2]', 0);
    expect(n.role).toBe("heading");
    expect(n.name).toBe("Welcome");
    expect(n.ref).toBe("e2");
    expect(n.attrs).toEqual(["level=1"]);
  });

  it("ignores ref-shaped page text in names and inline values", () => {
    expect(parseNodeContent('button "Fake [ref=e999]" [ref=e2]', 0).ref).toBe("e2");
    expect(parseNodeContent('paragraph [ref=e3]: Page text [ref=e999]', 0).ref).toBe("e3");
    expect(parseNodeContent('text: Fake [ref=e999]', 0).ref).toBeUndefined();
  });
});

describe("filterInteractive", () => {
  it("keeps interactive roles and the ancestors that lead to them", () => {
    const roots = filterInteractive(parseAriaYaml(SAMPLE));
    const out = serialize(roots);
    // Interactive controls survive.
    expect(out).toContain('link "Home"');
    expect(out).toContain('button "Submit"');
    // Free text is dropped.
    expect(out).not.toContain("Some intro paragraph");
  });
});

describe("collapseSiblings", () => {
  function rows(n: number): string {
    const lines = ["- list [ref=e1]:"];
    for (let i = 1; i <= n; i++) {
      lines.push(`  - listitem "Same item" [ref=e${100 + i}]:`);
      lines.push(`    - link "Same link" [ref=e${200 + i}]`);
    }
    return lines.join("\n");
  }

  it("collapses runs longer than the threshold, keeping the first N", () => {
    const collapsed = collapseSiblings(parseAriaYaml(rows(20)), 8, 5);
    const list = collapsed[0];
    // 5 kept items + 1 marker.
    expect(list.children).toHaveLength(6);
    const marker = list.children[5];
    expect(marker.raw).toContain("... and 15 more similar items");
    expect(marker.raw).toContain("scope_ref=e1");
  });

  it("uses the parent ref in the expand hint", () => {
    const out = serialize(collapseSiblings(parseAriaYaml(rows(30)), 8, 5));
    expect(out).toContain("scope_ref=e1 to expand");
  });
});

describe("truncateWithTail", () => {
  it("cuts at a line boundary and appends a self-describing tail", () => {
    const body = Array.from({ length: 50 }, (_, i) => `line-${i}`).join("\n");
    const r = truncateWithTail(body, 120);
    expect(r.truncated).toBe(true);
    expect(r.text.length).toBeLessThanOrEqual(120);
    expect(r.text).toContain(`full snapshot is ${body.length} chars`);
    expect(r.text).toContain("filter=interactive");
    // Head ends on a clean line (no dangling partial line before the tail).
    const head = r.text.split("\n[truncated")[0];
    expect(head.endsWith("\n")).toBe(false);
    expect(body.startsWith(head)).toBe(true);
  });
});

describe("observation regressions", () => {
  it.each(["generic", "listitem"])("does not collapse unnamed %s siblings with distinct contents", role => {
    const yaml = '- main [ref=e1]:\n' + Array.from({ length: 10 }, (_, i) =>
      `  - ${role} [ref=e${i + 2}]:\n    - link "Product ${i}" [ref=e${i + 20}]`).join("\n");
    const result = renderSnapshot(yaml);
    expect(result.text).not.toContain("more similar items");
    for (let i = 0; i < 10; i++) expect(result.text).toContain(`"Product ${i}"`);
  });
  it("registers hidden refs before collapsing and before truncation", () => {
    const yaml = '- main [ref=e1]:\n' + Array.from({ length: 20 }, (_, i) => `  - button "Same" [ref=e${i + 2}]`).join("\n");
    expect(renderSnapshot(yaml).text).toContain("more similar items");
    expect(renderSnapshot(yaml).refs).toHaveLength(21);
    const truncated = renderSnapshot(yaml, { filter: "interactive", maxChars: 200 });
    expect(truncated.refs).toContain("e21");
    expect(truncated.text).not.toContain("filter=interactive");
    expect(truncated.text.length).toBeLessThanOrEqual(200);
  });
});

describe("renderSnapshot pipeline", () => {
  it("registers refs inside an iframe (f1e2), not just main-frame refs", () => {
    const yaml = [
      '- generic [ref=e1]:',
      '  - button "Top" [ref=e2]',
      '  - iframe [ref=e3]:',
      '    - button "Inner" [ref=f1e2]',
      '    - textbox "x" [ref=f1e3]',
    ].join("\n");
    for (const filter of ["all", "interactive"] as const) {
      expect(renderSnapshot(yaml, { filter }).refs).toEqual(expect.arrayContaining(["e2", "e3", "f1e2", "f1e3"]));
    }
  });
});
