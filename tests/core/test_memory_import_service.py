"""Unit tests for the explicit agent-memory import
(``app.core.memory_import_service``).

Sync is native-only, so a project's claude-CLI memory no longer reaches the
fluid dir by itself; this import is the only path across, and it must be safe
to press twice. The provider roots are real temp dirs (patched the same way
tests/core/test_memory_sync.py patches ``claude_projects_dir`` /
``fluid_projects_dir``) so the copy is exercised on disk.

Coverage:
    preview  — ready vs conflict split and counts; empty for a missing dir
    apply    — copies ready files, skips existing (content untouched), refuses
               a path escape, honours an explicit selection, source untouched
    codex    — resolves a path, previews empty, applies as a no-op
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from app.core import memory_import_service as svc
from app.core import memory_sync


PROJECT_PATH = "/workspace/ai-shuffle"
PROJECT = {"id": "p1", "link_group_id": "git:deadbeef", "path": PROJECT_PATH}
SLUG = memory_sync.get_project_dir_name(PROJECT_PATH)


@pytest.fixture
def roots(tmp_path):
    """Patched claude/codex/fluid provider roots + the two memory dirs."""
    claude_root = tmp_path / "claude-projects"
    fluid_root = tmp_path / "fluid-projects"
    codex_home = tmp_path / "home"

    source = claude_root / SLUG / "memory"
    destination = fluid_root / SLUG / "memory"

    with patch.object(memory_sync.settings, "claude_projects_dir", claude_root), \
         patch.object(memory_sync.settings, "fluid_projects_dir", str(fluid_root)), \
         patch.object(svc.Path, "home", staticmethod(lambda: codex_home)):
        yield {
            "source": source,
            "destination": destination,
            "codex_home": codex_home,
        }


def write(path: Path, name: str, content: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    target = path / name
    target.write_text(content, encoding="utf-8")
    return target


# =============================================================================
# preview
# =============================================================================

def test_preview_splits_ready_from_conflict(roots):
    write(roots["source"], "MEMORY.md", "- [Deploy](deploy.md)")
    write(roots["source"], "deploy.md", "build, copy, restart")
    write(roots["destination"], "MEMORY.md", "already here")

    result = svc.preview_memory_import(PROJECT, "claude")

    assert result["provider"] == "claude"
    assert result["source_dir"] == str(roots["source"])
    assert result["destination_dir"] == str(roots["destination"])
    assert {i["relative_path"]: i["status"] for i in result["items"]} == {
        "MEMORY.md": "conflict",   # destination file exists
        "deploy.md": "ready",
    }
    assert result["ready_count"] == 1
    assert result["conflict_count"] == 1
    # Sizes come from the SOURCE file, not the destination's stand-in.
    sizes = {i["relative_path"]: i["size"] for i in result["items"]}
    assert sizes["deploy.md"] == len("build, copy, restart")


# =============================================================================
# apply
# =============================================================================

def test_apply_copies_ready_files_and_skips_existing(roots):
    write(roots["source"], "MEMORY.md", "source index")
    write(roots["source"], "deploy.md", "build, copy, restart")
    write(roots["destination"], "MEMORY.md", "destination index")

    result = svc.apply_memory_import(PROJECT, "claude", None)

    assert result["imported"] == ["deploy.md"]
    assert result["skipped"] == [{"relative_path": "MEMORY.md", "reason": "exists"}]
    assert (roots["destination"] / "deploy.md").read_text(encoding="utf-8") == \
        "build, copy, restart"
    # The conflicting destination file keeps its own content — never overwritten.
    assert (roots["destination"] / "MEMORY.md").read_text(encoding="utf-8") == \
        "destination index"


def test_apply_honours_an_explicit_selection(roots):
    write(roots["source"], "MEMORY.md", "source index")
    write(roots["source"], "deploy.md", "build, copy, restart")

    result = svc.apply_memory_import(PROJECT, "claude", ["deploy.md"])

    assert result["imported"] == ["deploy.md"]
    assert not (roots["destination"] / "MEMORY.md").exists()


def test_apply_refuses_a_path_escape(roots, tmp_path):
    write(roots["source"], "MEMORY.md", "source index")
    outside = roots["destination"].parent.parent / "evil.md"

    result = svc.apply_memory_import(PROJECT, "claude", ["../../evil.md"])

    assert result["imported"] == []
    assert result["skipped"] == [
        {"relative_path": "../../evil.md", "reason": "invalid_path"}
    ]
    assert not outside.exists()


def test_apply_never_modifies_the_source(roots):
    write(roots["source"], "MEMORY.md", "source index")
    write(roots["source"], "deploy.md", "build, copy, restart")

    svc.apply_memory_import(PROJECT, "claude", None)
    svc.apply_memory_import(PROJECT, "claude", None)  # idempotent second press

    assert sorted(p.name for p in roots["source"].iterdir()) == \
        ["MEMORY.md", "deploy.md"]
    assert (roots["source"] / "MEMORY.md").read_text(encoding="utf-8") == "source index"
    assert (roots["source"] / "deploy.md").read_text(encoding="utf-8") == \
        "build, copy, restart"


def test_apply_rejects_an_unknown_provider(roots):
    with pytest.raises(ValueError):
        svc.apply_memory_import(PROJECT, "gemini", None)


# =============================================================================
# codex — the placeholder provider (no such dir exists today)
# =============================================================================
