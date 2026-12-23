/**
 * Snapshot engine.
 *
 * We rely on Playwright's public aria-snapshot AI surface:
 *
 *     page.locator(scope).ariaSnapshot({ mode: "ai" })
 *
 * (verified against playwright-core 1.61) which emits a YAML-ish tree where
 * interactable, visible, pointer-receiving nodes carry `[ref=eN]` and, only
 * when asked with `boxes:true`, `[box=x,y,w,h]`. Everything below is a pure
 * post-processor over that string — filtering, compaction, repeated-sibling
 * collapsing and self-describing truncation — so version churn in Playwright is
 * contained to the one call above. All the transforms are exported and
 * browser-free for unit testing.
 */

export interface SnapNode {
  /** Nesting depth (0 = root). */
  depth: number;
  /** ARIA role token, or "" for bare text / quoted-string nodes. */
  role: string;
  /** Accessible name (contents of the first "…"), or "". */
  name: string;
  /** Bracketed attributes other than ref, e.g. ["level=1", "checked"]. */
  attrs: string[];
  /** Ref id (e.g. "e5") if present. */
  ref?: string;
  /** Everything after the leading "- ", verbatim (used for faithful re-render). */
  raw: string;
  /** true when the source line ended with ":" (has children or a block value). */
  hasColon: boolean;
  children: SnapNode[];
}

export interface SnapshotRenderOptions {
  filter?: "interactive" | "all";
  maxChars?: number;
  collapseThreshold?: number;
  collapseKeep?: number;
  /** Drop redundant wrappers, text and attributes (default true). */
  compact?: boolean;
}

export interface RenderedSnapshot {
  text: string;
  refs: string[];
  truncated: boolean;
  fullChars: number;
}

export const DEFAULT_MAX_CHARS = 40000;
export const DEFAULT_COLLAPSE_THRESHOLD = 8;
export const DEFAULT_COLLAPSE_KEEP = 5;

/**
 * Roles kept by filter="interactive": actionable controls plus headings and
 * landmarks so the model retains page orientation.
 */
export const INTERACTIVE_ROLES = new Set<string>([
  // actionable controls
  "link",
  "button",
  "textbox",
  "searchbox",
  "combobox",
  "checkbox",
  "radio",
  "tab",
  "menuitem",
  "menuitemcheckbox",
  "menuitemradio",
  "option",
  "slider",
  "spinbutton",
  "switch",
  "listbox",
  // orientation: headings
  "heading",
  // orientation: landmarks
  "banner",
  "navigation",
  "main",
  "complementary",
  "contentinfo",
  "region",
  "search",
  "form",
  "dialog",
  "alertdialog",
]);

/** Orientation roles in INTERACTIVE_ROLES that are not themselves clickable. */
const ORIENTATION_ROLES = new Set<string>([
  "heading", "banner", "navigation", "main", "complementary", "contentinfo",
  "region", "search", "form", "dialog", "alertdialog", "listbox",
]);

/** Controls whose text is a value the user can change. */
const VALUE_ROLES = new Set<string>(["textbox", "searchbox", "combobox", "spinbutton", "slider"]);

/**
 * Structure that says nothing by itself once filter="interactive" has dropped
 * the text around it. Other roles (list, table, menu, group, article, …) always
 * stay: without a sublist its entries would read as siblings of their parent.
 */
const STRUCTURE_ROLES = new Set<string>(["generic", "listitem", "paragraph", "rowgroup"]);

const INDENT = "  ";

const LINE_RE = /^(\s*)-\s?(.*)$/;
// Pull a [ref=eN] (or iframe [ref=fMeN]) token out of the content.
const REF_RE = /\[ref=((?:f\d+)?e\d+)\]/;

/**
 * Parse Playwright aria-snapshot (ai mode) YAML into a node tree.
 * Indentation is two spaces per level; list items start with "- ".
 * Continuation lines of block scalars (rare) are attached to the last node's raw.
 */
