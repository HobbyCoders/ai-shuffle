"""
Unit tests for slash command discovery and execution.

Tests cover:
- SlashCommand dataclass and methods
- Frontmatter parsing (YAML)
- Command file parsing
- Command discovery from directories
- Command lookup by name
- Slash command input parsing
- Interactive and REST API command detection
- SDK built-in commands
- Plugin command discovery
- get_all_commands aggregation
"""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.slash_commands import SlashCommand, parse_frontmatter, parse_command_file, _scan_commands_directory, get_command_by_name, is_slash_command, parse_command_input, get_all_commands


# =============================================================================
# SlashCommand Dataclass Tests
# =============================================================================

class TestSlashCommand:
    """Test SlashCommand dataclass and its methods."""


    def test_expand_prompt_with_arguments_placeholder(self):
        """Should replace $ARGUMENTS with all arguments."""
        cmd = SlashCommand(
            name="test",
            description="Test",
            content="Fix the following: $ARGUMENTS",
            file_path="/test.md",
            source="project"
        )

        result = cmd.expand_prompt("bug in login flow")
        assert result == "Fix the following: bug in login flow"

    def test_expand_prompt_with_positional_arguments(self):
        """Should replace $1, $2, etc. with positional arguments."""
        cmd = SlashCommand(
            name="test",
            description="Test",
            content="Create a $1 in $2",
            file_path="/test.md",
            source="project"
        )

        result = cmd.expand_prompt("function utils.py")
        assert result == "Create a function in utils.py"


# =============================================================================
# Frontmatter Parsing Tests
# =============================================================================

class TestParseFrontmatter:
    """Test YAML frontmatter parsing."""

    def test_parse_frontmatter_valid(self):
        """Should parse valid YAML frontmatter."""
        content = """---
description: A test command
allowed-tools: Read, Write
model: claude-3-opus
---
This is the content."""

        frontmatter, remaining = parse_frontmatter(content)

        assert frontmatter["description"] == "A test command"
        assert frontmatter["allowed-tools"] == "Read, Write"
        assert frontmatter["model"] == "claude-3-opus"
        assert remaining == "This is the content."


    def test_parse_frontmatter_invalid_yaml(self):
        """Should handle invalid YAML gracefully."""
        content = """---
invalid: yaml: syntax: error:
  - bad indent
---
Content after bad yaml."""

        frontmatter, remaining = parse_frontmatter(content)

        assert frontmatter == {}  # Falls back to empty on parse error
        assert remaining == "Content after bad yaml."

    def test_parse_frontmatter_complex_yaml(self):
        """Should parse complex YAML structures."""
        content = """---
description: Complex command
allowed-tools:
  - Read
  - Write
  - Bash
disable-model-invocation: true
argument-hint: <file> <action>
---
Command content here."""

        frontmatter, remaining = parse_frontmatter(content)

        assert frontmatter["description"] == "Complex command"
        assert frontmatter["allowed-tools"] == ["Read", "Write", "Bash"]
        assert frontmatter["disable-model-invocation"] is True
        assert frontmatter["argument-hint"] == "<file> <action>"


# =============================================================================
# Command File Parsing Tests
# =============================================================================

class TestParseCommandFile:
    """Test command file parsing."""

    def test_parse_command_file_basic(self):
        """Should parse basic command file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd_file = Path(tmpdir) / "fix-bug.md"
            cmd_file.write_text("""---
description: Fix a bug
---
Fix the specified bug.""")

            result = parse_command_file(cmd_file, "project")

            assert result is not None
            assert result.name == "fix-bug"
            assert result.description == "Fix a bug"
            assert result.content == "Fix the specified bug."
            assert result.source == "project"


    def test_parse_command_file_description_from_first_line(self):
        """Should use first line as description when not in frontmatter."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd_file = Path(tmpdir) / "simple.md"
            cmd_file.write_text("# This is the first line\nMore content here.")

            result = parse_command_file(cmd_file, "project")

            assert result.description == "This is the first line"


    def test_parse_command_file_allowed_tools_as_string(self):
        """Should parse allowed-tools as comma-separated string."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd_file = Path(tmpdir) / "tools.md"
            cmd_file.write_text("""---
allowed-tools: Read, Write, Bash
---
Content""")

            result = parse_command_file(cmd_file, "project")

            assert result.allowed_tools == ["Read", "Write", "Bash"]


    def test_parse_command_file_all_options(self):
        """Should parse all frontmatter options."""
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd_file = Path(tmpdir) / "full.md"
            cmd_file.write_text("""---
