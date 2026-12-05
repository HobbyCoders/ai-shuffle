"""Fluid-native AGENTS discovery, imports, skills, and commands.

Discovery walks up to the git root, so tests add a ``.git`` marker at the
project root. Global tests isolate HOME from the developer's real settings.
"""

import re
from pathlib import Path

from fluid.context.instructions import (
    build_instruction_stack,
    discover_commands,
    discover_instruction_files,
    discover_skills,
    expand_imports,
    nested_instructions,
    parse_frontmatter,
    render_command,
    split_command_args,
)


def _mk_project(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".git").mkdir()
    return tmp_path


def _set_home(monkeypatch, home) -> None:
    """Point ``Path.home()`` at ``home`` on both POSIX and Windows.

    ``expanduser`` consults HOME on POSIX but USERPROFILE on Windows, so a test
    that only sets HOME silently reads the developer's real ~/.claude.
    """
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(Path(home) / ".config"))


def test_home_fluid_is_global_without_removing_home_project_files(tmp_path, monkeypatch) -> None:
    from fluid.context.agents import discover_agents
    from fluid.context.instructions import skill_search_roots

    home = tmp_path / "home"
    cwd = home / "projects" / "foo"
    cwd.mkdir(parents=True)
    _set_home(monkeypatch, home)
    global_dir = home / ".fluid"
    global_dir.mkdir()
    global_file = global_dir / "AGENTS.md"
    global_file.write_text("Global-only guidance.", encoding="utf-8")
    relatives = ["AGENTS.md", "AGENTS.local.md", "AGENT.md", ".fluid/AGENTS.local.md",
                 ".agents/AGENTS.md"]
    for rel in relatives:
        path = home / rel
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"Project guidance: {rel}", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Above home.", encoding="utf-8")
    (home / "projects" / "AGENTS.md").write_text("Outer project.", encoding="utf-8")
    for base, name in [(global_dir, "global-example"), (home / ".agents", "home-example")]:
        skill = base / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: Example.\n---\nbody", encoding="utf-8")
        command = base / "commands" / f"{name}.md"
        command.parent.mkdir(parents=True)
        command.write_text("command", encoding="utf-8")
        agent = base / "agents" / f"{name}.md"
        agent.parent.mkdir(parents=True)
        agent.write_text(f"---\nname: {name}\ndescription: Example.\n---\nbody", encoding="utf-8")

    for directory in (cwd, home):
        files = discover_instruction_files(directory)
        assert [(f.path, f.scope) for f in files if f.path == str(global_file)] == [
            (str(global_file), "global"),
        ]
        assert {str(home / rel) for rel in relatives} <= {f.path for f in files if f.scope == "project"}
        stack = build_instruction_stack(directory)
        assert stack.count("Global-only guidance.") == 1
        assert "byte-identical" not in stack
        assert "Above home." in stack
        assert [(p, s) for p, s in skill_search_roots(directory) if p == global_dir / "skills"] == [
            (global_dir / "skills", "global"),
        ]
        for discover in (discover_skills, discover_commands, discover_agents):
            found = {s.name: s.scope for s in discover(directory)}
            assert found["global-example"] == "global"
            assert found["home-example"] == "project"
            assert "global-example" not in {s.name for s in discover(directory, include_global=False)}
        assert all(f.path != str(global_file) for f in discover_instruction_files(directory, include_global=False))
    assert "Outer project." in build_instruction_stack(cwd)
    (home / ".git").mkdir()
    files = discover_instruction_files(cwd)
    assert str(tmp_path / "AGENTS.md") not in {f.path for f in files}
    assert {str(home / rel) for rel in relatives} <= {f.path for f in files}
    assert [(f.path, f.scope) for f in files if f.path == str(global_file)] == [(str(global_file), "global")]


