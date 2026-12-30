"""AI Shuffle's editable chat instructions (stored as ``security_instructions``).

The default text tells agents what the chat renders and how to link files so
the file API serves them; these tests pin the rules that keep links working.
"""
from unittest.mock import AsyncMock, patch

import pytest

from app.api import settings as settings_api
from app.core.environment import DEFAULT_SECURITY_INSTRUCTIONS, get_security_instructions, without_show_page


SECTIONS = (
    "## Chat display",
    "### What renders",
    "### Generated media",
    "### Files on disk",
    "### HTML previews",
)


@pytest.mark.parametrize("custom", [None, ""])
def test_default_chat_instructions_are_used_without_a_custom_value(custom):
    with patch("app.core.environment.database.get_system_setting", return_value=custom) as read:
        instructions = get_security_instructions()
    read.assert_called_once_with("security_instructions")
    assert instructions == DEFAULT_SECURITY_INSTRUCTIONS
    for heading in SECTIONS:
        assert instructions.count(heading) == 1, heading


@pytest.mark.parametrize("custom", [
    "Keep replies short and link generated files.",
    DEFAULT_SECURITY_INSTRUCTIONS,
    "### HTML previews\nUse my custom HTML guidance.",
])
def test_custom_chat_instructions_are_used_without_hidden_append(custom):
    with patch("app.core.environment.database.get_system_setting", return_value=custom):
        assert get_security_instructions() == custom


@pytest.mark.asyncio
async def test_settings_save_and_revert_control_the_model_instructions():
    # Exercise the same API used by the chat-instructions editor, including the
    # producing path (save), rather than seeding only the value the prompt reads.
    initial = await settings_api.get_security_instructions(token="test-admin")
    assert initial.current == initial.default == DEFAULT_SECURITY_INSTRUCTIONS
    assert not initial.is_customized

    custom = "Use only this custom chat guidance."
    await settings_api.update_security_instructions(
        settings_api.SecurityInstructionsUpdateRequest(instructions=custom),
        token="test-admin",
    )
    saved = await settings_api.get_security_instructions(token="test-admin")
    assert saved.current == get_security_instructions() == custom
    assert saved.is_customized
    assert saved.default == DEFAULT_SECURITY_INSTRUCTIONS

    await settings_api.revert_security_instructions(token="test-admin")
    reverted = await settings_api.get_security_instructions(token="test-admin")
    assert reverted.current == get_security_instructions() == initial.default
    assert not reverted.is_customized


def _html_previews(text):
    return text.split("### HTML previews", 1)[1]


def test_the_default_says_when_to_show_a_page_and_leaves_the_rest_to_the_tool():
    section = _html_previews(DEFAULT_SECURITY_INSTRUCTIONS)
    for rule in (
        "Answer numbers that show a trend, comparison, breakdown or progress with a chart",
        "Call ShowPage for each",
        "one or two numbers need no visual",
        "When asked for an .html file, write it and link it as above instead of calling ShowPage",
    ):
        assert rule in section, rule
    # The layout and theme rules have one home, the tool's description.
    assert "--chart-1" not in section and "sandboxed" not in section


def test_a_chat_without_show_page_is_told_to_link_a_file_instead():
    text = without_show_page(DEFAULT_SECURITY_INSTRUCTIONS, creates_files=True)
    section = _html_previews(text)
    assert "ShowPage" not in text
    assert "with a chart, not a Markdown table" in section and "link it as above" in section
    assert "--chart-1" in section
    assert _files_on_disk(text) == _files_on_disk(DEFAULT_SECURITY_INSTRUCTIONS)
    assert "state the answer and its key numbers" in section
    for creates_files in (True, False):
        assert without_show_page("My own rules.", creates_files=creates_files) == "My own rules."


def _files_on_disk(text):
    heading = "### Files on disk"
    return heading + text.split(heading, 1)[1].split("### HTML previews", 1)[0]


def _assert_disk_sharing_rules(text):
    section = _files_on_disk(text)
    for rule in (
        "`/api/files/by-path?path=URL_ENCODED_FULL_PATH`",
        "`![alt](URL)` for images, `[label](URL)` for links and inline video/audio",
        "Share only existing files in a served root the viewer can access",
        "the worker's workspace or a registered project/worktree",
        "Never share scratch/temp/cache paths",
        "Browser screenshots at `…/tool-results/mcp-browser-blob-*.jpg` are served",
        "Copy only the intended deliverable to a served root",
        "verify the copy is accessible and link the copy",
        "If access is unverified, say it's unavailable",
        "Never copy or share secrets or credentials",
        "Don't commit copies",
    ):
        assert rule in section, rule


# ---------------------------------------------------------------------------
# Who gets the chat instructions. They describe how the chat renders a reply;
# a Task/Swarm worker's reply goes to the agent that started it instead.
# ---------------------------------------------------------------------------

@pytest.fixture
def db():
    from app.core import provider_agent

    from tests.pg_shim import new_sqlite_connection, route_db_to

    conn = new_sqlite_connection()
    provider_agent.reset_worker_sessions()
    with route_db_to(conn):
        yield conn
    provider_agent.reset_worker_sessions()
    conn.close()


def _system_text(session_id, **config):
    import app.core.query_options as qo

    opts, _ = qo.build_options_from_profile(
        profile={"id": "t", "config": {"model": "opus", "tools_preset": "claude_code", **config}},
        session_id=session_id,
    )
    prompt = opts.system_prompt
    return prompt.get("append", "") if isinstance(prompt, dict) else str(prompt or "")