description: Full command
allowed-tools: Read
argument-hint: <filename>
model: claude-3-opus
disable-model-invocation: true
---
Full content""")

            result = parse_command_file(cmd_file, "project")

            assert result.description == "Full command"
            assert result.allowed_tools == ["Read"]
            assert result.argument_hint == "<filename>"
            assert result.model == "claude-3-opus"
            assert result.disable_model_invocation is True


# =============================================================================
# Command Discovery Tests
# =============================================================================

class TestScanCommandsDirectory:
    """Test recursive command directory scanning."""


    def test_scan_commands_directory_nested(self):
        """Should scan nested directories with namespace."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)
            subdir = base_dir / "utils"
            subdir.mkdir()

            (base_dir / "root.md").write_text("Root command")
            (subdir / "helper.md").write_text("Helper command")

            result = _scan_commands_directory(base_dir, "project")

            assert len(result) == 2

            helper_cmd = next((c for c in result if c.name == "helper"), None)
            assert helper_cmd is not None
            assert helper_cmd.namespace == "utils"


    def test_scan_commands_directory_skips_hidden(self):
        """Should skip directories starting with dot."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)
            hidden_dir = base_dir / ".hidden"
            hidden_dir.mkdir()

            (base_dir / "visible.md").write_text("Visible")
            (hidden_dir / "hidden.md").write_text("Hidden")

            result = _scan_commands_directory(base_dir, "project")

            assert len(result) == 1
            assert result[0].name == "visible"

    def test_scan_commands_directory_skips_non_md(self):
        """Should only scan .md files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)
            (base_dir / "command.md").write_text("Valid")
            (base_dir / "readme.txt").write_text("Not a command")
            (base_dir / "config.yaml").write_text("Not a command")

            result = _scan_commands_directory(base_dir, "project")

            assert len(result) == 1
            assert result[0].name == "command"


    def test_scan_commands_directory_generic_error(self):
        """Should handle generic errors gracefully."""
        with tempfile.TemporaryDirectory() as tmpdir:
            base_dir = Path(tmpdir)

            with patch.object(Path, 'iterdir', side_effect=Exception("Unexpected error")):
                result = _scan_commands_directory(base_dir, "project")

                assert result == []


# =============================================================================
# Command Lookup Tests
# =============================================================================

class TestGetCommandByName:
    """Test command lookup by name."""


    def test_get_command_by_name_with_slash(self):
        """Should find command when name has leading slash."""
        with tempfile.TemporaryDirectory() as tmpdir:
            working_dir = Path(tmpdir)
            commands_dir = working_dir / ".claude" / "commands"
            commands_dir.mkdir(parents=True)

            (commands_dir / "target.md").write_text("Target command")

            result = get_command_by_name(str(working_dir), "/target")

            assert result is not None
            assert result.name == "target"

    def test_get_command_by_name_not_found(self):
        """Should return None when command not found."""
        with tempfile.TemporaryDirectory() as tmpdir:
            working_dir = Path(tmpdir)
            commands_dir = working_dir / ".claude" / "commands"
            commands_dir.mkdir(parents=True)

            result = get_command_by_name(str(working_dir), "nonexistent")

            assert result is None


# =============================================================================
# Slash Command Parsing Tests
# =============================================================================

class TestIsSlashCommand:
    """Test slash command detection."""

    def test_is_slash_command_valid(self):
        """Should detect valid slash commands."""
        assert is_slash_command("/fix") is True
        assert is_slash_command("/fix-bug") is True
        assert is_slash_command("/fix-bug argument") is True


    def test_is_slash_command_slash_not_first(self):
        """Should return False when slash not at start."""
        assert is_slash_command("text /command") is False
        assert is_slash_command(" /command") is False


class TestParseCommandInput:
    """Test command input parsing."""


    def test_parse_command_input_with_args(self):
        """Should parse command with arguments."""
        name, args = parse_command_input("/fix-issue 123 high")

        assert name == "fix-issue"
        assert args == "123 high"


# =============================================================================
# Interactive Command Tests
# =============================================================================


# =============================================================================
# Get All Commands Tests
# =============================================================================

