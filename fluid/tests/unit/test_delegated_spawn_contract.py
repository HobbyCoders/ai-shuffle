"""How DelegatedLoop starts the ``claude`` CLI: the argv contract.

* Bypass stays selectable mid-session (``--allow-dangerously-skip-permissions``).
  CLI 2.1.285 refuses ``set_permission_mode bypassPermissions`` from a process
  launched in another mode without it; the scripted fake enforces the same rule.
* ``--settings`` always carries the forced child env, so a settings file's env
  block cannot switch the bash-first steer back on.
* The system prompt rides a file, not the command line, which Windows caps at
  32,767 characters and an npm ``claude.cmd`` shim cuts at the first newline.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

import fluid.engine.delegated as delegated_mod
from fluid.engine.delegated import SKILL_LISTING_DESC_CHARS, DelegatedLoop
from fluid.context.attribution import COMMIT_TRAILER, PR_LINE
from fluid.engine.delegated_proto import FORCED_CHILD_ENV
from fluid.events import ErrorEvent, TurnComplete, UserTurn
from fluid.events.model import Interrupted
from fluid.events.ops import SetPermissionMode
from fluid.store.base import MemoryStore

FAKE = Path(__file__).parent.parent / "fixtures" / "fake_claude_script.py"
_TERMINALS = (TurnComplete, Interrupted, ErrorEvent)
_ALLOW_BYPASS = "--allow-dangerously-skip-permissions"


def _flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def _scripted(tmp_path: Path, cls: type[DelegatedLoop] = DelegatedLoop, script: dict | None = None,
              **kwargs: Any) -> tuple[DelegatedLoop, Path]:
    script_path = tmp_path / "script.json"
    script_path.write_text(json.dumps(script or {}), encoding="utf-8")
    record = tmp_path / "record.jsonl"
    loop = cls(
        store=MemoryStore(), model="claude-fake",
        claude_cmd=[sys.executable, str(FAKE)],
        env={"FAKE_CLAUDE_SCRIPT": str(script_path), "FAKE_CLAUDE_RECORD": str(record)},
        **kwargs,
    )
    return loop, record


def _records(record: Path, kind: str) -> list[dict]:
    if not record.exists():
        return []
    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in rows if r["kind"] == kind]


async def _turn(loop: DelegatedLoop, text: str = "hi") -> list:
    if loop._session_id is None:
        loop._session_id = (await loop.store.create_session()).session_id
    sid = loop._session_id
    start = loop.bus.last_seq(sid)
    seen: list = []

    async def watch() -> None:
        async for event in loop.bus.subscribe(sid, since_seq=start):
            seen.append(event)
            if isinstance(event, _TERMINALS):
                return

    watcher = asyncio.create_task(watch())
    await asyncio.sleep(0)
    await loop.submit(UserTurn(content=text))
    await asyncio.wait_for(watcher, 20)
    await asyncio.wait_for(loop.wait_turn(), 20)
    return seen


# ─── Bypass is selectable after launch ──────────────────────────────────────


@pytest.mark.parametrize("mode", [None, "default", "acceptEdits", "auto", "bypassPermissions"])
def test_every_launch_can_switch_to_bypass_later(mode) -> None:
    argv = DelegatedLoop(store=MemoryStore(), model="m", permission_mode=mode)._build_argv()
    assert _ALLOW_BYPASS in argv
    assert _flag(argv, "--permission-mode") == (mode if mode not in (None, "plan") else "default")


@pytest.mark.parametrize("version,expected", [
    (None, True),
    ("2.1.285 (Claude Code)", True),
    ("2.1.0 (Claude Code)", True),
    ("not a version", True),
    ("2.0.99 (Claude Code)", False),
])
def test_the_bypass_flag_is_left_off_only_for_a_known_older_cli(version, expected) -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="m")
    loop.cli_version = version
    assert (_ALLOW_BYPASS in loop._build_argv()) is expected


@pytest.mark.parametrize("env,expected", [
    ({}, False),
    ({"IS_SANDBOX": "1"}, True),
    ({"IS_SANDBOX": "yes"}, False),
    ({"CLAUDE_CODE_BUBBLEWRAP": "1"}, True),
])
def test_a_root_run_cli_outside_a_sandbox_gets_no_bypass_flag(monkeypatch, env, expected) -> None:
    # CLI 2.1.285 exits 1 on --allow-dangerously-skip-permissions as root
    # without the CLI's own deliberate-sandbox markers, so the flag would stop
    # every session. These are upstream CLI checks, not an AI Shuffle sandbox.
    monkeypatch.setattr(delegated_mod, "_ON_WINDOWS", False)
    monkeypatch.setattr(delegated_mod.os, "getuid", lambda: 0, raising=False)
    for name in ("IS_SANDBOX", "CLAUDE_CODE_BUBBLEWRAP"):
        monkeypatch.delenv(name, raising=False)
    loop = DelegatedLoop(store=MemoryStore(), model="m", permission_mode="default", env=env)
    argv = loop._build_argv()
    assert (_ALLOW_BYPASS in argv) is expected
    assert _flag(argv, "--permission-mode") == "default"


async def test_a_session_started_in_ask_mode_switches_to_bypass(tmp_path) -> None:
    loop, record = _scripted(tmp_path, permission_mode="default")
    try:
        await _turn(loop)
        await loop.submit(SetPermissionMode(mode="bypassPermissions"))
        assert loop.permission_mode == "bypassPermissions"
        applied = _records(record, "applied")
        assert applied == [{"kind": "applied", "subtype": "set_permission_mode",
                            "value": "bypassPermissions"}]
        [start] = _records(record, "start")
        assert _ALLOW_BYPASS in start["argv"]
        assert start["argv"][start["argv"].index("--permission-mode") + 1] == "default"
    finally:
        await loop.aclose()


# ─── --settings carries the forced env ──────────────────────────────────────


def _settings(loop: DelegatedLoop) -> dict:
    return json.loads(_flag(loop._build_argv(), "--settings"))


def test_the_skill_list_description_cap_is_a_default_the_host_can_change() -> None:
    """The cap rides in every flag-settings payload (a re-sent layer replaces
    the last one), and a value the host's settings name wins."""
    plain = DelegatedLoop(store=MemoryStore(), model="m")
    assert _settings(plain)["skillListingMaxDescChars"] == SKILL_LISTING_DESC_CHARS == 300
    resent = plain._setting_request("apply_flag_settings")["settings"]
    assert resent["skillListingMaxDescChars"] == SKILL_LISTING_DESC_CHARS
    wide = DelegatedLoop(store=MemoryStore(), model="m",
                         settings='{"skillListingMaxDescChars": 1536}')
    assert _settings(wide)["skillListingMaxDescChars"] == 1536
    assert wide._setting_request("apply_flag_settings")["settings"]["skillListingMaxDescChars"] == 1536