export function parseAriaYaml(text: string): SnapNode[] {
  const roots: SnapNode[] = [];
  // Stack of { indent, node } for building the tree by indentation.
  const stack: Array<{ indent: number; node: SnapNode }> = [];

  const lines = text.split("\n");
  for (const rawLine of lines) {
    if (rawLine.trim() === "") continue;
    const m = LINE_RE.exec(rawLine);
    if (!m) {
      // Continuation of a block scalar value — append to the deepest open node.
      if (stack.length > 0) {
        stack[stack.length - 1].node.raw += "\n" + rawLine;
      }
      continue;
    }
    const indent = m[1].length;
    const content = m[2];
    const node = parseNodeContent(content, indentToDepth(indent));

    // Pop until we find the parent (strictly smaller indent).
    while (stack.length > 0 && stack[stack.length - 1].indent >= indent) {
      stack.pop();
    }
    if (stack.length === 0) {
      node.depth = 0;
      roots.push(node);
    } else {
      const parent = stack[stack.length - 1].node;
      node.depth = parent.depth + 1;
      parent.children.push(node);
    }
    stack.push({ indent, node });
  }
  return roots;
}

function indentToDepth(indent: number): number {
  return Math.floor(indent / 2);
}

/**
 * Playwright wraps a whole key in single quotes when the name holds YAML syntax
 * (`- 'button "Step 1: go" [ref=e3]'`). Undo that, so the node keeps its role
 * and the interactive filter keeps the control.
 */
function unquoteKey(content: string): string {
  const m = /^'((?:[^']|'')*)'(?=:|\s*$)/.exec(content);
  return m ? m[1].replace(/''/g, "'") + content.slice(m[0].length) : content;
}

/** Parse the portion of a line after the leading "- ". */
export function parseNodeContent(content: string, depth: number): SnapNode {
  content = unquoteKey(content);
  const raw = content;
  let hasColon = false;

  // A trailing ":" (optionally followed by an inline value) marks children/block.
  // We only strip a bare trailing colon; "text: value" keeps its value in raw.
  const node: SnapNode = {
    depth,
    role: "",
    name: "",
    attrs: [],
    raw,
    hasColon,
    children: [],
  };

  // ref
  // Ref-shaped text in an accessible name or inline value is page text,
  // not a Playwright attribute. Never register/count it as a control.
  const attributes = content.replace(/"(?:[^"\\]|\\.)*"/g, '""').split(":", 1)[0];
  const refM = REF_RE.exec(attributes);
  if (refM) node.ref = refM[1];

  // Detect a bare trailing colon (has children).
  if (/:$/.test(content.trimEnd())) {
    hasColon = true;
    node.hasColon = true;
  }

  // Leading role token: letters/dashes before a space, quote, bracket, or colon.
  const roleM = /^([a-zA-Z][a-zA-Z-]*)/.exec(content);
  if (roleM) node.role = roleM[1];

  // Accessible name: first double-quoted string (supports escaped quotes).
  const nameM = /"((?:[^"\\]|\\.)*)"/.exec(content);
  if (nameM) node.name = nameM[1];

  // Bracketed attributes, excluding ref.
  const attrRe = /\[([^\]]+)\]/g;
  let a: RegExpExecArray | null;
  while ((a = attrRe.exec(content)) !== null) {
    if (a[1].startsWith("ref=")) continue;
    node.attrs.push(a[1]);
  }

  return node;
}

/**
 * filter="interactive": retain a node if its role is interactive/orientational
 * OR it has a retained descendant (preserving the path to controls).
 */
export function filterInteractive(roots: SnapNode[]): SnapNode[] {
  const out: SnapNode[] = [];
  for (const node of roots) {
    const kept = filterNode(node);
    if (kept) out.push(kept);
  }
  return out;
}

