"""Per-tool usage counts and result sizes over a session-audit export.

Run: python -B scripts/measure_tool_usage.py <export-dir> [--json out.json]

<export-dir> is a directory written by the session-audit export: one
sub-directory per session holding ``events.jsonl`` (and optionally a
``manifest.json`` at the top). The script reads only event types, tool names,
error flags, token counts and the LENGTH of each tool input and result.

It prints counts and sizes only. It never prints or writes tool inputs, tool
outputs, prompts, titles or any other session content, so its output is safe
to paste into a PR or a report. Tool names are content too: a custom MCP
server's name can carry a private project name, and a model can call a name
it made up. Only public tool names (this app's own catalog, the Claude CLI's
built-ins and the bundled browser server) are printed; every other name gets
an anonymous label such as ``other-mcp-1``. Keep it that way: an export holds
private conversation data and must never be committed.

Columns: calls, sessions using the tool, errors, total result chars, share of
all result chars, p50 / p90 / max result chars and p50 input chars.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]

_PREFIXES = ("mcp__fluid_bundled__", "mcp__builtins__")
_TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "cache_creation_tokens")

#: The Claude Code CLI's own tools, as a delegated session names them.
CLAUDE_CLI_TOOLS = frozenset({
    "Agent", "AskUserQuestion", "Bash", "BashOutput", "Edit", "EnterPlanMode",
    "ExitPlanMode", "Glob", "Grep", "KillBash", "KillShell", "LS",
    "ListMcpResourcesTool", "Monitor", "MultiEdit", "NotebookEdit", "NotebookRead",
    "Read", "ReadMcpResourceTool", "Skill", "SlashCommand", "Task", "TaskCreate",
    "TaskGet", "TaskList", "TaskOutput", "TaskStop", "TaskUpdate", "TodoWrite",
    "ToolSearch", "WebFetch", "WebSearch", "Write",
})
#: The bundled browser MCP server (browser-mcp/src).
BROWSER_TOOLS = frozenset(f"mcp__browser__browser_{name}" for name in (
    "act", "batch", "console", "eval", "find", "navigate", "network", "read_text",
    "record", "resize", "screenshot", "snapshot", "status", "tabs", "upload", "wait",
))


def short(name) -> str:
    """The tool's bare name, without the bridge/server prefixes."""
    name = str(name or "?")
    for prefix in _PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name


def app_tool_names() -> frozenset:
    """This app's own tool names on both engine legs (owner fixture), plus
    every app builtin. Empty when the app cannot be imported here: then every
    name outside the static lists is anonymised, never printed."""
    sys.path[:0] = [str(ROOT), str(ROOT / "fluid")]
    try:
        from app.mcp.builtin_tools import get_builtin_tool_names
        from scripts.measure_prompt_catalog import compile_fixture

        names = {short(n) for n in get_builtin_tool_names()}
        for native in (True, False):
            names |= {short(spec.name) for spec in compile_fixture(native=native)[2]}
        return frozenset(names)
    except Exception as exc:  # noqa: BLE001 — anonymise rather than fail
        print(f"note: app tool catalog unavailable ({type(exc).__name__}); "
              "app tools are anonymised too", file=sys.stderr)
        return frozenset()


class Labels:
    """Public tool names pass through; every other name gets a stable
    anonymous label for this run (``other-mcp-N`` for MCP tools, else
    ``other-tool-N``)."""

    def __init__(self, known):
        self.known = frozenset(known) | CLAUDE_CLI_TOOLS | BROWSER_TOOLS
        self.assigned: dict = {}

    def __call__(self, raw) -> str:
        name = short(raw)
        if name in self.known:
            return name
        if name not in self.assigned:
            kind = "mcp" if name.startswith("mcp__") else "tool"
            count = sum(1 for label in self.assigned.values() if label.startswith(f"other-{kind}-"))
            self.assigned[name] = f"other-{kind}-{count + 1}"
        return self.assigned[name]