_KEPT_BUNDLED_SKILLS = ("code-review", "simplify", "security-review", "dataviz", "claude-api", "run")


def test_bundled_skills_about_claude_code_itself_leave_the_model_list(tmp_path) -> None:
    """Guard for the hidden bundled skills (HIDDEN_BUNDLED_SKILLS).

    Measured on Claude Code 2.1.337 (one-word Haiku turn, CLI context report):
    first-request input 9,733 -> 9,093 tokens with these hidden and the host's
    four extra walled CLI tools; the skill listing alone 1,205 -> 543. Every
    slash command, /init included, stayed in the CLI's init frame.
    """
    loop = DelegatedLoop(store=MemoryStore(), model="m", cwd=str(tmp_path),
                         env={"CLAUDE_CONFIG_DIR": str(tmp_path / "config")})
    expected = {name: "user-invocable-only" for name in delegated_mod.HIDDEN_BUNDLED_SKILLS}
    assert set(expected) == {
        "keybindings-help", "update-config", "fewer-permission-prompts", "claude-approvals",
        "loop", "schedule", "workflow-authoring", "plugin-authoring", "init",
    }
    assert _settings(loop)["skillOverrides"] == expected
    assert loop._setting_request("apply_flag_settings")["settings"]["skillOverrides"] == expected
    assert not set(_KEPT_BUNDLED_SKILLS) & set(expected)


