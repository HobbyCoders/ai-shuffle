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
import { renderSnapshot as reference, withoutDecoration } from "./fixtures/snapshot-reference.js";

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

describe("printed nodes", () => {
  const FILTERS = ["all", "interactive"] as const;
  type Options = Parameters<typeof reference>[1];
  /** `boxed` is what Playwright gives with boxes: true; without them it is the same tree. */
  function expectSameNodes(boxed: string, options: Options = {}): void {
    const plain = boxed.replace(/ \[box=\d+,\d+,\d+,\d+\]/g, "");
    const before = reference(boxed, options);
    const now = renderSnapshot(plain, options);
    expect(now.refs).toEqual(before.refs);
    const lines = (t: { text: string; truncated: boolean }) => (t.truncated ? t.text.slice(0, t.text.lastIndexOf("\n[truncated:")) : t.text).split("\n");
    const wanted = lines({ ...before, text: withoutDecoration(before.text) });
    // Under a limit, shorter lines may only let more of the same tree through.
    if (before.truncated) expect(lines(now).slice(0, wanted.length)).toEqual(wanted);
    else expect(now.text).toBe(wanted.join("\n"));
    expect(renderSnapshot(boxed, { ...options, maxChars: Infinity }).text)
      .toBe(withoutDecoration(reference(boxed, { ...options, maxChars: Infinity }).text, true));
  }

  it("keeps the wrappers that say which record a button belongs to", () => {
    const two = ["- main [ref=e1]:", "  - generic [ref=e2]:", '    - heading "Alice" [level=2] [ref=e3]', "    - text: Already revoked", "  - generic [ref=e4]:", "    - text: Bob", '    - button "Revoke" [ref=e5]'];
    const one = ["- main [ref=e1]:", "  - generic [ref=e2]:", '    - heading "Alice" [level=2] [ref=e3]', '    - button "Revoke" [ref=e5]'];
    for (const filter of FILTERS) {
      expectSameNodes(two.join("\n"), { filter });
      expectSameNodes(one.join("\n"), { filter });
    }
    const shown = renderSnapshot(two.join("\n"), { filter: "interactive" }).text;
    expect(shown).toBe([two[0], two[1], two[2], two[4], two[6]].join("\n"));
    expect(shown).not.toBe(renderSnapshot(one.join("\n"), { filter: "interactive" }).text);
  });
  it("leaves out only a control's pointer cursor", () => {
    const lines = [
      '- button "Say \\"[cursor=pointer]\\"" [disabled] [ref=e1] [cursor=pointer]: [cursor=pointer]',
      '- generic [ref=e2] [cursor=pointer]: Open',
      '- textbox "Name" [ref=e3] [cursor=pointer]: Name',
      '- tabpanel "T" [ref=e4] [cursor=pointer]',
      `- 'button "Step 1: Ann''s [cursor=pointer]" [disabled] [ref=e5] [cursor=pointer]': "a: [cursor=pointer]"`,
      `- 'generic "Tip: x" [ref=e6] [cursor=pointer]'`,
    ];
    expect(renderSnapshot(lines.join("\n")).text).toBe([
      lines[0].replace(" [cursor=pointer]:", ":"), lines[1], lines[2].replace(" [cursor=pointer]", ""), lines[3],
      `- 'button "Step 1: Ann''s [cursor=pointer]" [disabled] [ref=e5]': "a: [cursor=pointer]"`, lines[5],
    ].join("\n"));
  });
  it("prints the same nodes as before for generated pages, scopes and limits", () => {
    let seed = 7;
    const pick = <T>(list: readonly T[]): T => list[(seed = (seed * 48271) % 2147483647) % list.length];
    const CHILDREN: Record<string, readonly string[]> = {
      list: ["listitem"], table: ["rowgroup", "row"], rowgroup: ["row"], row: ["cell", "cell", "columnheader", "gridcell"],
      combobox: ["option"], listbox: ["option"], iframe: ["generic"],
    };
    const ANY = ["generic", "generic", "generic", "list", "listitem", "table", "paragraph", "region", "dialog", "heading",
      "button", "link", "textbox", "checkbox", "combobox", "iframe", "text", "run", "quoted"];
    const NAMES = ["Alice", "Bob", "Revoke", 'Say \\"hi\\" [ref=e9]', "[cursor=pointer]"];
    let truncated = 0; let collapsed = 0;
    for (let page = 0; page < 500; page++) {
      let ref = 0;
      const lines: string[] = [];
      const add = (depth: number, frame: string, roles: readonly string[] = ANY): void => {
        const pad = "  ".repeat(depth);
        const role = pick(roles);
        if (role === "text") { lines.push(`${pad}- text: ${pick(["Alice", "Already revoked"])}`); return; }
        const end = () => `[ref=${frame}e${++ref}]${pick(["", " [cursor=pointer]"])} [box=${ref},2,30,40]`;
        if (role === "run") { const name = pick(NAMES); for (let i = pick([3, 9, 12]); i > 0; i--) lines.push(`${pad}- ${pick(["button", "button"])} "${name}" ${end()}`); return; }
        if (role === "quoted") { lines.push(`${pad}- 'button "Step 1: go" ${end()}'`); return; }
        const named = !/^(?:generic|list|listitem|paragraph|table|rowgroup|iframe)$/.test(role);
        const head = `${pad}- ${role}${named ? ` "${pick(NAMES)}"` : ""}${pick(["", "", " [active]", " [disabled]", " [checked]", " [expanded]"])} ${end()}`;
        if (role === "textbox" && pick([true, false])) { lines.push(`${head}:`, `${pad}  - /placeholder: Hint`, `${pad}  - text: Alice`); return; }
        const count = depth > 6 ? 0 : pick([0, 1, 1, 2, 3, 4]);
        if (!count) { lines.push(`${head}${pick(["", ": Alice", ": Bob"])}`); return; }
        lines.push(`${head}:`);
        for (let i = 0; i < count; i++) add(depth + 1, role === "iframe" ? `f${ref}` : frame, CHILDREN[role] ?? ANY);
      };
      for (let i = pick([1, 2, 4]); i > 0; i--) add(0, "");
      const boxed = lines.join("\n");
      for (const filter of FILTERS) {
        expectSameNodes(boxed, { filter });
        // browser_snapshot scope_ref: the subtree, without collapsing.
        expectSameNodes(boxed, { filter, collapseThreshold: Infinity });
        expectSameNodes(boxed, { filter, maxChars: 500 });
        if (reference(boxed, { filter, maxChars: 500 }).truncated) truncated++;
        if (reference(boxed, { filter }).text.includes("more similar")) collapsed++;
      }
    }
    expect(truncated).toBeGreaterThan(50);
    expect(collapsed).toBeGreaterThan(50);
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
