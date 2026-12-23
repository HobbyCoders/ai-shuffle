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
import { expectNothingLost } from "./snapshot-facts.js";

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

describe("compact rendering", () => {
  const render = (lines: string[], filter: "all" | "interactive" = "all") => renderSnapshot(lines.join("\n"), { filter });
  it("drops wrappers that group nothing and keeps the ones that do, registering every ref", () => {
    const out = render([
      "- generic [ref=e1]:",
      "  - generic [ref=e2]:",
      '    - generic [ref=e3]:',
      '      - button "Save" [ref=e4] [cursor=pointer]',
      "    - generic [ref=e5]:",
      "      - generic [ref=e6]: Alpha",
      '      - button "Delete" [ref=e7]',
      "    - generic [ref=e8]:",
      "      - generic [ref=e9]: Beta",
      '      - button "Delete" [ref=e10]',
    ]);
    expect(out.text).toBe([
      '- button "Save" [ref=e4]',
      "- generic [ref=e5]:",
      "  - generic [ref=e6]: Alpha",
      '  - button "Delete" [ref=e7]',
      "- generic [ref=e8]:",
      "  - generic [ref=e9]: Beta",
      '  - button "Delete" [ref=e10]',
    ].join("\n"));
    expect(out.refs).toHaveLength(10);
  });
  it("keeps wrappers that carry a click target, state, name or text", () => {
    const lines = [
      "- main [ref=e1]:",
      "  - generic [ref=e2] [cursor=pointer]:",
      '    - img "Logo" [ref=e3]',
      '  - generic "Tip" [ref=e4]:',
      '    - img "Info" [ref=e5]',
      "  - generic [active] [ref=e6]:",
      '    - img "Focused" [ref=e7]',
      "  - generic [ref=e8]: Plain text",
    ];
    expect(render(lines).text).toBe(lines.join("\n"));
  });
  it("drops text and row names that only repeat, never a field's value or different text", () => {
    const out = render([
      '- link "Chat 1 2h ago" [ref=e1] [cursor=pointer]:',
      "  - /url: /c/1",
      "  - generic [ref=e2]: Chat 1",
      "  - generic [ref=e3]: 2h ago",
      '- button "Profile" [ref=e4]: Profile',
      '- button "Close" [ref=e5]: x',
      '- textbox "Name" [ref=e6]: Name',
      '- row "Ann Admin" [ref=e7]:',
      '  - cell "Ann" [ref=e8]',
      '  - cell "Admin" [ref=e9]',
      '- row "Everything about Bob" [ref=e10]:',
      '  - cell "Bob" [ref=e11]',
      '  - cell "Admin" [ref=e12]',
    ]).text;
    expect(out).toBe([
      '- link "Chat 1 2h ago" [ref=e1]:',
      "  - /url: /c/1",
      '- button "Profile" [ref=e4]',
      '- button "Close" [ref=e5]: x',
      '- textbox "Name" [ref=e6]: Name',
      "- row [ref=e7]:",
      '  - cell "Ann" [ref=e8]',
      '  - cell "Admin" [ref=e9]',
      '- row "Everything about Bob" [ref=e10]:',
      '  - cell "Bob" [ref=e11]',
      '  - cell "Admin" [ref=e12]',
    ].join("\n"));
  });
  it("keeps a row's name in the interactive tree, where its text cells are gone", () => {
    const out = render(['- table [ref=e1]:', '  - row "Ann Edit" [ref=e2]:', '    - cell "Ann" [ref=e3]', '    - cell "Edit" [ref=e4]:', '      - button "Edit" [ref=e5]'], "interactive").text;
    expect(out).toBe('- table [ref=e1]:\n  - row "Ann Edit" [ref=e2]:\n    - button "Edit" [ref=e5]');
  });
  it("keeps controls whose name makes Playwright quote the key", () => {
    const out = render(["- main [ref=e1]:", `  - 'button "Step 1: Ann''s" [ref=e2]'`, `  - 'textbox "Code: (6)" [ref=e3]': "12"`], "interactive");
    expect(out.text).toContain(`button "Step 1: Ann's" [ref=e2]`);
    expect(out.text).toContain('textbox "Code: (6)" [ref=e3]: "12"');
    expect(out.refs).toEqual(["e1", "e2", "e3"]);
  });
  it("keeps a field's value beside a placeholder, even when it equals the label", () => {
    const lines = ['- textbox "Name" [ref=e1]:', "  - /placeholder: Your name", "  - text: Name"];
    expect(render(lines).text).toBe(lines.join("\n"));
  });
  it("keeps focus on the outermost element", () => {
    const lines = ["- generic [active] [ref=e1]:", '  - button "Save" [ref=e2]'];
    for (const filter of ["all", "interactive"] as const) expect(render(lines, filter).text).toBe(lines.join("\n"));
  });
  it("prints every same-named control of separate entries", () => {
    const entries = Array.from({ length: 12 }, (_, i) => [`  - listitem [ref=e${10 + i}]:`, `    - button "Delete" [ref=e${50 + i}]`]).flat();
    for (const role of ["listitem", "generic"]) {
      const out = render(["- main [ref=e1]:", "  - list [ref=e2]:", ...entries.map((l) => `  ${l.replace("listitem", role)}`)], "interactive").text;
      expect(out.match(/button "Delete"/g)).toHaveLength(12);
      expect(out).not.toContain("more similar");
    }
  });
  it("does not turn one entry into several, or a sublist into siblings", () => {
    const one = ["- list [ref=e1]:", "  - listitem [ref=e2]:", '    - link "Ann" [ref=e3]', '    - button "Delete" [ref=e4]'];
    expect(render(one, "interactive").text).toBe(one.join("\n"));
    const nested = ["- list [ref=e1]:", "  - listitem [ref=e2]:", '    - link "Fruit" [ref=e3]', "    - list [ref=e4]:", "      - listitem [ref=e5]:", '        - link "Apple" [ref=e6]'];
    expect(render(nested, "interactive").text).toContain('    - list [ref=e4]:\n      - link "Apple" [ref=e6]');
  });
  it("loses no element, name, state, value or parent against the uncompacted tree", () => {
    // A small seeded generator: nested wrappers, repeated names, states, values.
    let seed = 1;
    const pick = <T>(list: readonly T[]): T => list[(seed = (seed * 48271) % 2147483647) % list.length];
    for (let run = 0; run < 400; run++) {
      let ref = 0;
      const lines: string[] = [];
      const add = (depth: number): void => {
        const pad = "  ".repeat(depth);
        const role = pick(["generic", "generic", "generic", "list", "listitem", "paragraph", "rowgroup", "row", "cell", "region", "heading", "button", "link", "textbox", "checkbox", "dialog", "text"]);
        if (role === "text") { lines.push(`${pad}- text: ${pick(["A", "B", "A B"])}`); return; }
        const named = !/^(?:generic|list|listitem|paragraph|rowgroup)$/.test(role) || pick([0, 0, 0, 0, 1]);
        const head = `${role}${named ? ` "${pick(["A", "B", "A B"])}"` : ""}${pick(["", "", "", " [active]", " [disabled]", " [checked]", " [expanded]"])} [ref=e${++ref}]${pick(["", "", " [cursor=pointer]"])}`;
        const count = depth > 5 ? 0 : pick([0, 1, 1, 2, 3]);
        if (!count) { lines.push(`${pad}- ${head}${pick(["", ": A", ": B"])}`); return; }
        lines.push(`${pad}- ${head}:`);
        if (role === "textbox") { lines.push(`${pad}  - /placeholder: Hint`, `${pad}  - text: ${pick(["A", "B"])}`); return; }
        for (let i = 0; i < count; i++) add(depth + 1);
      };
      const roots = pick([1, 1, 2]);
      for (let i = 0; i < roots; i++) add(0);
      // A low threshold makes repeated siblings collapse too.
      for (const filter of ["all", "interactive"] as const) expectNothingLost(lines.join("\n"), filter, 2);
    }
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