def test_global_paths_are_deduped_through_project_symlinks(tmp_path, monkeypatch, requires_symlinks) -> None:
    from fluid.context.agents import discover_agents
    from fluid.context.instructions import skill_search_roots

    home = tmp_path / "home"
    global_dir = home / ".fluid"
    global_dir.mkdir(parents=True)
    _set_home(monkeypatch, home)
    (global_dir / "AGENTS.md").write_text("Global guidance.", encoding="utf-8")
    skill = global_dir / "skills" / "example" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: example\ndescription: Example.\n---\nbody", encoding="utf-8")
    for kind in ("agents", "commands"):
        path = global_dir / kind / "example.md"
        path.parent.mkdir()
        path.write_text("---\nname: example\ndescription: Example.\n---\nbody", encoding="utf-8")
    project = _mk_project(tmp_path / "project")
    (project / ".fluid").symlink_to(global_dir, target_is_directory=True)
    (project / ".agents").symlink_to(global_dir, target_is_directory=True)
    files = discover_instruction_files(project)
    assert [(f.path, f.scope) for f in files] == [(str(global_dir / "AGENTS.md"), "global")]
    assert [(p, scope) for p, scope in skill_search_roots(project)
            if p.resolve() == (global_dir / "skills").resolve()] == [(global_dir / "skills", "global")]
    for discover in (discover_skills, discover_commands, discover_agents):
        assert [(item.name, item.scope) for item in discover(project) if item.name == "example"] == [("example", "global")]
        assert "example" not in {item.name for item in discover(project, include_global=False)}


def test_discovery_without_resolvable_home(tmp_path, monkeypatch) -> None:
    from fluid.context.agents import discover_agents
    from fluid.context.instructions import skill_search_roots

    def unavailable(cls):
        raise RuntimeError("No home for this account")

    monkeypatch.setattr(Path, "home", classmethod(unavailable))
    project = _mk_project(tmp_path)
    (project / "AGENTS.md").write_text("Project still loads.", encoding="utf-8")
    assert "Project still loads." in build_instruction_stack(project)
    assert all(scope != "global" for _, scope in skill_search_roots(project))
    assert discover_commands(project) == []
    assert discover_agents(project) == []


def test_claude_instructions_are_inert_until_imported(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / ".claude").mkdir()
    (proj / ".claude" / "CLAUDE.md").write_text("legacy rules", encoding="utf-8")
    (proj / "AGENTS.md").write_text("native rules", encoding="utf-8")

    files = discover_instruction_files(proj, include_global=False)
    assert {f.kind for f in files} == {"agents"}

    stack = build_instruction_stack(proj, include_global=False)
    assert "legacy rules" not in stack
    assert "native rules" in stack
    assert f"# From: {proj / 'AGENTS.md'}" in stack