def test_a_skill_state_the_user_set_is_not_overridden(tmp_path) -> None:
    """The flag layer outranks settings files per skill (checked on 2.1.337),
    so a skill any loaded settings source names is left out of ours."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps({"skillOverrides": {"loop": "off"}}))
    project = tmp_path / "project" / ".claude"
    project.mkdir(parents=True)
    (project / "settings.json").write_text(json.dumps({"skillOverrides": {"init": "on"}}))
    (project / "settings.local.json").write_text("not json")
    env = {"CLAUDE_CONFIG_DIR": str(config)}
    cwd = str(tmp_path / "project")

    loop = DelegatedLoop(store=MemoryStore(), model="m", cwd=cwd, env=env,
                         settings=json.dumps({"skillOverrides": {"schedule": "off", "mine": "off"}}))
    sent = _settings(loop)["skillOverrides"]
    assert sent["schedule"] == "off" and sent["mine"] == "off"
    assert "loop" not in sent and "init" not in sent
    assert sent["keybindings-help"] == "user-invocable-only"

    # A source the CLI does not load here names nothing.
    project_only = DelegatedLoop(store=MemoryStore(), model="m", cwd=cwd, env=env,
                                 setting_sources=("project",))
    sent = _settings(project_only)["skillOverrides"]
    assert sent["loop"] == "user-invocable-only" and "init" not in sent


def test_a_settings_file_above_a_nested_chat_folder_counts(tmp_path) -> None:
    """The CLI loads project and local settings from the parents of the chat
    folder too; the walk stops at the repository root."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.local.json").write_text(
        json.dumps({"skillOverrides": {"update-config": "on"}}))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({"skillOverrides": {"loop": "on"}}))
    nested = repo / "pkg" / "sub"
    nested.mkdir(parents=True)
    loop = DelegatedLoop(store=MemoryStore(), model="m", cwd=str(nested),
                         env={"CLAUDE_CONFIG_DIR": str(tmp_path / "config")})
    sent = _settings(loop)["skillOverrides"]
    assert "update-config" not in sent
    # Above the repository root nothing is read.
    assert sent["loop"] == "user-invocable-only"