def pct(values, q: float) -> int:
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def _events(path: Path):
    """Each event row as a dict; malformed lines and non-object rows are skipped."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _num(value) -> int:
    """A token count as an int; anything unparseable counts as 0 (never an
    exception, whose message would quote the value)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def aggregate(root: Path, known=None) -> dict:
    """Counts and sizes for every session directory under ``root``.

    ``known``: public tool names to print as-is (default: :func:`app_tool_names`).
    """
    label = Labels(app_tool_names() if known is None else known)
    calls = collections.Counter()
    sessions_using = collections.defaultdict(set)
    errors = collections.Counter()
    out_sizes = collections.defaultdict(list)
    in_sizes = collections.defaultdict(list)
    first_prefix = collections.defaultdict(list)  # engine -> first-request input tokens
    surface_sizes = collections.defaultdict(list)  # engine -> tools offered
    offered = collections.Counter()  # tool -> delegated sessions that offered it
    engines = collections.Counter()
    total_out = collections.Counter()  # engine -> result chars
    usage = collections.Counter()
    sessions = 0
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        path = d / "events.jsonl"
        if not path.exists() or path.stat().st_size == 0:
            continue
        engine, first_usage, surface, rows = "native", None, None, []
        for row in _events(path):
            if row.get("src") == "session_events":
                engine = "mirror"
            ev = row.get("event")
            if not isinstance(ev, dict):
                continue
            cls = ev.get("_cls")
            if cls == "DelegatedSurface":
                if engine != "mirror":
                    engine = "delegated"
                if surface is None:
                    tools = ev.get("tools")
                    surface = tools if isinstance(tools, list) else []
            elif cls == "Usage":
                total = sum(_num(ev.get(k)) for k in _TOKEN_KEYS)
                if first_usage is None and total:
                    first_usage = total
                for k in (*_TOKEN_KEYS, "output_tokens"):
                    usage[k] += _num(ev.get(k))
                usage["calls"] += 1
            elif cls in ("ToolUse", "ToolResult"):
                rows.append(ev)
        engines[engine] += 1
        if engine == "mirror":
            continue
        sessions += 1
        if first_usage:
            first_prefix[engine].append(first_usage)
        if surface is not None:
            surface_sizes[engine].append(len(surface))
            for tool in {label(t) for t in surface}:
                offered[tool] += 1
        seen = set()
        for ev in rows:
            key = (ev.get("_cls"), str(ev.get("tool_use_id")))
            if key in seen:
                continue
            seen.add(key)
            name = label(ev.get("name"))
            if ev.get("_cls") == "ToolUse":
                calls[name] += 1
                sessions_using[name].add(d.name)
                in_sizes[name].append(len(json.dumps(ev.get("input"), default=str)))
                continue
            out = ev.get("output")
            text = out if isinstance(out, str) else json.dumps(out, default=str)
            out_sizes[name].append(len(text))
            total_out[engine] += len(text)
            if ev.get("is_error"):
                errors[name] += 1
    return {
        "sessions": sessions, "engines": dict(engines), "usage": dict(usage),
        "calls": dict(calls), "errors": dict(errors),
        "sessions_using": {k: len(v) for k, v in sessions_using.items()},
        "out_total": {k: sum(v) for k, v in out_sizes.items()},
        "out_p50": {k: pct(v, .5) for k, v in out_sizes.items()},
        "out_p90": {k: pct(v, .9) for k, v in out_sizes.items()},
        "out_max": {k: max(v or [0]) for k, v in out_sizes.items()},
        "in_p50": {k: pct(v, .5) for k, v in in_sizes.items()},
        "offered": dict(offered),
        "never_called": sorted(t for t in offered if t not in calls),
        "anonymised_names": len(label.assigned),
        "first_prefix": {k: {"n": len(v), "p50": pct(v, .5), "p90": pct(v, .9), "max": max(v)}
                         for k, v in first_prefix.items()},
        "surface": {k: {"n": len(v), "p50": pct(v, .5), "max": max(v)}
                    for k, v in surface_sizes.items()},
        "result_chars_by_engine": dict(total_out),
    }