class TestGetAllCommands:
    """Test get_all_commands aggregation."""

    def test_get_all_commands_includes_custom(self):
        """Should include custom commands from .claude/commands/."""
        with tempfile.TemporaryDirectory() as tmpdir:
            working_dir = Path(tmpdir)
            commands_dir = working_dir / ".claude" / "commands"
            commands_dir.mkdir(parents=True)

            (commands_dir / "custom.md").write_text("""---
description: Custom command
argument-hint: <arg>
---
Custom content""")

            result = get_all_commands(str(working_dir))

            custom_cmd = next((c for c in result if c["name"] == "custom"), None)
            assert custom_cmd is not None
            assert custom_cmd["display"] == "/custom"
            assert custom_cmd["type"] == "custom"
            assert custom_cmd["argument_hint"] == "<arg>"

    def test_get_all_commands_includes_sdk_builtin(self):
        """Should include SDK built-in commands."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = get_all_commands(tmpdir)

            compact_cmd = next((c for c in result if c["name"] == "compact"), None)
            assert compact_cmd is not None
            assert compact_cmd["type"] == "sdk_builtin"

    def test_get_all_commands_includes_plugins(self):
        """Should include plugin commands."""

        with tempfile.TemporaryDirectory() as tmpdir:
            command = SlashCommand(name="plugin:action", description="Plugin action",
                                   content="Plugin body", file_path="/fixture/plugin.md",
                                   source="plugin-id", type="plugin")
            with patch("app.core.slash_commands._delegated_commands", return_value=[command]):
                result = get_all_commands(tmpdir)

                found = next((c for c in result if c["name"] == "plugin:action"), None)
                assert found is not None
                assert found["type"] == "plugin"


    def test_get_all_commands_excludes_interactive(self):
        """Should NOT include interactive commands (/resume)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = get_all_commands(tmpdir)

            resume_cmd = next((c for c in result if c["name"] == "resume"), None)
            assert resume_cmd is None


# =============================================================================
# Command Constants Tests
# =============================================================================