function filterNode(node: SnapNode): SnapNode | null {
  const keptChildren: SnapNode[] = [];
  for (const child of node.children) {
    const k = filterNode(child);
    if (k) keptChildren.push(k);
  }
  const selfInteresting = node.role !== "" && INTERACTIVE_ROLES.has(node.role);
  if (!selfInteresting && keptChildren.length === 0) return null;
  return { ...node, children: keptChildren };
}

/** Everything on a node's line after its role, name and bracketed attributes. */
function splitLine(node: SnapNode): { head: string; attrs: string; tail: string } | undefined {
  const m = /^([a-zA-Z][\w-]*(?: "(?:[^"\\]|\\.)*")?)((?: \[[^\]]*\])*)([\s\S]*)$/.exec(node.raw);
  return m ? { head: m[1], attrs: m[2], tail: m[3] } : undefined;
}

/** An unnamed structural node carrying nothing but a ref (no state, no text). */
function isBareWrapper(node: SnapNode, roles: ReadonlySet<string>): boolean {
  if (!roles.has(node.role) || node.name !== "") return false;
  const parts = splitLine(node);
  return parts !== undefined && parts.head === node.role
    && /^(?: \[(?:ref|box)=[^\]]*\])*$/.test(parts.attrs) && /^:?\s*$/.test(parts.tail);
}