def _go_live(session_id, source):
    from app.db import runs as runs_db
    from app.db import turns as turns_db

    turn = turns_db.enqueue_turn(session_id, source, prompt="x")
    run = runs_db.claim_run(session_id, "runner-b", 60)
    turns_db.start_turn(turn["id"], run["id"], "runner-b")


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", ["native", "delegated", "antigravity"])
async def test_a_top_level_chat_gets_the_shipped_prompt(db, tmp_path, monkeypatch, leg):
    from app.core import antigravity
    from app.core.provider import harness_adapter as ha
    from app.core.query_options import WORKER_REPORT_INSTRUCTIONS
    from app.core.sdk_options import build_session_options
    from app.db import database, mobile_tool_identity
    from fluid.engine.acp.loop import AcpAgentSpec

    # An isolated checkout boundary keeps instruction discovery out of the
    # machine's installation and other projects. No external provider is run.
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    model = {"native": "gpt-5", "delegated": "opus", "antigravity": "gemini-3.1-pro"}[leg]
    kind = {"native": "openai_responses", "delegated": "delegated", "antigravity": ha._ANTIGRAVITY_KIND}[leg]
    monkeypatch.setattr(ha, "_decide_provider_kind", lambda _: kind)
    if leg == "native":
        monkeypatch.setattr(ha, "_build_provider_client", AsyncMock(return_value=(object(), None)))
    elif leg == "delegated":
        monkeypatch.setattr(ha, "_resolve_claude_cmd", lambda: ["unused-claude"])
    else:
        monkeypatch.setattr(database, "resolve_model_provider", lambda *_, **__: {"id": "test-acp"})
        monkeypatch.setattr(antigravity, "find_binary", lambda: "unused-agy")
        monkeypatch.setattr(antigravity, "build_spec", lambda *_, **__: AcpAgentSpec(argv=["unused-agy"]))
        monkeypatch.setattr(antigravity, "register_agent", lambda *_: None)

    mobile_tool_identity.init_schema()  # A separate migration, not in the shim's base schema.
    profile = database.create_profile("t", "Test agent", None, {
        "model": model, "tools_preset": "claude_code",
        "system_prompt": {"type": "preset", "preset": "claude_code"},
        "cwd": str(tmp_path),
    })
    database.create_session("human-1", profile["id"], derive_provider_from_profile=False)
    _go_live("human-1", "user")
    options, _ = build_session_options(profile=profile, session_id="human-1")
    if leg == "antigravity":
        options.aih_provider_id = "test-acp"
    adapter = ha.HarnessAdapter()
    await adapter.connect_with_sdk_options(options)
    try:
        engine = adapter._engine
        if leg == "native":
            assert engine.system_sections is not None  # Not the fallback string.
            text = engine.system
            # The tool's own rule for text-only readers is in the prompt, so it
            # holds for a call inside run_python whose result is never printed.
            assert text.count("state the answer and its key numbers") == 1
        elif leg == "delegated":
            # The compiled prompt replaces Claude Code's (--system-prompt).
            assert engine.append_system_prompt is None
            text = engine.system
        else:
            text = engine.system_append
        _assert_disk_sharing_rules(text)
        assert text.count(DEFAULT_SECURITY_INSTRUCTIONS.strip()) == 1
        assert WORKER_REPORT_INSTRUCTIONS not in text
    finally:
        await adapter.disconnect()


def test_a_worker_gets_the_report_note_instead(db):
    from app.core import provider_agent
    from app.core.query_options import WORKER_REPORT_INSTRUCTIONS

    provider_agent.register_worker_session("worker-1")
    text = _system_text("worker-1")
    assert "## Chat display" not in text
    assert WORKER_REPORT_INSTRUCTIONS in text
    assert len(WORKER_REPORT_INSTRUCTIONS) < len(DEFAULT_SECURITY_INSTRUCTIONS) // 9
    assert "ShowPage" not in text


def test_a_worker_turn_claimed_by_another_runner_gets_the_report_note(db):
    from app.core import provider_agent

    _go_live("worker-x", provider_agent.WORKER_TURN_SOURCE)
    assert provider_agent.is_worker_session("worker-x") is False
    assert "## Chat display" not in _system_text("worker-x")


def test_a_worker_chat_a_human_types_into_gets_the_chat_instructions(db):
    # After a restart the in-process worker set is empty; the live turn is the
    # owner's, so the reply is shown in the chat.
    _go_live("worker-y", "user")
    assert "## Chat display" in _system_text("worker-y")


def test_the_prompt_names_show_page_only_where_it_is_offered(db):
    assert "Call ShowPage" in _system_text("plain")
    denied = _system_text("denied", disallowed_tools=["mcp__builtins__ShowPage"])
    assert "### HTML previews" in denied and "ShowPage" not in denied


def test_a_chat_that_can_neither_show_nor_write_a_page_is_told_of_neither(db):
    text = _system_text("reader", disallowed_tools=["mcp__builtins__ShowPage", "Write", "Bash"])
    assert "### Files on disk" in text
    assert "### HTML previews" not in text and "ShowPage" not in text and ".html" not in text
    for only in ("Write", "Bash"):  # Either one can still create the file.
        assert "### HTML previews" in _system_text("w", disallowed_tools=["mcp__builtins__ShowPage", only])