class TestCommandConstants:
    """Test command constant dictionaries."""


    def test_sdk_builtin_argument_hints_in_get_all_commands(self):
        """get_all_commands should pass through argument_hint from SDK builtins."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = get_all_commands(tmpdir)

            model_cmd = next((c for c in result if c["name"] == "model"), None)
            # Model selection belongs to the app's controls; the CLI's
            # terminal-only settings command must not be advertised here.
            assert model_cmd is None

            compact_cmd = next((c for c in result if c["name"] == "compact"), None)
            assert compact_cmd is not None
            assert compact_cmd["argument_hint"] is None


# =============================================================================
# Skill Listing Tests
# =============================================================================

class TestGetAllCommandsIncludesSkills:
    """Test that get_all_commands surfaces skills."""

    def test_get_all_commands_includes_skills(self):
        """Skills should appear in get_all_commands output."""
        with tempfile.TemporaryDirectory() as project_dir, \
                tempfile.TemporaryDirectory() as home_dir:
            proj_skill = Path(project_dir) / ".claude" / "skills" / "my-skill"
            proj_skill.mkdir(parents=True)
            (proj_skill / "SKILL.md").write_text("---\ndescription: A skill\n---\nBody")

            with patch("app.core.plugin_models._get_claude_dir", return_value=Path(home_dir)):
                result = get_all_commands(project_dir)

            skill_cmd = next((c for c in result if c["name"] == "my-skill"), None)
            assert skill_cmd is not None
            assert skill_cmd["type"] == "skill"
            assert skill_cmd["display"] == "/my-skill"


@pytest.fixture
def authored_command(tmp_path, monkeypatch):
    """Produce a real draft and approve it through the same service as the UI."""
    from app.core.plugin_service import PluginService
    from fluid.context.plugin_authoring import save_authored_plugin

    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "project"
    (cwd / ".git").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    for module in ("app.core.plugin_service", "app.core.plugin_models", "app.core.connector_packages"):
        monkeypatch.setattr(f"{module}._get_fluid_dir", lambda: home / ".fluid")
    monkeypatch.setattr("app.core.plugin_models._get_claude_dir", lambda: home / ".claude")
    svc = PluginService()
    saved = save_authored_plugin({
        "name": "notes-helper", "version": "0.1.0", "description": "Draft notes",
        "commands": [{"name": "draft", "body": "Draft $1 for $2. All: $ARGUMENTS. "
                      "Root: ${CLAUDE_PLUGIN_ROOT}. Data: ${CLAUDE_PLUGIN_DATA}"}],
    }, home=svc.PLUGINS_DIR)
    return svc, saved, cwd


@pytest.mark.parametrize("state", ["pending", "approved", "disabled", "edited"])
def test_delegated_authored_commands_require_enablement_and_current_approval(authored_command, state):
    import json
    from app.core.slash_commands import expand_delegated_command, expand_native_command

    svc, saved, cwd = authored_command
    if state != "pending":
        assert svc.enable_plugin(saved.id, content_hash=saved.content_hash)
    # Merely enabling an unreviewed draft must not bypass its approval hash.
    svc.SETTINGS_FILE.write_text(json.dumps({"enabledPlugins": {saved.id: state != "disabled"}}), encoding="utf-8")
    if state == "edited":
        command_file = saved.path / "commands" / "draft.md"
        command_file.write_text(command_file.read_text(encoding="utf-8") + "\nChanged after review", encoding="utf-8")
    prompt = '/notes-helper:draft "two words" release'
    for kind in ("delegated", "native"):
        entries = get_all_commands(str(cwd), provider_kind=kind)
        found = next((cmd for cmd in entries if cmd["name"] == "notes-helper:draft"), None)
        assert (found is not None) == (state == "approved")
        if found:
            assert found["type"] == "plugin" and found["display"] == "/notes-helper:draft"
    expanded = expand_delegated_command(str(cwd), prompt)
    if state == "approved":
        assert expanded == expand_native_command(str(cwd), prompt)
        assert 'Draft two words for release. All: "two words" release.' in expanded
        # The plugin root is expanded with forward slashes on every platform.
        assert saved.path.as_posix() in expanded
        assert "${CLAUDE_PLUGIN_" not in expanded
    else:
        assert expanded == prompt


@pytest.mark.parametrize("sources", [[], ["project"], ["user"], ["user", "project", "local"]])
def test_delegated_authored_command_obeys_profile_sources(authored_command, sources):
    from app.core.slash_commands import expand_delegated_command

    svc, saved, cwd = authored_command
    assert svc.enable_plugin(saved.id, content_hash=saved.content_hash)
    prompt = "/notes-helper:draft owner release"
    found = get_command_by_name(str(cwd), "notes-helper:draft", setting_sources=sources)
    assert (found is not None) == ("user" in sources)
    assert (expand_delegated_command(str(cwd), prompt, setting_sources=sources) != prompt) == ("user" in sources)


@pytest.mark.asyncio
async def test_delegated_adapter_expands_authored_but_keeps_claude_commands(authored_command, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.core.provider.harness_adapter import HarnessAdapter
    from app.core.provider.types import SessionOptions
    from app.core.slash_commands import expand_delegated_command
    from fluid.events.ops import UserTurn

    svc, saved, cwd = authored_command
    assert svc.enable_plugin(saved.id, content_hash=saved.content_hash)
    adapter = HarnessAdapter()
    adapter._engine = SimpleNamespace(submit=AsyncMock())
    adapter._is_delegated = True
    adapter._options = SessionOptions(model="sonnet", cwd=str(cwd))
    monkeypatch.setattr(adapter, "reconcile_user_questions", AsyncMock())
    monkeypatch.setattr(adapter, "_refresh_task_roster", AsyncMock())
    monkeypatch.setattr(adapter, "_turn_context_note", lambda query="": "turn-context-canary")
    prompt = '/notes-helper:draft "two words" release'
    await adapter.send_query(prompt)
    op = adapter._engine.submit.await_args.args[0]
    assert isinstance(op, UserTurn)
    assert op.content == expand_delegated_command(str(cwd), prompt) + "\n\nturn-context-canary"
    for cli_command in ("/compact keep my focus", "/context", "/unknown command"):
        await adapter.send_query(cli_command)
        assert adapter._engine.submit.await_args.args[0].content == cli_command

    # Discovery and execution have the same precedence: a Claude-owned
    # command of the same name is still sent to the CLI, never app-expanded.
    import json
    claude_home = Path.home() / ".claude"
    command_dir = claude_home / "plugins" / "cache" / "market" / "notes-helper" / "1.0.0" / "commands"
    command_dir.mkdir(parents=True)
    (command_dir / "draft.md").write_text("Claude-owned body", encoding="utf-8")
    (claude_home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"notes-helper@market": True}}), encoding="utf-8")
    assert get_command_by_name(str(cwd), "notes-helper:draft").content == "Claude-owned body"
    await adapter.send_query(prompt)
    assert adapter._engine.submit.await_args.args[0].content == prompt