def render(stats: dict) -> str:
    usage = stats["usage"]
    lines = [
        f"sessions with engine events: {stats['sessions']}; engines={stats['engines']}",
        f"model calls={usage.get('calls', 0):,} input={usage.get('input_tokens', 0):,} "
        f"cache_read={usage.get('cache_read_tokens', 0):,} "
        f"cache_write={usage.get('cache_creation_tokens', 0):,} "
        f"output={usage.get('output_tokens', 0):,}",
    ]
    for engine, row in stats["first_prefix"].items():
        lines.append(f"first-request input tokens [{engine}]: n={row['n']} p50={row['p50']:,} "
                     f"p90={row['p90']:,} max={row['max']:,}")
    for engine, row in stats["surface"].items():
        lines.append(f"tools offered [{engine}]: n={row['n']} p50={row['p50']} max={row['max']}")
    lines.append(f"result chars by engine: {stats['result_chars_by_engine']}")
    calls, out_total = stats["calls"], stats["out_total"]
    total_chars = sum(out_total.values())
    lines.append(f"tool calls={sum(calls.values()):,} result chars={total_chars:,} "
                 f"distinct tools called={len(calls)}; non-public names anonymised="
                 f"{stats['anonymised_names']}")
    lines.append("")
    lines.append(f"{'tool':52} {'calls':>7} {'sess':>5} {'err':>5} "
                 f"{'out_total':>12} {'share':>6} {'p50':>7} {'p90':>7} {'max':>9} {'in_p50':>6}")
    for name, count in sorted(calls.items(), key=lambda kv: -out_total.get(kv[0], 0)):
        total = out_total.get(name, 0)
        lines.append(
            f"{name[:52]:52} {count:7,} {stats['sessions_using'].get(name, 0):5} "
            f"{stats['errors'].get(name, 0):5} "
            f"{total:12,} {100 * total / max(total_chars, 1):5.1f}% "
            f"{stats['out_p50'].get(name, 0):7,} {stats['out_p90'].get(name, 0):7,} "
            f"{stats['out_max'].get(name, 0):9,} {stats['in_p50'].get(name, 0):6,}")
    never = stats["never_called"]
    lines.append(f"\noffered in a delegated session but never called ({len(never)}):")
    lines.append(", ".join(never))
    return "\n".join(lines)


class _Parser(argparse.ArgumentParser):
    """argparse's errors quote the offending argument, which can be a private
    path; say only that the arguments were wrong."""

    def error(self, message):  # noqa: ARG002 — the message is not printed
        self.print_usage(sys.stderr)
        self.exit(2, "error: invalid arguments (see --help)\n")


def _fail(operation: str, exc: BaseException) -> int:
    # The operation and the exception type only: an OS error's text names the
    # file, and other messages can quote export content.
    print(f"error: {operation} failed ({type(exc).__name__})", file=sys.stderr)
    return 1


def main(argv=None, *, known=None) -> int:
    parser = _Parser(description=__doc__.splitlines()[0])
    parser.add_argument("export_dir", type=Path, help="session-audit export directory")
    parser.add_argument("--json", type=Path, help="also write the aggregate (sizes only) here")
    args = parser.parse_args(argv)
    try:
        stats = aggregate(args.export_dir, known)
    except OSError as exc:
        return _fail("reading the export", exc)
    except Exception as exc:  # noqa: BLE001 — never a traceback quoting content
        return _fail("aggregating the export", exc)
    print(render(stats))
    if args.json:
        try:
            args.json.write_text(json.dumps(stats, indent=1))
        except OSError as exc:
            return _fail("writing the JSON", exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
