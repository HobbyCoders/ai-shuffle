/**
 * What an agent can learn from a printed tree, in a form that does not depend
 * on which empty wrappers were printed. Two renderings of one page must give
 * equal facts: the same elements in the same order, each with its name, state,
 * value and ref, under the same meaningful parent, grouped the same way.
 */
import { expect } from "vitest";
import { INTERACTIVE_ROLES, parseAriaYaml, renderSnapshot, type SnapNode } from "../src/snapshot.js";

type Filter = "interactive" | "all";
const NOT_A_CONTROL = /^(?:heading|banner|navigation|main|complementary|contentinfo|region|search|form|dialog|alertdialog|listbox)$/;
const HAS_VALUE = /^(?:textbox|searchbox|combobox|spinbutton|slider)$/;
const isControl = (n: SnapNode) => INTERACTIVE_ROLES.has(n.role) && !NOT_A_CONTROL.test(n.role);

/** Role, name, attributes and value of one line, without its trailing colon. */
const lineOf = (n: SnapNode) => (isControl(n) ? n.raw.replace(" [cursor=pointer]", "") : n.raw).replace(/:$/, "");
const textOf = (n: SnapNode) => n.children.length ? undefined : /^(?:text|generic(?: \[ref=\w+\])?): ([^"\n]*)$/.exec(n.raw)?.[1];

/** A line that says only "something is grouped here". */
function isWrapper(n: SnapNode, filter: Filter): boolean {
  const roles = filter === "interactive" ? "generic|listitem|paragraph|rowgroup" : "generic";
  if (new RegExp(`^(?:${roles})(?: \\[ref=\\w+\\])?:?$`).test(n.raw)) return true;
  // A cell around one control of the same name.
  return filter === "interactive" && /^(?:cell|gridcell)(?: "(?:[^"\\]|\\.)*")?(?: \[ref=\w+\])?:?$/.test(n.raw)
    && n.children.length === 1 && soleName(n.children[0], filter) === n.name;
}

function soleName(n: SnapNode, filter: Filter): string | undefined {
  if (!isWrapper(n, filter)) return n.name;
  return n.children.length === 1 ? soleName(n.children[0], filter) : undefined;
}

export interface Facts {
  /** "parent > element" for every element that says something, in order. */
  elements: string[];
  /** The elements of every group of two or more, as "first|second|…". */
  groups: Set<string>;
  /** The same for listitems: one entry must not read as several. */
  entries: Set<string>;
}

export function factsOf(tree: string, filter: Filter): Facts {
  const facts: Facts = { elements: [], groups: new Set(), entries: new Set() };
  const walk = (nodes: SnapNode[], parent: string): string[] => nodes.flatMap((n) => {
    if (isWrapper(n, filter)) {
      const inside = walk(n.children, parent);
      if (inside.length > 1) (n.role === "listitem" ? facts.entries : facts.groups).add(inside.join("|"));
      return inside;
    }
    let line = lineOf(n);
    let children = n.children;
    if (isControl(n) && !HAS_VALUE.test(n.role)) {
      // The name already says it.
      if (line.endsWith(`]: ${n.name}`)) line = line.slice(0, -n.name.length - 2);
      const flat = (list: SnapNode[]): SnapNode[] => list.flatMap((c) => isWrapper(c, filter) ? flat(c.children) : [c]);
      const texts = flat(children).filter((c) => textOf(c) !== undefined);
      if (texts.length && texts.map(textOf).join(" ") === n.name) {
        const strip = (list: SnapNode[]): SnapNode[] => list.filter((c) => !texts.includes(c)).map((c) => ({ ...c, children: strip(c.children) }));
        children = strip(children);
      }
    }
    // A row without a name is named by its cells.
    if (filter === "all" && n.role === "row" && n.name === "") line = line.replace(/^row/, `row "${children.map((c) => c.name).join(" ")}"`);
    facts.elements.push(`${parent} > ${line}`);
    const inside = walk(children, line);
    if (inside.length > 1) facts.groups.add(inside.join("|"));
    return [line];
  });
  const top = walk(parseAriaYaml(tree), "");
  if (top.length > 1) facts.groups.add(top.join("|"));
  return facts;
}

/** The printed tree must say everything main's rendering (compact: false) says. */
export function expectNothingLost(raw: string, filter: Filter, collapseThreshold?: number): void {
  const options = { filter, maxChars: Infinity, collapseThreshold };
  const whole = renderSnapshot(raw, { ...options, compact: false });
  const compact = renderSnapshot(raw, options);
  const before = factsOf(whole.text, filter);
  const after = factsOf(compact.text, filter);
  expect(after.elements).toEqual(before.elements);
  expect([...before.groups].filter((g) => !after.groups.has(g) && !after.entries.has(g))).toEqual([]);
  expect([...before.entries].filter((g) => !after.entries.has(g))).toEqual([]);
  expect(compact.refs).toEqual(whole.refs);
  expect(compact.text.length).toBeLessThanOrEqual(whole.text.length);
}
