"""Projection — ToolRegistry specs → typed Python stubs for the kernel VFS.

Progressive disclosure, code-mode flavor: instead of N tool schemas in the
prompt, the model gets four tools and a virtual ``tools/`` package. It calls
``list_tools`` / ``search_tools`` to find a tool, ``read_tool_docs`` to see the
generated stub (signature + docstring), then ``from tools import <name>`` inside
``run_python`` (``tools.<name>`` as a module path still resolves to the stub, so
``from tools.<name> import <name>`` keeps working). Calling a stub routes to
``__host_call__``.

JSON Schema → signature mapping (per the plan): ``string→str``, ``integer→int``,
``number→float``, ``boolean→bool``, ``array→list``, ``object→dict``; required
params first, optionals default ``None``; docstring = the full description + a
``Parameters:`` block + ``[risk: X]``.
Tools with ``code_mode_allowed=False`` are still *listed* and get a stub, but the
stub is annotated "JSON-path only" and the host gate rejects the call (hard,
host-side) — so the escape hatch cannot be bypassed from inside the kernel.

**Deferral.** A registry entry whose schema is not loaded (an MCP catalog, a
host-deferred in-proc server) is *deferred*: it gets the same stub and is just
as callable, but a host rendering per-tool documentation into the prompt must
collapse it to name + one-liner and let the model pull the rest with
``read_tool_docs``. Deferral is a prompt-cost decision, never a capability one —
:meth:`Projection.is_deferred` says which tools it applies to, and the stub in
the kernel VFS carries the full docs either way (so a bad call still gets the
real signature back from the runner's TypeError hint).
"""

from __future__ import annotations

import keyword
from collections.abc import Callable, Iterable

from fluid.tools.registry import ToolSpec

_TYPE_MAP = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}


def func_name(tool_name: str) -> str:
    """Last segment of ``mcp__server__tool`` (or the bare builtin name)."""
    return tool_name.split("__")[-1]


def _sanitize_full(tool_name: str) -> str:
    base = tool_name
    base = base.removeprefix("mcp__")
    return base.replace("__", "_")


def _py_ident(name: str) -> str:
    out = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in name)
    if not out or out[0].isdigit():
        out = "_" + out
    if keyword.iskeyword(out):
        out += "_"
    return out


def _annotation(schema: dict) -> str:
    t = schema.get("type")
    if isinstance(t, list):  # e.g. ["string", "null"]
        t = next((x for x in t if x != "null"), None)
    return _TYPE_MAP.get(t, "object")


def _first_line(text: str) -> str:
    for line in (text or "").strip().splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _param_doc(pyname: str, prop: dict, *, required: bool) -> str:
    """One ``Parameters:`` entry — ``name (type, required|optional): desc``."""
    head = f"{pyname} ({_annotation(prop)}, {'required' if required else 'optional'})"
    desc = str(prop.get("description") or "").strip()
    extras: list[str] = []
    enum = prop.get("enum")
    if isinstance(enum, (list, tuple)) and enum:
        extras.append("one of: " + ", ".join(str(v) for v in enum))
    if "default" in prop:
        extras.append(f"default: {prop['default']!r}")
    if extras:
        joined = "; ".join(extras)
        desc = f"{desc} ({joined})" if desc else joined
    return f"{head}: {desc}" if desc else f"{head}:"


def _docstring_block(lines: list[str]) -> str:
    """Render doc lines as a compilable, correctly indented docstring literal.

    The tool description is reproduced verbatim, so it may contain anything —
    backslashes, quotes, even a literal ``\"\"\"``. Backslashes are doubled and
    triple quotes escaped so the generated module still parses; both render
    back to the original text when the model reads ``__doc__``.
    """
    first, *rest = lines or [""]
    body = "\n".join([first] + [f"    {line}" if line else "" for line in rest])
    body = body.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if body.endswith('"'):
        body = body[:-1] + '\\"'
    return f'    """{body}\n    """'


