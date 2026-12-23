/**
 * Snapshot engine.
 *
 * We rely on Playwright's public aria-snapshot AI surface:
 *
 *     page.locator(scope).ariaSnapshot({ mode: "ai" })
 *
 * (verified against playwright-core 1.61) which emits a YAML-ish tree where
 * interactable, visible, pointer-receiving nodes carry `[ref=eN]` and, only
 * when asked with `boxes:true`, `[box=x,y,w,h]`. Everything below is a pure post-processor over
 * that string — filtering, repeated-sibling collapsing, and self-describing
 * truncation — so version churn in Playwright is contained to the one call
 * above. All the transforms are exported and browser-free for unit testing.
 *
 * Every node that survives the filter is printed, wrappers included: an unnamed
 * `generic` is what says which record a button belongs to.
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

/**
 * `[cursor=pointer]` on a control, which is clickable by its role. Elsewhere it
 * stays: there it is the only sign that the element can be clicked. Playwright
 * quotes the whole key when the name holds YAML syntax, hence the `'?`.
 */
const CONTROL_CURSOR_RE = new RegExp(
  "^(\\s*- '?(?:link|button|textbox|searchbox|combobox|checkbox|radio|tab|menuitem|menuitemcheckbox|menuitemradio|option|slider|spinbutton|switch)" +
    '(?: "(?:[^"\\\\]|\\\\.)*")?(?: \\[[^\\]]*\\])*?) \\[cursor=pointer\\]',
  "gm",
);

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

/** Parse the portion of a line after the leading "- ". */
export function parseNodeContent(content: string, depth: number): SnapNode {
  let raw = content;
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
  } = options;

  let tree = parseAriaYaml(rawYaml.replace(CONTROL_CURSOR_RE, "$1"));
  if (filter === "interactive") tree = filterInteractive(tree);
  // Register refs before collapsing or truncating the output.
  const refs = collectRefs(tree);
  tree = collapseSiblings(tree, collapseThreshold, collapseKeep);

  const serialized = serialize(tree);
  const { text, truncated, fullChars } = truncateWithTail(serialized, maxChars, filter);
  return { text, refs, truncated, fullChars };
}

// ---------------------------------------------------------------------------
// Secret masking
// ---------------------------------------------------------------------------

/** Replaces a password field's value in a snapshot line. */
export const MASKED_VALUE = "••••••";

const FIELD_ROLES = "(?:textbox|searchbox|combobox|spinbutton)\\b";
/** A field's line: its key, then the value when it is printed inline. A key that does not parse ends at the first colon. */
const FIELD_RE = new RegExp(
  `^( *- (?:'${FIELD_ROLES}(?:[^']|'')*'|${FIELD_ROLES}(?: "(?:[^"\\\\]|\\\\.)*"| /.*?/)?(?: \\[[^\\]]*\\])*|${FIELD_ROLES}.*?)):(?: (.+))?$`);
/** Where Playwright prints the value of a field whose placeholder has a line of its own. */
const TEXT_RE = /^( *- text): (.+)$/;
/** A node's name: a JSON string, or bare when it starts and ends with "/". */
const NAME_RE = /(?<=^ *- '?[a-z]+ )(?:"(?:[^"\\]|\\.)*"|\/.*\/)/;

/** The text of a printed YAML scalar, which is bare or double-quoted; undefined when it is malformed. */
function scalarText(yaml: string): string | undefined {
  if (!yaml.startsWith('"')) return yaml;
  try {
    return JSON.parse(yaml.replace(/\\(?:x(..)|.)/g, (escape, hex) => hex ? `\\u00${hex}` : escape));
  } catch { return undefined; }
}

/** Mask `secret` where it stands as a whole word in the name on a node's line. */
function maskInName(line: string, secret: string): string {
  const json = JSON.stringify(secret).slice(1, -1);
  const forms = [json, json.replace(/'/g, "''"), secret].map(form => form.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  return line.replace(NAME_RE, name => name.replace(new RegExp(`(?<![^\\s"])(?:${forms.join("|")})(?![^\\s"])`, "g"), MASKED_VALUE));
}

/**
 * Mask password-field values in a raw aria snapshot.
 *
 * Playwright renders an `<input type=password>` as an ordinary field whose
 * value is the plain-text password, so an autofilled or typed password would
 * otherwise reach the model (and the browser_find sub-model) in every snapshot.
 * The value is printed on the field's line or on a text line under it, and
 * again in the names of the rows, cells and headings around it. Only those
 * places are masked, and names everywhere for a `linked` value: other text that
 * equals a password is left alone. `secrets` are the current values of the
 * page's password inputs, and `linked` those another control's name may be
 * built from. `unread` says where they could not be read; there, every field's
 * value is masked, and with `hideNames` every name.
 * Pure; the browser read lives in the session.
 */
export function maskSecretValues(yaml: string, secrets: readonly string[], unread?: "page" | "frames", linked: readonly string[] = [], hideNames = false): string {
  // Whitespace is collapsed as Playwright collapses it when it prints a value. Longest first.
  const printed = (some: readonly string[]) => [...new Set(some.map(secret => secret.replace(/[\u200b\u00ad]/g, "").trim().replace(/\s+/g, " ")))]
    .filter(Boolean).sort((a, b) => b.length - a.length);
  const values = printed(secrets);
  const everywhere = [...linked];
  if (!values.length && !unread) return yaml;
  const lines = yaml.split("\n");
  const open: Array<{ indent: number; at: number }> = []; // the current line's ancestors
  lines.forEach((line, at) => {
    const indent = line.search(/\S/);
    while (open.length && open[open.length - 1].indent >= indent) open.pop();
    const below = open.length && FIELD_RE.test(lines[open[open.length - 1].at]) ? TEXT_RE.exec(line) : null;
    const [, key, value] = below ?? FIELD_RE.exec(line) ?? [];
    const unknown = unread === "page" || (unread && [...open.map(node => lines[node.at]), line].some(l => /^ *- '?iframe\b|\[ref=f\d/.test(l)));
    const shown = value && scalarText(value);
    // CSS ::before/::after text on the field follows its value.
    if (value && (unknown || shown === undefined || values.some(v => shown === v || shown.startsWith(`${v} `)))) {
      lines[at] = `${key}: ${MASKED_VALUE}`;
      for (const node of below ? open.slice(0, -1) : open) lines[node.at] = values.reduce(maskInName, lines[node.at]);
      if (unknown && shown) everywhere.push(shown);
    }
    if (unknown && hideNames) lines[at] = lines[at].replace(NAME_RE, `"${MASKED_VALUE}"`);
    open.push({ indent, at });
  });
  const named = printed(everywhere);
  return lines.map(line => named.reduce(maskInName, line)).join("\n");
}