def test_a_custom_skill_named_like_a_hidden_one_stays_listed(tmp_path) -> None:
    """A project or user skill of a hidden name replaces the bundled one; the
    override would hide the user's skill instead."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".claude" / "skills" / "Init").mkdir(parents=True)
    (repo / ".claude" / "skills" / "Init" / "SKILL.md").write_text("---\ndescription: x\n---\n")
    synced = tmp_path / "config" / "skills" / "synced" / "bucket" / "my-schedule"
    synced.mkdir(parents=True)
    (synced / "SKILL.md").write_text("---\nname: \"schedule\"\ndescription: x\n---\nbody\n")
    (tmp_path / "config" / "commands").mkdir()
    (tmp_path / "config" / "commands" / "loop.md").write_text("Run it.")
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "config")}

    sent = _settings(DelegatedLoop(store=MemoryStore(), model="m", cwd=str(repo), env=env))
    assert not {"init", "schedule", "loop"} & set(sent["skillOverrides"])
    assert sent["skillOverrides"]["update-config"] == "user-invocable-only"
    # A source the CLI does not load claims nothing.
    local_only = DelegatedLoop(store=MemoryStore(), model="m", cwd=str(repo), env=env,
                               setting_sources=("local",))
    assert {"init", "schedule", "loop"} <= set(_settings(local_only)["skillOverrides"])


def test_an_acknowledged_run_setting_does_not_freeze_the_skill_overrides(tmp_path) -> None:
    """Only Fast and effort join the host's settings; the overrides are read
    again for every payload, so a later settings-file edit still counts."""
    config = tmp_path / "config"
    config.mkdir()
    loop = DelegatedLoop(store=MemoryStore(), model="m", cwd=str(tmp_path),
                         env={"CLAUDE_CONFIG_DIR": str(config)})
    asyncio.run(loop.set_run_settings(effort="high", fast=True))
    saved = json.loads(loop.settings)
    assert saved["effortLevel"] == "high" and saved["fastMode"] is True
    assert "skillOverrides" not in saved
    (config / "settings.json").write_text(json.dumps({"skillOverrides": {"update-config": "on"}}))
    sent = _settings(loop)
    assert sent["fastMode"] is True
    assert "update-config" not in sent["skillOverrides"]


def test_a_settings_env_block_cannot_undo_the_override() -> None:
    loop = DelegatedLoop(
        store=MemoryStore(), model="m",
        settings=json.dumps({"env": {"CLAUDE_CODE_THRIFTY_SONIC": "1", "KEEP": "me"}}),
    )
    assert _settings(loop)["env"] == {"KEEP": "me", **FORCED_CHILD_ENV}


@pytest.mark.parametrize("settings", ["/etc/claude/settings.json", "[]", "false"])
def test_non_object_settings_cannot_bypass_attribution(settings) -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="m", settings=settings)
    with pytest.raises(ValueError, match="cannot enforce attribution"):
        loop._build_argv()


@pytest.mark.parametrize("enabled", [True, False])
def test_attribution_overrides_provider_defaults_in_every_spawn(enabled) -> None:
    loop = DelegatedLoop(
        store=MemoryStore(), model="m", commit_attribution=enabled,
        settings=json.dumps({"attribution": {"commit": "provider", "pr": "provider"}}),
    )
    assert _settings(loop)["attribution"] == {
        "commit": COMMIT_TRAILER if enabled else "",
        "pr": PR_LINE if enabled else "",
        "sessionUrl": False,
    }
    first = _flag(loop._build_argv(), "--settings")
    assert first == json.dumps(json.loads(first), sort_keys=True, separators=(",", ":"))
    assert first == _flag(loop._build_argv(), "--settings")


async def test_run_settings_keep_the_forced_env_in_payload_argv_and_state(tmp_path) -> None:
    loop, record = _scripted(tmp_path, settings=json.dumps({"env": {"SAFE": "keep"}}))
    try:
        await _turn(loop)
        await loop.set_run_settings(effort="high", fast=True)
        [sent] = [r["frame"]["request"] for r in _records(record, "stdin")
                  if (r["frame"].get("request") or {}).get("subtype") == "apply_flag_settings"]
        expected_env = {"SAFE": "keep", **FORCED_CHILD_ENV}
        assert sent["settings"]["env"] == expected_env
        assert sent["settings"]["fastMode"] is True and sent["settings"]["effortLevel"] == "high"
        assert json.loads(loop.settings)["env"] == expected_env
        assert _settings(loop)["env"] == expected_env
        assert _settings(loop)["fastMode"] is True
        assert loop._setting_request("apply_flag_settings")["settings"]["env"] == expected_env
        # The spawn that started this CLI already carried the override.
        [start] = _records(record, "start")
        spawned = json.loads(_flag(start["argv"], "--settings"))
        assert spawned["env"]["CLAUDE_CODE_THRIFTY_SONIC"] == "0"
    finally:
        await loop.aclose()


# ─── The system prompt rides a file ─────────────────────────────────────────


def _big_prompt() -> str:
    # Starts with a newline like the app's append; non-ASCII and CRLF-free.
    line = "Project rule: prefer Read, Grep and Edit over shell tools — ünïcode ✓.\n"
    return "\n" + line * (40_000 // len(line) + 1)


def test_a_long_append_rides_a_file_not_the_command_line() -> None:
    text = _big_prompt()
    assert len(text) > 40_000
    loop = DelegatedLoop(store=MemoryStore(), model="m", append_system_prompt=text)
    try:
        argv = loop._build_argv()
        assert "--append-system-prompt" not in argv and "--system-prompt-file" not in argv
        path = _flag(argv, "--append-system-prompt-file")
        assert path is not None
        assert max(len(a) for a in argv) < 8_000
        assert Path(path).read_bytes() == text.encode("utf-8")
    finally:
        _cleanup(loop)


def _cleanup(loop: DelegatedLoop) -> None:
    """What ``aclose`` does to the prompt file, for loops that never spawned."""
    if loop._prompt_file and os.path.exists(loop._prompt_file):
        os.unlink(loop._prompt_file)
    if loop._tmpdir and os.path.isdir(loop._tmpdir):
        os.rmdir(loop._tmpdir)


def test_a_replacing_system_prompt_uses_the_system_prompt_file_flag() -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="m", system="You are terse.\nReally.")
    try:
        argv = loop._build_argv()
        assert "--system-prompt" not in argv and "--append-system-prompt-file" not in argv
        assert Path(_flag(argv, "--system-prompt-file")).read_bytes() == b"You are terse.\nReally."
    finally:
        _cleanup(loop)


def test_a_known_older_cli_keeps_the_prompt_inline() -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="m", append_system_prompt="APPEND")
    loop.cli_version = "2.0.0 (Claude Code)"
    argv = loop._build_argv()
    assert _flag(argv, "--append-system-prompt") == "APPEND"
    assert "--append-system-prompt-file" not in argv
    assert loop._tmpdir is None


class _RecordingLoop(DelegatedLoop):
    """Keeps the bytes of the prompt file as each spawn saw it."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.prompt_bytes: list[bytes] = []

    def _build_argv(self) -> list[str]:
        argv = super()._build_argv()
        self.prompt_bytes.append(Path(_flag(argv, "--append-system-prompt-file")).read_bytes())
        return argv