/** The text of a leaf that is only text, or undefined for anything else. */
function plainText(node: SnapNode): string | undefined {
  if (node.children.length) return undefined;
  return /^(?:text|generic(?: \[(?:ref|box)=[^\]]*\])*): ([^"\n]*)$/.exec(node.raw)?.[1];
}

/**
 * Remove what repeats or says nothing. Every ref stays registered (see
 * renderSnapshot), so this only shortens what is printed:
 *   - a bare wrapper with one child, or that is its parent's only child, is
 *     replaced by its children. One that groups several nodes beside other
 *     siblings stays: it says which text belongs to which control. So does a
 *     listitem with several, or one entry would read as several entries;
 *   - `[cursor=pointer]` on a control, which is clickable by its role;
 *   - a control's text when it only repeats the control's name, unless it is a
 *     field's value;
 *   - with filter="interactive", a cell that only repeats its control's name;
 *   - with filter="all", a row name that only repeats its cells.
 */
export function compactTree(roots: SnapNode[], filter: "interactive" | "all" = "all"): SnapNode[] {
  const roles = filter === "interactive" ? STRUCTURE_ROLES : new Set(["generic"]);
  const compactList = (nodes: SnapNode[]): SnapNode[] => {
    const out = nodes.flatMap((node): SnapNode[] => {
      const children = compactList(node.children);
      const only = children.length === 1 ? children[0] : undefined;
      if (only && isBareWrapper(node, roles)) return [only];
      if (only && filter === "interactive" && /^(?:cell|gridcell)$/.test(node.role)
        && node.name === only.name && !/\[(?!ref=|box=)/.test(splitLine(node)?.attrs ?? "[")) return [only];
      const shown = isControl(node) ? withoutRepeatedText(node, children) : children;
      return [{ ...node, raw: compactLine(node, shown, filter), children: shown }];
    });
    return out.length === 1 && out[0].children.length > 0 && out[0].role !== "listitem"
      && isBareWrapper(out[0], roles) ? out[0].children : out;
  };
  return compactList(roots);
}

const isControl = (node: SnapNode): boolean =>
  INTERACTIVE_ROLES.has(node.role) && !ORIENTATION_ROLES.has(node.role);

function withoutRepeatedText(node: SnapNode, children: SnapNode[]): SnapNode[] {
  // A field with a placeholder carries its value as a text child.
  if (VALUE_ROLES.has(node.role)) return children;
  const texts = children.map(plainText);
  const joined = texts.filter((t) => t !== undefined).join(" ");
  return joined !== "" && joined === node.name ? children.filter((_, i) => texts[i] === undefined) : children;
}

function compactLine(node: SnapNode, children: SnapNode[], filter: "interactive" | "all"): string {
  const parts = splitLine(node);
  if (!parts) return node.raw;
  let { head, attrs, tail } = parts;
  if (isControl(node)) {
    attrs = attrs.replace(" [cursor=pointer]", "");
    // A field's value is never a repeat, even when it equals the label.
    if (tail === `: ${node.name}` && !VALUE_ROLES.has(node.role)) tail = "";
  }
  if (filter === "all" && node.role === "row" && children.length > 1 && node.name !== ""
    && children.every((c) => c.name !== "") && children.map((c) => c.name).join(" ") === node.name) {
    head = "row";
  }
  if (tail === ":" && children.length === 0) tail = "";
  return head + attrs + tail;
}

/**
 * Collapse long runs of similar siblings. When a parent has more than
 * `threshold` consecutive children sharing role + identical non-empty name, keep the first
 * `keep` and replace the rest with a self-describing marker pointing at a ref
 * the caller can scope into.
 */
export function collapseSiblings(
  roots: SnapNode[],
  threshold = DEFAULT_COLLAPSE_THRESHOLD,
  keep = DEFAULT_COLLAPSE_KEEP,
): SnapNode[] {
  return roots.map((n) => collapseNode(n, threshold, keep));
}

function collapseNode(node: SnapNode, threshold: number, keep: number): SnapNode {
  const children = node.children.map((c) => collapseNode(c, threshold, keep));
  const collapsed: SnapNode[] = [];

  let i = 0;
  while (i < children.length) {
    const start = i;
    const sig = siblingSignature(children[i]);
    let j = i + 1;
    while (sig !== undefined && j < children.length && siblingSignature(children[j]) === sig) j++;
    const runLen = j - start;
    if (runLen > threshold) {
      for (let k = start; k < start + keep; k++) collapsed.push(children[k]);
      const hidden = runLen - keep;
      const scopeRef = node.ref ?? firstRef(children[start]);
      const hint = scopeRef ? ` (scope_ref=${scopeRef} to expand)` : "";
      collapsed.push(makeMarker(node.depth + 1, `... and ${hidden} more similar items${hint}`));
    } else {
      for (let k = start; k < j; k++) collapsed.push(children[k]);
    }
    i = j;
  }

  return { ...node, children: collapsed };
}

function siblingSignature(node: SnapNode): string | undefined {
  // Unnamed containers and numbered products are not interchangeable.
  return node.name.trim() ? `${node.role}\0${node.name}` : undefined;
}

function firstRef(node: SnapNode): string | undefined {
  if (node.ref) return node.ref;
  for (const child of node.children) {
    const r = firstRef(child);
    if (r) return r;
  }
  return undefined;
}

function makeMarker(depth: number, textValue: string): SnapNode {
  return {
    depth,
    role: "",
    name: "",
    attrs: [],
    raw: textValue,
    hasColon: false,
    children: [],
  };
}

/** Serialize a node tree back to the YAML-ish "- …" form. */
export function serialize(roots: SnapNode[]): string {
  const lines: string[] = [];
  for (const node of roots) serializeNode(node, 0, lines);
  return lines.join("\n");
}

function serializeNode(node: SnapNode, depth: number, lines: string[]): void {
  const pad = INDENT.repeat(depth);
  // `raw` may contain embedded newlines from block scalars; indent them too.
  const rawLines = node.raw.split("\n");
  lines.push(`${pad}- ${rawLines[0]}`);
  for (let i = 1; i < rawLines.length; i++) lines.push(rawLines[i]);
  for (const child of node.children) serializeNode(child, depth + 1, lines);
}

/** Collect every ref present in a tree, in document order. */
export function collectRefs(roots: SnapNode[]): string[] {
  const refs: string[] = [];
  const walk = (n: SnapNode) => {
    if (n.ref) refs.push(n.ref);
    n.children.forEach(walk);
  };
  roots.forEach(walk);
  return refs;
}

/**
 * Truncate at a line boundary with a self-describing tail. `fullChars` is the
 * untruncated length so the tail can report it.
 */
export function truncateWithTail(text: string, maxChars: number, filter: "interactive" | "all" = "all"): { text: string; truncated: boolean; fullChars: number } {
  const fullChars = text.length;
  if (fullChars <= maxChars) return { text, truncated: false, fullChars };

  const tail = `\n[truncated: full snapshot is ${fullChars} chars; narrow with scope_ref${filter === "interactive" ? "" : " or filter=interactive"}, or raise max_chars]`;
  const budget = Math.max(0, maxChars - tail.length);
  let cut = text.lastIndexOf("\n", budget);
  if (cut <= 0) cut = budget; // no newline in budget: hard cut
  const head = text.slice(0, cut).replace(/\n+$/, "");
  return { text: head + tail, truncated: true, fullChars };
}

/**
 * Full post-processing pipeline over a raw aria-snapshot string.
 * Pure: no browser needed.
 */
export function renderSnapshot(rawYaml: string, options: SnapshotRenderOptions = {}): RenderedSnapshot {
  const {
    filter = "all",
    maxChars = DEFAULT_MAX_CHARS,
    collapseThreshold = DEFAULT_COLLAPSE_THRESHOLD,
    collapseKeep = DEFAULT_COLLAPSE_KEEP,
    compact = true,
  } = options;

  let tree = parseAriaYaml(rawYaml);
  if (filter === "interactive") tree = filterInteractive(tree);
  // Register refs before collapsing, compacting or truncating the output.
  const refs = collectRefs(tree);
  // Collapse first: with their wrappers gone, the "Delete" buttons of many
  // different entries would look like one run of similar siblings.
  tree = collapseSiblings(tree, collapseThreshold, collapseKeep);
  if (compact) tree = compactTree(tree, filter);

  const serialized = serialize(tree);
  const { text, truncated, fullChars } = truncateWithTail(serialized, maxChars, filter);
  return { text, refs, truncated, fullChars };
}

// ---------------------------------------------------------------------------
// Secret masking
// ---------------------------------------------------------------------------

/** Replaces a password field's value in a snapshot line. */
export const MASKED_VALUE = "••••••";

/** Playwright's YAML double-quoted form of a value (mirrors yamlEscapeValueIfNeeded). */
function yamlQuoted(value: string): string {
  const escaped = value.replace(/[\\"\x00-\x1f\x7f-\x9f]/g, (c) => {
    switch (c) {
      case "\\": return "\\\\";
      case '"': return '\\"';
      case "\b": return "\\b";
      case "\f": return "\\f";
      case "\n": return "\\n";
      case "\r": return "\\r";
      case "\t": return "\\t";
      default: return "\\x" + c.charCodeAt(0).toString(16).padStart(2, "0");
    }
  });
  return `"${escaped}"`;
}

/**
 * Mask password-field values in a raw aria snapshot.
 *
 * Playwright renders an `<input type=password>` as an ordinary `textbox` whose
 * value is the plain-text password, so an autofilled or typed password would
 * otherwise reach the model (and the browser_find sub-model) in every snapshot.
 * `secrets` are the current values of the page's password inputs; any textbox
 * line whose value is one of them is masked. Pure; the browser read lives in
 * the session.
 */
export function maskSecretValues(yaml: string, secrets: readonly string[]): string {
  const tails = new Set<string>();
  for (const secret of secrets) {
    if (typeof secret !== "string" || secret === "") continue;
    tails.add(secret);
    tails.add(yamlQuoted(secret));
  }
  if (tails.size === 0) return yaml;
  return yaml
    .split("\n")
    .map((line) => {
      if (!/^\s*- '?textbox\b/.test(line)) return line;
      for (const tail of tails) {
        if (line.endsWith(`: ${tail}`)) return line.slice(0, line.length - tail.length) + MASKED_VALUE;
      }
      return line;
    })
    .join("\n");
}
