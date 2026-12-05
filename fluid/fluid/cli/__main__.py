"""``fluid`` console entry — chat, run, sessions, config, and migration.

  fluid chat [--tui]        interactive REPL (or Textual TUI)
  fluid run "<prompt>"      one-shot: stream the reply, then exit
  fluid sessions [--limit]  list persisted sessions from the JSONL store
  fluid config              print the resolved layered config
  fluid login chatgpt       sign in to a ChatGPT subscription (--provider chatgpt)
  fluid import-settings     preview an explicit provider-to-Fluid migration

``chat`` and ``run`` accept ``--resume <session-id>`` to pick up an existing
session, or ``--continue`` for the most recently active one. Both build the
engine against the stored session, so the engine's own resume path (deferred
catalog, compaction, background tasks) rehydrates on the first turn.

The heavy lifting lives in ``fluid.cli.config`` (engine construction with the
instruction stack injected) and ``fluid.cli.repl`` (rendering/permissions). The
one-shot path (:func:`run_once`) is the offline-testable seam — a fake provider
can be injected without touching argparse or the network.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import nullcontext
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path
from typing import Any, TextIO

from fluid.cli.config import (
    format_sessions,
    host_of,
    latest_session_id,
    list_sessions,
    make_engine,
    make_store,
)
from fluid.cli.repl import (
    SIGINT_EXIT_CODE,
    Repl,
    abandon_stdin_read,
    auto_answer,
    auto_deny,
    render_continual_update,
    request_interrupt,
    sigint_scope,
    stream_turn,
    tty_permission_responder,
    tty_question_responder,
)
from fluid.config.loader import load_config
from fluid.config.model import HarnessConfig
from fluid.context.screening import REDACTED, is_credential_name, redact_argv, redact_text
from fluid.events import ErrorEvent, Event, Interrupted, TurnComplete, Usage
from fluid.events.bus import EventBus
from fluid.store.base import SessionLocked


def _cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if getattr(args, "provider", None):
        overrides["default_provider"] = args.provider
    if getattr(args, "model", None):
        overrides["model_override"] = args.model
    if getattr(args, "code_mode", False):
        overrides["code_mode"] = True
    if getattr(args, "continual", False):
        overrides["code_mode"] = True  # continual implies code-mode
        overrides["continual"] = True
    if getattr(args, "skills_dir", None):
        overrides["skills_dir"] = args.skills_dir
    if getattr(args, "approval_policy", None):
        overrides["permission"] = {"approval_policy": args.approval_policy}
    return overrides


def _resolve_config(args: argparse.Namespace, *, ask: bool = False) -> HarnessConfig:
    from fluid.config.trust import project_root
    from fluid.context.instructions import set_project_walk_bound
    from fluid.tools.child_env import set_trusted_git_roots

    # One folder, with its links followed once, serves the question, the saved
    # answer and the load: a ``--cwd`` that is a link cannot be pointed at
    # another project between them. The process's own folder is resolved
    # too: on Windows it keeps the junction or link it was entered through.
    cwd = os.path.realpath(getattr(args, "cwd", None) or os.getcwd())
    root = project_root(cwd)
    trusted = _project_trusted(args, ask=ask, cwd=cwd)
    if trusted and project_root(cwd) != root:
        # The folder's project changed while the answer was taken or saved.
        print("fluid: the working folder now leads to another project; "
              "continuing without its files.", file=sys.stderr)
        trusted = False
    # A checkout's own ``.git`` names programs git runs on a status read too.
    # The harness starts no git of its own, and rates no git command
    # read-only, in any checkout but the trusted project's. One process
    # serves one project.
    set_trusted_git_roots([root or cwd] if trusted else [])
    # Nothing above the folder the trust answer is for, and no other checkout
    # inside it, is searched for instruction files, commands, skills or
    # agents.
    set_project_walk_bound(root or cwd)
    return load_config(
        cwd=cwd,
        overrides=_cli_overrides(args),
        project_trusted=trusted,
    )


# ``fluid run --effort`` levels: the union the OpenAI-shaped serializers
# (none … max) and the Anthropic ladder (low … max) accept.
EFFORT_CHOICES = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# What an untrusted project's files could do, in the words of the question.
_TRUST_EXPLAINED = (
    "Its own files can change how fluid runs here: config (.fluid/config.toml,\n"
    "fluid.toml), settings, hooks and MCP servers (programs that start with the\n"
    "session), plugins, commands, skills, agents and instruction files."
)


def _project_trusted(
    args: argparse.Namespace, *, ask: bool, cwd: str | None = None,
) -> bool:
    """Whether this run loads the project's own files (``fluid.config.trust``).

    Trust comes from the owner only: the saved record, the ``--trust-project``
    flag for one run, or a yes at the question. The question is asked once per
    project, on a terminal, by the commands that start a session (``ask``);
    everywhere else the project's files are left out and one line on stderr
    says so. No environment variable or config value turns it on. ``cwd`` is
    the folder the caller resolved for this run; without it the ``--cwd``
    argument is resolved here.
    """
    from fluid.config.trust import is_project_trusted, project_root, trust_project

    if cwd is None:
        cwd = os.path.realpath(getattr(args, "cwd", None) or os.getcwd())
    if getattr(args, "trust_project", False) or is_project_trusted(cwd):
        return True
    root = project_root(cwd)
    if ask and sys.stdin.isatty() and sys.stdout.isatty():
        print(f"fluid: this project is not trusted yet: {root}\n{_TRUST_EXPLAINED}")
        try:
            answer = input("Trust this folder and load them? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() in ("y", "yes"):
            # The yes is for the folder that was shown. If the working folder
            # belongs to another project by now (a ``.git`` appeared above it
            # while the question was open), that one has not been answered for.
            if project_root(cwd) != root:
                print("fluid: the working folder now leads to another project; "
                      "continuing without its files.", file=sys.stderr)
                return False
            try:
                trust_project(root=root)
            except OSError as exc:
                # The answer still stands for this run; it could not be kept.
                print(f"fluid: could not save the answer ({exc}); trusting for this run only.",
                      file=sys.stderr)
            return True
        print("fluid: continuing without this project's files. "
              "Run `fluid trust` here to load them.", file=sys.stderr)
        return False
    print(f"fluid: this project is not trusted, so its own files were not loaded: {root}\n"
          "fluid: run `fluid trust` in it, or pass --trust-project for one run.",
          file=sys.stderr)
    return False


# ─── one-shot run (testable seam) ────────────────────────────────────────────


_TOKEN_KEYS = {
    "input_tokens": ("input_tokens", "prompt_tokens"),
    "output_tokens": ("output_tokens", "completion_tokens"),
    "cache_read_tokens": ("cache_read_input_tokens", "cache_read_tokens"),
    "cache_creation_tokens": ("cache_creation_input_tokens", "cache_creation_tokens"),
}
_ACP_TOKEN_KEYS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_read_tokens": "cachedReadTokens",
    "cache_creation_tokens": "cachedWriteTokens",
}


def _reported_tokens(usage: dict[str, Any]) -> dict[str, int]:
    counts = {}
    for field, keys in _TOKEN_KEYS.items():
        for key in keys:
            value = usage.get(key)
            if type(value) is int and value >= 0:
                counts[field] = value
                break
    return counts


def _write_usage_event(out: TextIO, event: Event) -> None:
    """Write normalized engine counters and any estimate flags carried by the event."""
    if isinstance(event, Usage):
        # Usage fields default to zero when the engine has no counters. Raw
        # keys distinguish that default from an engine counter, but provider
        # normalizers can already have filled missing wire fields with zero.
        counts = _reported_tokens(event.raw)
        acp = event.raw.get("acp_usage")
        for field, wire_key in _ACP_TOKEN_KEYS.items():
            count = getattr(event, field)
            wire_count = acp.get(wire_key) if isinstance(acp, dict) else None
            if count > 0 or (type(wire_count) in (int, float) and wire_count == 0):
                counts.setdefault(field, count)
        # Background checkpoints are not included in terminal accounting.
        outside_turn = event.raw.get("auxiliary_background") is True
        if not counts and not outside_turn:
            return
        record = {
            "type": "usage",
            "turn_id": event.turn_id,
            "outside_turn_totals": outside_turn,
            **counts,
        }
        if outside_turn:
            record.update(num_model_calls=1, cost_usd=event.raw.get("cost_usd"))
        provenance = event.raw
    elif isinstance(event, (TurnComplete, Interrupted, ErrorEvent)):
        record = {
            "type": "status",
            "turn_id": event.turn_id,
            "stop_reason": (
                event.stop_reason if isinstance(event, TurnComplete)
                else "interrupted" if isinstance(event, Interrupted) else "error"
            ),
            "num_model_calls": event.num_model_calls,
            "cost_usd": event.cost_usd,
            "usage": _reported_tokens(event.usage),
        }
        provenance = event.usage
    else:
        return
    for flag in ("input_tokens_estimated", "output_tokens_estimated", "usage_estimated", "cost_from_table"):
        if provenance.get(flag) is True:
            record[flag] = True
    out.write(json.dumps(record) + "\n")
    out.flush()


class _UsageEventBus(EventBus):
    """Export new parent-session accounting once, even during engine close."""

    def __init__(self, session_id: str, out: TextIO) -> None:
        super().__init__()
        self._usage_session_id = session_id
        self._usage_out = out
        self.write_error: OSError | None = None

    async def publish(self, event: Event) -> Event:
        published = await super().publish(event)
        if published.session_id == self._usage_session_id and self.write_error is None:
            try:
                _write_usage_event(self._usage_out, published)
            except OSError as exc:
                # Surface export failure to the CLI without disrupting the
                # turn or preventing durable persistence of this event.
                self.write_error = exc
        return published


async def run_once(
    config: HarnessConfig,
    store,
    prompt: str,
    *,
    provider: Any | None = None,
    out=None,
    on_permission=auto_deny,
    session_id: str | None = None,
    usage_out: TextIO | None = None,
    effort: str | None = None,
) -> int:
    """Run a single turn and stream it to ``out``. Returns a process exit code.

    ``provider`` injects a ProviderClient (offline test hook); when omitted the
    engine is built from ``config`` (real provider). ``session_id`` resumes an
    existing session instead of creating a fresh one. ``usage_out`` receives
    normalized engine accounting separately from the console transcript, through
    engine close. Some provider normalizers fill missing counters with zeros.
    ``effort`` sets the engine's reasoning effort (each provider maps it, as
    for the app's effort setting); None leaves the model's default.
    """
    out = out or sys.stdout
    meta = await open_session(store, session_id, cwd=config.cwd)
    usage_bus = _UsageEventBus(meta.session_id, usage_out) if usage_out is not None else None
    # Off a terminal nobody can answer a question: AskUser is answered in the
    # same turn instead of posted (a posted question would wait forever).
    ask = tty_question_responder()
    engine = make_engine(
        config, store, provider=provider, bus=usage_bus,
        session_id=meta.session_id, permission_responder=on_permission,
        attended=ask is not None,
    )
    if effort is not None:
        engine.effort = effort
    host = host_of(engine)
    sigints = 0

    def on_sigint() -> None:
        # Ctrl-C ends the turn through the engine (the session stays intact
        # and is flushed below), releases a stdin prompt the turn may be
        # parked on, and makes the run exit 130.
        nonlocal sigints
        sigints += 1
        if sigints == 1:
            out.write("\n[interrupting]\n")
            out.flush()
        request_interrupt(engine)
        abandon_stdin_read()

    try:
        # Background work (Task/Monitor) parks the session instead of ending
        # it; the one-shot run keeps streaming through park and wake until
        # nothing is in flight, so it never exits with workers running.
        with sigint_scope(on_sigint):
            stop = await stream_turn(
                engine, meta.session_id, prompt, out=out, on_permission=on_permission,
                on_question=ask or auto_answer,
                wait_background=True,
            )
    finally:
        if host is not None:
            await host.aclose()
        await _close_and_flush_learning(engine, meta.session_id, out)
    if usage_bus is not None and usage_bus.write_error is not None:
        raise usage_bus.write_error
    if sigints:
        return SIGINT_EXIT_CODE
    return 0 if stop != "error" else 1


async def _close_and_flush_learning(engine, session_id: str, out) -> None:
    """Close the engine, then render learning that landed during close.

    Session close drains the continual synthesizer — a final pass can run
    AFTER the turn's event stream ended, so its ``ContinualUpdate`` reaches
    the bus with nobody consuming. Learning that lands invisibly might as
    well not have happened; print those late events here. Everything
    published before close was already rendered by the stream loop.
    """
    from fluid.events.model import ContinualUpdate

    before = engine.bus.last_seq(session_id)
    await engine.aclose()
    for event in engine.bus.log(session_id):
        if event.seq > before and isinstance(event, ContinualUpdate):
            out.write(f"\n  {render_continual_update(event)}\n")
            out.flush()


class SessionNotFound(LookupError):
    """``--resume`` named a session the store does not have."""


async def open_session(store, session_id: str | None, *, cwd: str | None = None):
    """The session meta to run against: the existing one, or a fresh one.

    The engine is always handed the session id of a session the store already
    holds, so ``NativeLoop._ensure_session`` finds it through ``get_session``
    and its first turn runs the rehydration path (deferred catalog, compaction
    events, background tasks) instead of starting from an empty tree. That also
    means the engine never mints the session, so ``cwd`` has to be recorded
    here or the session ends up with no project for recall to scope on.
    """
    if session_id is None:
        return await store.create_session(cwd=cwd)
    meta = await store.get_session(session_id)
    if meta is None:
        raise SessionNotFound(session_id)
    # Refuse a session another process has open before the first turn, not
    # halfway through it. Stores without locking just skip this.
    lock = getattr(store, "lock_session", None)
    if lock is not None:
        lock(meta.session_id)
    return meta


async def chat_session(
    config: HarnessConfig,
    store,
    *,
    use_tui: bool = False,
    session_id: str | None = None,
) -> int:
    meta = await open_session(store, session_id, cwd=config.cwd)
    engine = make_engine(config, store, session_id=meta.session_id)
    try:
        if use_tui:
            from fluid.cli.tui import run_tui

            return await run_tui(engine, meta.session_id)
        verb = "resumed" if session_id else "session"
        print(f"fluid chat — {verb} {meta.session_id} (/help, /exit)", file=sys.stderr)
        return await Repl(engine, meta.session_id).run()
    finally:
        host = host_of(engine)
        if host is not None:
            await host.aclose()
        await _close_and_flush_learning(engine, meta.session_id, sys.stderr)


# ─── argparse wiring ─────────────────────────────────────────────────────────


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cwd", default=None, help="working directory for config/instruction discovery")
    p.add_argument("--provider", default=None, help="provider name from config")
    p.add_argument("--model", default=None, help="override the default model")
    p.add_argument("--store", default=None, help="JSONL session store directory")
    p.add_argument("--code-mode", action="store_true", dest="code_mode", help="enable code-mode")
    p.add_argument("--continual", action="store_true",
                   help="enable the continual harness (implies --code-mode): journal cells "
                        "and auto-synthesize reusable skills")
    p.add_argument("--skills-dir", default=None, dest="skills_dir",
                   help="persistent skills root (default ~/.fluid/skills)")
    p.add_argument("--approval-policy", default=None,
                   choices=["never_ask", "on_write", "always_ask"])
    p.add_argument("--trust-project", action="store_true", dest="trust_project",
                   help="load this project's own config, hooks, MCP servers and other "
                        "files for this run without saving the answer (see `fluid trust`)")
    p.add_argument("--resume", default=None, metavar="SESSION_ID",
                   help="pick up an existing session from the store")
    p.add_argument("--continue", action="store_true", dest="continue_last",
                   help="pick up the most recently active session in the store")


def _version() -> str:
    try:
        return _dist_version("fluid")
    except PackageNotFoundError:
        return "0.1.0"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fluid", description="fluid agent harness CLI")
    parser.add_argument("--version", action="version", version=f"fluid {_version()}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_chat = sub.add_parser("chat", help="interactive REPL")
    _add_common(p_chat)
    p_chat.add_argument("--tui", action="store_true", help="use the Textual TUI")

    p_run = sub.add_parser("run", help="one-shot: run a single prompt and exit")
    _add_common(p_run)
    p_run.add_argument(
        "--usage-jsonl", type=Path, metavar="PATH",
        help="write usage and turn status as JSON lines to PATH (replaces existing file)",
    )
    p_run.add_argument(
        "--effort", default=None, choices=EFFORT_CHOICES,
        help="reasoning effort for the model (default: the model's own); Claude "
             "models take low to max, lowered to the nearest level the model accepts",
    )
    p_run.add_argument("prompt", help="the prompt to run")

    p_sessions = sub.add_parser("sessions", help="list persisted sessions")
    p_sessions.add_argument("--store", default=None, help="JSONL session store directory")
    p_sessions.add_argument("--limit", type=int, default=None, help="show only the newest N sessions")

    p_config = sub.add_parser("config", help="print the resolved config")
    _add_common(p_config)

    p_trust = sub.add_parser(
        "trust",
        help="let a project's own files (config, hooks, MCP servers, ...) configure fluid",
    )
    p_trust.add_argument("--cwd", default=None,
                         help="a folder in the project (default: the current one)")
    trust_action = p_trust.add_mutually_exclusive_group()
    trust_action.add_argument("--remove", action="store_true",
                              help="stop trusting the project")
    trust_action.add_argument("--list", action="store_true", dest="list_trusted",
                              help="print every trusted project")

    p_login = sub.add_parser(
        "login", help="sign in to a subscription by device code (see the chatgpt provider)",
    )
    p_login.add_argument("service", choices=["chatgpt"], help="what to sign in to")
    p_login.add_argument(
        "--token-file", type=Path, default=None, metavar="PATH",
        help="where to save the login (default ~/.config/fluid/codex_auth.json; "
             "set the provider's token_file to the same path)",
    )

    p_import = sub.add_parser(
        "import-settings",
        aliases=["import-claude", "import-codex"],
        help="preview or apply a non-destructive Claude/Codex-to-Fluid import",
    )
    p_import.add_argument(
        "--source",
        action="append",
        choices=["claude", "codex"],
        dest="sources",
        help="provider source to inspect; repeat to select both (default: both)",
    )
    p_import.add_argument(
        "--source-home",
        default=None,
        help="home containing provider settings (default: current home)",
    )
    p_import.add_argument(
        "--destination-home",
        default=None,
        help="home receiving .fluid content (default: current home)",
    )
    p_import.add_argument(
        "--select",
        action="append",
        dest="selected_ids",
        help="apply only this preview item ID; repeat to select multiple items",
    )
    p_import.add_argument("--apply", action="store_true", help="copy selected ready items; never overwrite")

    return parser


def _cmd_sessions(args: argparse.Namespace) -> int:
    print(format_sessions(list_sessions(args.store, limit=args.limit)))
    return 0


def _resume_target(args: argparse.Namespace, store_dir) -> str | None:
    """The session id ``--resume``/``--continue`` asks for, or None for a new one."""
    if getattr(args, "resume", None):
        return args.resume
    if getattr(args, "continue_last", False):
        latest = latest_session_id(store_dir)
        if latest is None:
            raise SessionNotFound("(no sessions to continue)")
        return latest
    return None


def _redacted_config(value: Any, key: str = "") -> Any:
    """``value`` (a config dict) safe to print: every ``headers`` and ``env``
    value is masked (they hold credentials expanded from the environment), so
    is any field named like a credential (fluid.context.screening.
    is_credential_name) and the value of a credential-named flag in ``args``
    (``--api-key VALUE``, ``--api-key=VALUE``), and the recognised credential
    shapes are cut from all other strings (a password in a URL, a token in a
    command line). Keys and structure are kept; the config itself is not
    touched."""
    if isinstance(value, dict):
        if key in ("headers", "env"):
            return {k: REDACTED for k in value}
        return {k: _redacted_config(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if key == "args":
            value = redact_argv(value)
        return [_redacted_config(v, key) for v in value]
    if isinstance(value, str):
        return REDACTED if value and is_credential_name(key) else redact_text(value)
    return value


def _cmd_config(args: argparse.Namespace) -> int:
    config = _resolve_config(args)
    print(json.dumps(_redacted_config(config.to_dict()), indent=2, default=str))
    return 0


def _cmd_trust(args: argparse.Namespace) -> int:
    from fluid.config.trust import (
        project_root,
        trust_file,
        trust_project,
        trusted_projects,
        untrust_project,
    )

    if args.list_trusted:
        for folder in trusted_projects():
            print(folder)
        return 0
    root = project_root(args.cwd)
    if root is None:
        print("fluid: this is the home folder: its files are your user settings "
              "and need no trust.", file=sys.stderr)
        return 1
    try:
        if args.remove:
            untrust_project(args.cwd)
            print(f"No longer trusted: {root}")
        else:
            trust_project(root=root)
            print(f"Trusted: {root}\nfluid now loads this project's own config, hooks, "
                  "MCP servers and other files.")
    except OSError as exc:
        print(f"fluid: could not write {trust_file()}: {exc}", file=sys.stderr)
        return 1
    return 0


async def _device_login(token_file: Path | None, out: TextIO = sys.stdout) -> int:
    """ChatGPT device-code sign-in; saves the bundle (0600) and prints only
    the code to enter and the file it wrote, never a token."""
    import time

    from fluid.providers.openai_responses.codex_oauth import (
        CodexAuthError,
        CodexAuthPending,
        StoredBundle,
        poll_device_code,
        save_bundle,
        start_device_code,
    )

    try:
        start = await start_device_code()
    except CodexAuthError as exc:
        print(f"fluid: sign-in failed: {exc.code}", file=sys.stderr)
        return 1
    print(f"Open {start.verification_uri} and enter the code {start.user_code} "
          f"(expires in {max(start.expires_in // 60, 1)} min).", file=out, flush=True)
    deadline = time.monotonic() + start.expires_in
    interval = max(start.interval, 3)
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        try:
            bundle = await poll_device_code(
                start.device_code, start.code_verifier, start.user_code)
        except CodexAuthPending as pending:
            if pending.slow_down:
                interval += 5
            continue
        except CodexAuthError as exc:
            print(f"fluid: sign-in failed: {exc.code}", file=sys.stderr)
            return 1
        saved = save_bundle(StoredBundle.from_bundle(bundle), token_file)
        print(f"Signed in. Saved to {saved}", file=out)
        return 0
    print("fluid: the code expired before it was approved", file=sys.stderr)
    return 1


def _cmd_import_settings(args: argparse.Namespace) -> int:
    from fluid.context.settings_import import (
        apply_settings_import,
        preview_settings_import,
    )

    command_defaults = {
        "import-claude": ("claude",),
        "import-codex": ("codex",),
    }
    sources = tuple(args.sources or command_defaults.get(args.command, ("codex", "claude")))
    preview = preview_settings_import(
        sources=sources,
        source_home=args.source_home,
        destination_home=args.destination_home,
    )
    result = (
        apply_settings_import(preview, selected_ids=args.selected_ids)
        if args.apply
        else preview
    )
    print(json.dumps(result.to_dict(), indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; model output is Unicode.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
    args = build_parser().parse_args(argv)
    if args.command == "sessions":
        return _cmd_sessions(args)
    if args.command == "config":
        return _cmd_config(args)
    if args.command == "trust":
        return _cmd_trust(args)
    if args.command == "login":
        return asyncio.run(_device_login(args.token_file))
    if args.command in {"import-settings", "import-claude", "import-codex"}:
        return _cmd_import_settings(args)

    config = _resolve_config(args, ask=True)
    store_dir = getattr(args, "store", None)
    store = make_store(store_dir)
    try:
        session_id = _resume_target(args, store_dir)
        if args.command == "run":
            with (args.usage_jsonl.open("w", encoding="utf-8")
                  if args.usage_jsonl is not None else nullcontext()) as usage_out:
                return asyncio.run(run_once(
                    config, store, args.prompt, session_id=session_id,
                    on_permission=tty_permission_responder(), usage_out=usage_out,
                    effort=args.effort,
                ))
        if args.command == "chat":
            return asyncio.run(
                chat_session(config, store, use_tui=args.tui, session_id=session_id)
            )
    except SessionNotFound as exc:
        print(f"fluid: no such session: {exc}", file=sys.stderr)
        return 2
    except SessionLocked as exc:
        print(f"fluid: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        # Ctrl-C outside the REPL's own handler (engine construction, MCP
        # connect, shutdown): no traceback, the conventional exit code.
        print(file=sys.stderr)
        return SIGINT_EXIT_CODE
    return 2  # unreachable: subparsers are required


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