def test_byte_identical_sibling_gets_dedup_note(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    body = "identical guidance"
    (proj / "AGENTS.md").write_text(body, encoding="utf-8")
    (proj / "AGENT.md").write_text(body, encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    # Present once, and the sibling is noted rather than silently dropped.
    assert stack.count(body) == 1
    assert "byte-identical" in stack
    assert f"# From: {proj / 'AGENTS.md'}" in stack


def test_walk_up_orders_outermost_then_cwd(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "AGENTS.md").write_text("root guidance", encoding="utf-8")
    sub = proj / "pkg" / "mod"
    sub.mkdir(parents=True)
    (sub / "AGENTS.md").write_text("sub guidance", encoding="utf-8")

    stack = build_instruction_stack(sub, include_global=False)
    assert stack.index("root guidance") < stack.index("sub guidance")


def test_nested_instructions_for_subdir_file(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    sub = proj / "service"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("service-local rules", encoding="utf-8")
    (sub / "handler.py").write_text("# code", encoding="utf-8")

    nested = nested_instructions(sub / "handler.py")
    assert len(nested) == 1
    assert nested[0].scope == "nested"
    assert "service-local rules" in nested[0].content


def test_global_before_project(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    (home / ".fluid").mkdir(parents=True)
    (home / ".fluid" / "AGENTS.md").write_text("global user rules", encoding="utf-8")
    _set_home(monkeypatch, home)

    proj = _mk_project(tmp_path / "proj")
    (proj / "AGENTS.md").write_text("project rules", encoding="utf-8")

    stack = build_instruction_stack(proj)
    assert "global user rules" in stack
    assert "project rules" in stack
    assert stack.index("global user rules") < stack.index("project rules")


# ─── @-imports (CE2) ─────────────────────────────────────────────────────────


def test_import_relative_to_containing_file(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "style.md").write_text("be terse", encoding="utf-8")
    (proj / "AGENTS.md").write_text("Rules:\n@style.md\n", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert "be terse" in stack
    assert "@style.md" not in stack


def test_import_absolute_path(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    external = tmp_path / "external.md"
    external.write_text("external guidance", encoding="utf-8")
    (proj / "AGENTS.md").write_text(f"@{external}", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert "external guidance" in stack


def test_imports_nest(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "inner.md").write_text("innermost text", encoding="utf-8")
    (proj / "outer.md").write_text("outer text\n@inner.md", encoding="utf-8")
    (proj / "AGENTS.md").write_text("@outer.md", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert "outer text" in stack
    assert "innermost text" in stack


def test_import_cycle_is_cut(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "a.md").write_text("a body\n@b.md", encoding="utf-8")
    (proj / "b.md").write_text("b body\n@a.md", encoding="utf-8")
    (proj / "AGENTS.md").write_text("@a.md", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert stack.count("a body") == 1
    assert stack.count("b body") == 1
    assert "@a.md" in stack  # cycle edge kept literal


def test_import_inside_fenced_block_is_inert(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "style.md").write_text("SHOULD NOT APPEAR", encoding="utf-8")
    (proj / "AGENTS.md").write_text(
        "How imports work:\n\n```md\n@style.md\n```\n\n~~~\n@style.md\n~~~\n",
        encoding="utf-8",
    )

    stack = build_instruction_stack(proj, include_global=False)
    assert "SHOULD NOT APPEAR" not in stack
    assert stack.count("@style.md") == 2


def test_missing_import_keeps_the_literal_token(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "AGENTS.md").write_text("see @nope.md for details", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert "@nope.md" in stack


def test_expand_imports_ignores_mid_word_at_signs(tmp_path) -> None:
    (tmp_path / "style.md").write_text("SHOULD NOT APPEAR", encoding="utf-8")
    src = tmp_path / "CLAUDE.md"
    text = "mail me at user@style.md please"
    assert expand_imports(text, src) == text


def test_repeated_imports_share_one_byte_budget(tmp_path) -> None:
    # Review finding (context #4): every token re-read and inlined its file in
    # full before the cap, so 200 references to a 50 KB file built 10 MB.
    (tmp_path / "big.md").write_text("x" * 50_000, encoding="utf-8")
    src = tmp_path / "AGENTS.md"
    out = expand_imports("@big.md\n" * 200, src, max_bytes=120_000)
    # Count the inlined bodies only: the truncation note names the temp path,
    # which can itself contain an "x".
    body = re.sub(r"\[\.\.\.[^\]]* is larger than [^\]]*\]", "", out)
    assert body.count("x") == 120_000
    assert "is larger than" in out  # the import the budget cut says so
    assert out.count("@big.md") >= 197  # past the budget, tokens stay literal


def test_oversized_instruction_file_keeps_its_final_rule(tmp_path) -> None:
    # Review finding: the byte cap made the "tail" the end of the first
    # 96,000 bytes, so the last rule of a 100 KiB AGENTS.md was lost.
    proj = _mk_project(tmp_path)
    lines = [f"rule {i}: keep the build green." for i in range(3_400)]
    (proj / "AGENTS.md").write_text("FIRST-RULE\n" + "\n".join(lines) + "\nFINAL-RULE: ship it.\n",
                                    encoding="utf-8")
    assert (proj / "AGENTS.md").stat().st_size > 100 * 1024
    [agents] = discover_instruction_files(proj, include_global=False)
    assert agents.content.startswith("FIRST-RULE")
    assert agents.content.rstrip().endswith("FINAL-RULE: ship it.")
    assert "instruction file truncated" in agents.content and len(agents.content) < 25_000


def test_head_and_tail_reads_never_split_a_character(tmp_path) -> None:
    from fluid.context import instructions

    path = tmp_path / "AGENTS.md"
    # One line, so the tail starts inside a two-byte character.
    path.write_bytes(("ab" + "é" * 60_000 + "Z-END").encode("utf-8"))
    head, tail = instructions._read_head_tail(path, 1_001)
    assert head == "ab" + "é" * 374  # 750 bytes: the next character would cross
    assert tail == "é" * 122 + "Z-END"  # the last 250 bytes, less the cut byte


def test_single_line_oversized_file_keeps_its_final_rule(tmp_path) -> None:
    # Review finding: dropping the tail's partial first line lost the whole
    # suffix of a one-line file that ends with a newline.
    proj = _mk_project(tmp_path)
    (proj / "AGENTS.md").write_text("FIRST " + "x" * 120_000 + " FINAL-RULE: ship it.\n",
                                    encoding="utf-8")
    [agents] = discover_instruction_files(proj, include_global=False)
    assert agents.content.startswith("FIRST ")
    assert agents.content.endswith("FINAL-RULE: ship it.\n")


def test_imports_in_the_kept_end_of_a_cut_file_stay_literal(tmp_path) -> None:
    # Review finding: the detached tail began with a fresh fence state, so an
    # ``@x.md`` inside a fence opened in the omitted middle was imported.
    proj = _mk_project(tmp_path)
    (proj / "head.md").write_text("HEAD-IMPORTED", encoding="utf-8")
    (proj / "x.md").write_text("TAIL-IMPORTED", encoding="utf-8")
    (proj / "AGENTS.md").write_text(
        "@head.md\n" + "plain\n" * 20_000 + "```\n" + "plain\n" * 20_000
        + "@x.md\n```\n@x.md\nEND\n", encoding="utf-8")
    [agents] = discover_instruction_files(proj, include_global=False)
    assert agents.content.startswith("HEAD-IMPORTED")  # the head still imports
    assert "TAIL-IMPORTED" not in agents.content
    assert agents.content.endswith("@x.md\n```\n@x.md\nEND\n")


def test_import_budget_is_debited_by_bytes_read(tmp_path) -> None:
    # Review finding: the budget charged decoded bytes. With one byte left, an
    # import starting with a two-byte character decoded to nothing and left
    # the budget unchanged, so every repeat was reread and cut again.
    (tmp_path / "accent.md").write_text("é" * 10, encoding="utf-8")
    src = tmp_path / "AGENTS.md"
    out = expand_imports("@accent.md\n@accent.md\n@accent.md", src, max_bytes=1)
    assert out.count("is larger than") == 1 and out.count("@accent.md") == 2
    # Bytes that are not UTF-8 are read too: they cost, and their token stays.
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe" * 10)
    (tmp_path / "good.md").write_text("ok", encoding="utf-8")
    assert expand_imports("@bad.md\n@good.md", src, max_bytes=20) == "@bad.md\n@good.md"
    assert expand_imports("@bad.md\n@good.md", src, max_bytes=22) == "@bad.md\nok"


def test_skill_header_cut_by_the_discovery_read_is_not_offered_to_the_model(
    tmp_path, caplog
) -> None:
    # Review finding: a header past the 64 KiB read was parsed as complete, so
    # a later ``disable-model-invocation: true`` was lost and the skill was
    # offered to the model.
    proj = _mk_project(tmp_path)
    skills = proj / ".fluid" / "skills"
    (skills / "long").mkdir(parents=True)
    (skills / "long" / "SKILL.md").write_text(
        "---\nname: long\ndescription: " + "d" * 70_000
        + "\ndisable-model-invocation: true\n---\nbody", encoding="utf-8")
    (skills / "short").mkdir()
    (skills / "short" / "SKILL.md").write_text(
        "---\nname: short\ndescription: s\n---\n" + "b" * 70_000, encoding="utf-8")
    found = {s.name: s.model_invocable
             for s in discover_skills(proj, include_global=False, include_builtin=False)}
    assert found == {"long": False, "short": True}
    assert "frontmatter does not close" in caplog.text


# ─── CLAUDE.local.md / AGENTS.override.md (CE3) ──────────────────────────────


def test_agents_override_replaces_agents_md(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "AGENTS.md").write_text("upstream agents rules", encoding="utf-8")
    (proj / "AGENTS.override.md").write_text("overridden rules", encoding="utf-8")

    paths = {f.path for f in discover_instruction_files(proj, include_global=False)}
    assert str(proj / "AGENTS.override.md") in paths
    assert str(proj / "AGENTS.md") not in paths  # replaced, not stacked

    stack = build_instruction_stack(proj, include_global=False)
    assert "overridden rules" in stack
    assert "upstream agents rules" not in stack


def test_discover_skills_parses_name_and_description(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    skill_dir = proj / ".agents" / "skills" / "pdf"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: pdf\ndescription: Work with PDF files\n---\nlong body not loaded yet",
        encoding="utf-8",
    )
    agents_skill = proj / ".agents" / "skills" / "xlsx"
    agents_skill.mkdir(parents=True)
    (agents_skill / "SKILL.md").write_text(
        "---\nname: xlsx\ndescription: Spreadsheets\n---\nbody", encoding="utf-8"
    )

    skills = discover_skills(proj, include_global=False)
    by_name = {s.name: s for s in skills}
    assert by_name["pdf"].description == "Work with PDF files"
    assert by_name["pdf"].body_loaded is False  # progressive disclosure
    assert by_name["xlsx"].description == "Spreadsheets"


# ─── render_command ──────────────────────────────────────────────────────────


def test_split_command_args_quotes_and_backslashes() -> None:
    assert split_command_args("a b c") == ["a", "b", "c"]
    assert split_command_args('one "two words" three') == ["one", "two words", "three"]
    assert split_command_args("'a b'") == ["a b"]
    # No backslash escaping — Windows paths survive intact.
    assert split_command_args(r"C:\dev\x.py") == [r"C:\dev\x.py"]
    assert split_command_args("") == []


def test_render_command_positional_and_arguments(tmp_path) -> None:
    body = "---\ndescription: d\n---\nFix $1 in $2; all: $ARGUMENTS; missing: [$3]"
    out = render_command(body, 'bug-42 "src dir"', cwd=tmp_path)
    assert out == 'Fix bug-42 in src dir; all: bug-42 "src dir"; missing: []'


def test_render_command_arg_value_not_resubstituted(tmp_path) -> None:
    # A user argument containing $2 must not expand into another argument.
    out = render_command("first: $1 second: $2", "$2 real", cwd=tmp_path)
    assert out == "first: $2 second: real"


def test_render_command_inline_bash_requires_allowed_tools(tmp_path) -> None:
    raw = "Status: !`echo hi`"
    # No allowed-tools frontmatter → literal.
    assert render_command(raw, "", cwd=tmp_path) == "Status: !`echo hi`"
    gated = f"---\nallowed-tools: Bash(echo:*)\n---\n{raw}"
    assert render_command(gated, "", cwd=tmp_path) == "Status: hi"


def test_render_command_bash_skips_fenced_blocks(tmp_path) -> None:
    raw = "---\nallowed-tools: Bash\n---\n```\n!`echo hi`\n```\n!`echo yes`"
    out = render_command(raw, "", cwd=tmp_path)
    assert "!`echo hi`" in out  # fenced example stayed literal
    assert "yes" in out and "!`echo yes`" not in out


def test_render_command_bash_sees_substituted_args(tmp_path) -> None:
    raw = "---\nallowed-tools: Bash\n---\nOut: !`echo $1`"
    assert render_command(raw, "hello", cwd=tmp_path) == "Out: hello"


def test_render_command_file_references(tmp_path) -> None:
    (tmp_path / "notes.md").write_text("the notes body", encoding="utf-8")
    out = render_command("Review @notes.md and @missing.md please", "", cwd=tmp_path)
    # Tokens stay in place; existing file's contents are appended, missing skipped.
    assert out.startswith("Review @notes.md and @missing.md please")
    assert "Contents of notes.md:\nthe notes body" in out
    assert "Contents of missing.md" not in out


def test_render_command_blocks_separates_file_dumps(tmp_path) -> None:
    """Each @file dump is its own block, so an oversize one can be intake-
    stubbed by the compaction view without hiding the instruction text."""
    from fluid.context.instructions import render_command_blocks

    (tmp_path / "a.md").write_text("alpha body", encoding="utf-8")
    (tmp_path / "b.md").write_text("beta body", encoding="utf-8")
    blocks = render_command_blocks("Review @a.md and @b.md", "", cwd=tmp_path)
    assert blocks[0] == "Review @a.md and @b.md"
    assert blocks[1] == "Contents of a.md:\nalpha body"
    assert blocks[2] == "Contents of b.md:\nbeta body"
    # The joined form is exactly what render_command returns.
    assert render_command("Review @a.md and @b.md", "", cwd=tmp_path) == "\n\n".join(blocks)


def test_parse_frontmatter_plain_continuation_is_not_a_field() -> None:
    text = (
        "---\nname: helper\ndescription: Runs shell commands. Also handles\n"
        "  tools: Bash and friends.\ntools: [Read, Grep]\n---\n"
    )
    fields, _ = parse_frontmatter(text)
    assert fields["description"] == "Runs shell commands. Also handles tools: Bash and friends."
    assert fields["tools"] == ["Read", "Grep"]


def test_skills_index_renders_a_folded_description(tmp_path) -> None:
    from fluid.context.compiler import skills_index

    proj = _mk_project(tmp_path)
    skill_dir = proj / ".agents" / "skills" / "live-monitor-flow"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: live-monitor-flow\ndescription: >-\n"
        "  Keep the app running and watch it.\n"
        "  Delegate feature work to sub-agents.\n---\nbody",
        encoding="utf-8",
    )
    index = skills_index(proj, include_global=False)
    assert (
        "- live-monitor-flow: Keep the app running and watch it. "
        "Delegate feature work to sub-agents."
    ) in index
    assert ">-" not in index


# ─── AGENTS.local.md layering, .fluid override, skill/command precedence ─────


def test_agents_local_layers_after_agents_md(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "AGENTS.md").write_text("shared rules", encoding="utf-8")
    (proj / "AGENTS.local.md").write_text("personal rules", encoding="utf-8")
    (proj / ".fluid").mkdir()
    (proj / ".fluid" / "AGENTS.md").write_text("dot shared", encoding="utf-8")
    (proj / ".fluid" / "AGENTS.local.md").write_text("dot personal", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert (
        stack.index("shared rules")
        < stack.index("personal rules")
        < stack.index("dot shared")
        < stack.index("dot personal")
    )


def test_agents_override_leaves_the_local_file_in_place(tmp_path) -> None:
    proj = _mk_project(tmp_path)
    (proj / "AGENTS.md").write_text("replaced", encoding="utf-8")
    (proj / "AGENTS.override.md").write_text("override body", encoding="utf-8")
    (proj / "AGENTS.local.md").write_text("still personal", encoding="utf-8")

    stack = build_instruction_stack(proj, include_global=False)
    assert stack.index("override body") < stack.index("still personal")
    assert "replaced" not in stack


def _skill(root, name: str, note: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {note}\n---\nbody {note}", encoding="utf-8"
    )


def test_project_skill_shadows_global_and_fluid_beats_agents(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    _set_home(monkeypatch, home)
    _skill(home / ".fluid" / "skills" / "dup", "dup", "global")
    _skill(home / ".fluid" / "skills" / "global-only", "global-only", "home")
    proj = _mk_project(tmp_path / "proj")
    _skill(proj / ".agents" / "skills" / "dup", "dup", "root agents")
    _skill(proj / ".fluid" / "skills" / "dup", "dup", "root fluid")
    child = proj / "child"
    _skill(child / ".agents" / "skills" / "dup", "dup", "nearest")

    at_root = {s.name: s for s in discover_skills(proj)}
    assert at_root["dup"].description == "root fluid"
    assert at_root["dup"].scope == "project"
    assert at_root["global-only"].scope == "global"
    assert [s.name for s in discover_skills(proj)] == ["dup", "global-only"]

    at_child = {s.name: s for s in discover_skills(child)}
    assert at_child["dup"].description == "nearest"
    assert {s.name: s.description for s in discover_skills(child, include_project=False)} == {
        "dup": "global", "global-only": "home",
    }


async def test_skill_builtin_loads_the_project_body_over_the_global_one(tmp_path, monkeypatch) -> None:
    from fluid.tools.builtins.skill import handler
    from fluid.tools.registry import ToolCtx

    home = tmp_path / "home"
    _set_home(monkeypatch, home)
    _skill(home / ".fluid" / "skills" / "dup", "dup", "global")
    proj = _mk_project(tmp_path / "proj")
    _skill(proj / ".fluid" / "skills" / "dup", "dup", "project")

    outcome = await handler({"name": "dup"}, ToolCtx(cwd=str(proj)))
    assert "body project" in outcome.text
    assert "body global" not in outcome.text


def test_command_precedence_mirrors_skills(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    _set_home(monkeypatch, home)
    (home / ".fluid" / "commands").mkdir(parents=True)
    (home / ".fluid" / "commands" / "dup.md").write_text("global", encoding="utf-8")
    (home / ".fluid" / "commands" / "only-global.md").write_text("home", encoding="utf-8")
    proj = _mk_project(tmp_path / "proj")
    for tree, text in ((".agents", "root agents"), (".fluid", "root fluid")):
        (proj / tree / "commands").mkdir(parents=True)
        (proj / tree / "commands" / "dup.md").write_text(text, encoding="utf-8")
    child = proj / "child"
    (child / ".agents" / "commands").mkdir(parents=True)
    (child / ".agents" / "commands" / "dup.md").write_text("nearest", encoding="utf-8")

    by_name = {c.name: c for c in discover_commands(proj)}
    assert Path(by_name["dup"].path).read_text(encoding="utf-8") == "root fluid"
    assert by_name["only-global"].scope == "global"
    assert [c.name for c in discover_commands(proj)] == ["dup", "only-global"]
    nearest = next(c for c in discover_commands(child) if c.name == "dup")
    assert Path(nearest.path).read_text(encoding="utf-8") == "nearest"