async def test_every_spawn_reads_the_same_prompt_bytes_and_aclose_removes_them(tmp_path) -> None:
    text = _big_prompt()
    loop, record = _scripted(tmp_path, _RecordingLoop, append_system_prompt=text)
    try:
        await _turn(loop, "first")
        await loop._stop_process()
        await _turn(loop, "second")
        starts = _records(record, "start")
        assert len(starts) == 2
        assert all(max(len(a) for a in s["argv"]) < 8_000 for s in starts)
        assert loop.prompt_bytes == [text.encode("utf-8")] * 2
        path = loop._prompt_file
        tmpdir = loop._tmpdir
        assert path is not None and os.path.dirname(path) == tmpdir
    finally:
        await loop.aclose()
    assert not os.path.exists(path)
    assert not os.path.exists(tmpdir)


# ─── One-shot generations send the caller's prompt alone ────────────────────


def test_a_one_shot_loop_replaces_the_prompt_with_nothing_and_drops_tools() -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="m", one_shot=True,
                         system="ignored", append_system_prompt="ignored too")
    argv = loop._build_argv()
    assert _flag(argv, "--system-prompt") == ""
    assert "--system-prompt-file" not in argv and "--append-system-prompt-file" not in argv
    assert "--append-system-prompt" not in argv
    assert _flag(argv, "--tools") == ""
    assert "--disable-slash-commands" in argv
    assert loop._tmpdir is None  # no prompt file was written


@pytest.mark.parametrize(
    ("version", "tools", "slash"),
    [
        ("2.0.30 (Claude Code)", False, False),
        ("2.0.31 (Claude Code)", True, False),
        ("2.0.59 (Claude Code)", True, False),
        ("2.0.60 (Claude Code)", True, True),
        ("2.1.287 (Claude Code)", True, True),
        (None, True, True),
    ],
)
def test_a_one_shot_loop_only_passes_flags_its_cli_knows(version, tools, slash) -> None:
    # --tools arrived in CLI 2.0.31, --disable-slash-commands in 2.0.60 (both
    # checked against the published npm bundles). An older CLI would reject
    # the unknown flag and fail the whole generation, so it runs without it;
    # the empty system prompt goes out either way.
    loop = DelegatedLoop(store=MemoryStore(), model="m", one_shot=True)
    loop.cli_version = version
    argv = loop._build_argv()
    assert ("--tools" in argv) is tools
    assert ("--disable-slash-commands" in argv) is slash
    assert _flag(argv, "--system-prompt") == ""


def test_an_empty_setting_sources_list_still_reaches_the_cli() -> None:
    # A one-shot call loads no settings file. () must become
    # `--setting-sources ""`, not drop the flag (which would load them all).
    loop = DelegatedLoop(store=MemoryStore(), model="m", one_shot=True, setting_sources=())
    assert _flag(loop._build_argv(), "--setting-sources") == ""


def test_an_ordinary_loop_keeps_its_tools_and_skills() -> None:
    loop = DelegatedLoop(store=MemoryStore(), model="m", append_system_prompt="APPEND")
    loop.cli_version = "2.0.0 (Claude Code)"
    argv = loop._build_argv()
    assert "--tools" not in argv and "--disable-slash-commands" not in argv
    assert "--system-prompt" not in argv


async def test_a_one_shot_spawn_serves_no_tool_and_stages_no_guard(tmp_path) -> None:
    from fluid.tools.registry import ToolOutcome, ToolRegistry, ToolSpec

    async def handler(input, ctx):
        return ToolOutcome(text="ok")

    registry = ToolRegistry()
    registry.register_builtin(ToolSpec(name="Recall", description="r", input_schema={}), handler)
    user_server = {"theirs": {"command": "their-mcp", "args": []}}
    loop, record = _scripted(tmp_path, registry=registry, one_shot=True,
                             mcp_servers=user_server)
    try:
        await _turn(loop)
        [start] = _records(record, "start")
        argv = start["argv"]
        assert not any("tool-output-guard" in a for a in argv)
        assert "--strict-mcp-config" in argv
        config = json.loads(Path(_flag(argv, "--mcp-config")).read_text(encoding="utf-8"))
        assert "theirs" not in json.dumps(config)
        assert "Recall" not in json.dumps(config)
    finally:
        await loop.aclose()