# Tools whose code-mode result carries structured attributes (see
# ``vfs.ShellResult``). Named in the stub so read_tool_docs teaches them.
_SHELL_RESULT_DOC = (
    "Returns: the result text (print it as usual) with attributes .output "
    "(the raw command output: no fence, no [exit code] line — still untrusted "
    "data), .exit_code, .ok, .failed{task}. Use .output to save or parse the "
    "output, e.g. Write(file_path=p, content=r.output); never parse the fence."
)
_RESULT_FIELD_DOCS = {
    "Bash": _SHELL_RESULT_DOC.format(task=""),
    "Monitor": _SHELL_RESULT_DOC.format(
        task=" and .task_id (.output and .exit_code are None while it runs in "
        "the background)"
    ),
}


def stub_source(spec: ToolSpec, func: str) -> str:
    """Generate the typed stub module source for one tool."""
    schema = spec.input_schema or {}
    props: dict[str, dict] = schema.get("properties", {}) or {}
    required = list(schema.get("required", []) or [])

    ordered = [p for p in props if p in required] + [p for p in props if p not in required]
    params: list[str] = []
    py_by_json: dict[str, str] = {}
    for jname in ordered:
        pyname = _py_ident(jname)
        py_by_json[jname] = pyname
        ann = _annotation(props.get(jname, {}))
        if jname in required:
            params.append(f"{pyname}: {ann}")
        else:
            params.append(f"{pyname}: {ann} | None = None")
    sig = ", ".join(params)

    # The docstring carries the tool's FULL description (the model has no other
    # schema for it in code-mode) plus a Parameters block, so a stub read via
    # read_tool_docs is as informative as the JSON schema would have been.
    description = (spec.description or "").strip()
    doc_lines: list[str] = description.splitlines() if description else [func]
    if ordered:
        doc_lines.append("")
        doc_lines.append("Parameters:")
        for jname in ordered:
            doc_lines.append("  " + _param_doc(
                py_by_json[jname], props.get(jname, {}) or {}, required=jname in required,
            ))
    returns = _RESULT_FIELD_DOCS.get(spec.name)
    if returns:
        doc_lines.append("")
        doc_lines.append(returns)
    doc_lines.append("")
    doc_lines.append(f"[risk: {spec.risk}]")
    if not spec.code_mode_allowed:
        doc_lines.append("JSON-path only — not callable from code-mode; the host gate rejects it.")

    body: list[str] = [f'def {func}({sig}) -> str:', _docstring_block(doc_lines), "    _args: dict = {}"]
    for jname in ordered:
        pyname = py_by_json[jname]
        if jname in required:
            body.append(f'    _args[{jname!r}] = {pyname}')
        else:
            body.append(f"    if {pyname} is not None:")
            body.append(f'        _args[{jname!r}] = {pyname}')
    body.append(f'    return __host_call__({spec.name!r}, _args)')
    return "\n".join(body) + "\n"


class Projection:
    """A snapshot of the registry's work-tools, projected to VFS stubs.

    ``tool_filter`` is the session's tool-surface predicate (ruling T9): a spec
    it rejects is dropped here, before any leaf name exists for it, so nothing
    downstream — stubs, catalog, search, docs, or a host rendering per-tool
    documentation sections — can leak a tool the session cannot call.

    ``deferred`` is the set of REGISTRY names whose schemas the host keeps out
    of the prompt prefix (see the module docstring). It changes nothing about
    stubs or dispatch — only what a prompt-rendering host is allowed to spend
    on the tool.
    """

    def __init__(
        self,
        specs: Iterable[ToolSpec],
        *,
        tool_filter: Callable[[str], bool] | None = None,
        deferred: Iterable[str] | None = None,
        hidden: Iterable[ToolSpec] | None = None,
    ) -> None:
        self._by_leaf: dict[str, ToolSpec] = {}
        self._deferred: frozenset[str] = frozenset(deferred or ())
        for spec in specs:
            if tool_filter is not None and not tool_filter(spec.name):
                continue
            leaf = _py_ident(func_name(spec.name))
            if leaf in self._by_leaf and self._by_leaf[leaf].name != spec.name:
                leaf = _py_ident(_sanitize_full(spec.name))
            self._by_leaf[leaf] = spec
        # ``hidden``: old names of merged tools (``fluid.tools.aliases``). They
        # get an importable stub so old code keeps running, and nothing else:
        # no catalog entry, search hit or docs. A listed leaf always wins.
        self._hidden: dict[str, ToolSpec] = {}
        for spec in hidden or ():
            if tool_filter is not None and not tool_filter(spec.name):
                continue
            leaf = _py_ident(func_name(spec.name))
            if leaf not in self._by_leaf and leaf not in self._hidden:
                self._hidden[leaf] = spec

    def leaves(self) -> list[str]:
        return sorted(self._by_leaf)

    def is_deferred(self, name: str) -> bool:
        """Whether ``name`` (leaf or full tool name) is documented on demand."""
        spec = self.spec_for(name)
        return spec is not None and spec.name in self._deferred

    def deferred_leaves(self) -> list[str]:
        """Leaves whose docs a host must NOT inline into the prompt."""
        return sorted(
            leaf for leaf, spec in self._by_leaf.items() if spec.name in self._deferred
        )

    def one_liner(self, name: str) -> str:
        """The catalog summary for one tool — the whole prompt budget a
        deferred tool gets. Same text ``entries`` puts after the leaf name."""
        spec = self.spec_for(name)
        if spec is None:
            return ""
        note = "" if spec.code_mode_allowed else "  [JSON-path only]"
        return f"{_first_line(spec.description)} [risk: {spec.risk}]{note}"

    def spec_for(self, name: str) -> ToolSpec | None:
        if name in self._by_leaf:
            return self._by_leaf[name]
        for leaf, spec in self._by_leaf.items():  # allow lookup by full tool name
            if spec.name == name:
                return spec
        return None

    def leaf_for(self, name: str) -> str | None:
        if name in self._by_leaf:
            return name
        for leaf, spec in self._by_leaf.items():
            if spec.name == name:
                return leaf
        return None

    def sources(self) -> dict[str, str]:
        """``{leaf: stub_source}`` for the kernel VFS (hidden old names too)."""
        out = {leaf: stub_source(spec, leaf) for leaf, spec in self._hidden.items()}
        out.update({leaf: stub_source(spec, leaf) for leaf, spec in self._by_leaf.items()})
        return out

    DEFERRED_NOTE = "  [deferred — read_tool_docs for the signature]"

    def entries(self) -> list[tuple[str, str]]:
        """``[(leaf, one_liner)]`` sorted by leaf — for ``list_tools``.

        Deferred tools are flagged: their docs are not in the prompt, so the
        catalog is where the model learns to fetch them before the first call.
        """
        return [
            (
                leaf,
                self.one_liner(leaf)
                + (self.DEFERRED_NOTE if self.is_deferred(leaf) else ""),
            )
            for leaf in sorted(self._by_leaf)
        ]

    def search(self, query: str) -> list[tuple[str, str]]:
        tokens = [t for t in query.lower().split() if t]
        scored: list[tuple[int, str, str]] = []
        for leaf, one in self.entries():
            hay = f"{leaf} {self._by_leaf[leaf].name} {one}".lower()
            score = sum(1 for t in tokens if t in hay)
            if not tokens and query.lower() in hay:
                score = 1
            if score:
                scored.append((score, leaf, one))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [(leaf, one) for _, leaf, one in scored]

    def docs(self, name: str) -> str | None:
        leaf = self.leaf_for(name)
        if leaf is None:
            return None
        return stub_source(self._by_leaf[leaf], leaf)
