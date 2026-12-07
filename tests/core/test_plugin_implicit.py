"""Tests for implicit plugins: exposing skills from a marketplace-less git repo.

When a user adds a git repo that has no `.claude-plugin/marketplace.json` but does
carry skills/commands/agents (e.g. remotion, whose skills live in `.agents/skills`
symlinked from `.claude/skills`), the whole repo is treated as a single implicit
plugin so it appears in the Available tab, installs, and its skills surface as
`/<repo>:<skill>` in chat.
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from app.core.plugin_models import PluginScope
from app.core.plugin_service import PluginService
from app.core.plugin_updates import check_for_updates


def _symlinks_supported() -> bool:
    """Probe whether this process can create symlinks.

    On Windows, os.symlink raises OSError (WinError 1314) unless Developer Mode
    is on or the process is elevated. Detect the capability by actually trying to
    create one in a throwaway temp dir so the symlink-dependent tests skip with a
    clear reason on unprivileged runners instead of failing (issue #620).
    """
    try:
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, "probe_link")
            os.symlink(os.path.join(d, "probe_target"), link)
            os.remove(link)
        return True
    except (OSError, NotImplementedError, AttributeError):
        return False


_SYMLINKS_SUPPORTED = _symlinks_supported()
_requires_symlinks = pytest.mark.skipif(
    not _SYMLINKS_SUPPORTED,
    reason="symlink creation requires Developer Mode or admin privileges on this platform",
)


@pytest.fixture
def svc(tmp_path, monkeypatch):
    """A PluginService whose Fluid dir is an isolated temp directory."""
    fluid_dir = tmp_path / "fluid"
    fluid_dir.mkdir()
    monkeypatch.setattr("app.core.plugin_service._get_fluid_dir", lambda: fluid_dir)
    return PluginService()


def test_user_scope_points_at_fluid_home(svc, tmp_path):
    """USER-scope installs and enablement write under ~/.fluid, not ~/.claude."""
    assert svc.PLUGINS_DIR == tmp_path / "fluid" / "plugins"
    assert svc.SETTINGS_FILE == tmp_path / "fluid" / "settings.json"
    assert svc.FLUID_DIR == tmp_path / "fluid"


def test_local_and_project_scopes_use_fluid_paths(tmp_path, monkeypatch):
    """LOCAL installs under .fluid/plugins; enablement never touches .claude."""
    fluid_dir = tmp_path / "fluid"
    fluid_dir.mkdir()
    monkeypatch.setattr("app.core.plugin_service._get_fluid_dir", lambda: fluid_dir)
    project = tmp_path / "proj"
    project.mkdir()
    svc = PluginService(project_dir=project)

    assert svc.LOCAL_PLUGINS_DIR == project / ".fluid" / "plugins"
    assert svc.PROJECT_PLUGINS_DIR == project / "plugins"
    assert svc._get_project_settings_file(PluginScope.LOCAL) == project / ".fluid" / "settings.local.json"
    assert svc._get_project_settings_file(PluginScope.PROJECT) == project / ".fluid" / "settings.json"

    svc.enable_project_plugin("foo@project-local")
    svc.enable_project_plugin("bar@project-project")
    assert (project / ".fluid" / "settings.local.json").is_file()
    assert (project / ".fluid" / "settings.json").is_file()
    assert not (project / ".claude" / "settings.json").exists()


def _register_marketplace(service: PluginService, name: str) -> Path:
    """Create a fake cloned marketplace dir and register it. Returns the clone path."""
    clone = service.MARKETPLACES_DIR / name
    clone.mkdir(parents=True, exist_ok=True)
    data = service._read_json_file(service.MARKETPLACES_FILE, {})
    data[name] = {
        "source": {"source": "git", "url": f"https://github.com/test/{name}.git"},
        "installLocation": str(clone),
        "lastUpdated": "2026-01-01T00:00:00Z",
    }
    service._write_json_file(service.MARKETPLACES_FILE, data)
    return clone


def _write_skill(skills_dir: Path, name: str, description: str = "A test skill") -> Path:
    d = skills_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nBody.\n", encoding="utf-8"
    )
    return d


def test_available_synthesizes_implicit_plugin_from_dot_claude_skills(svc):
    clone = _register_marketplace(svc, "remotion")
    _write_skill(clone / ".claude" / "skills", "foo")

    available = svc.get_available_plugins()
    entry = next((p for p in available if p.id == "remotion@remotion"), None)

    assert entry is not None
    assert entry.name == "remotion"
    assert entry.marketplace == "remotion"
    assert entry.marketplace_path == str(clone)
    assert entry.has_skills is True
    assert entry.has_commands is False
    assert entry.has_agents is False
    # Auto-executing components are never adopted from an implicit plugin.
    assert entry.has_hooks is False
    assert entry.has_mcp is False
    assert entry.installed is False


def test_available_detects_root_and_agents_skill_locations(svc):
    """skills/ at the repo root and under .agents/ are both recognized."""
    root_clone = _register_marketplace(svc, "rootrepo")
    _write_skill(root_clone / "skills", "one")

    agents_clone = _register_marketplace(svc, "agentsrepo")
    _write_skill(agents_clone / ".agents" / "skills", "two")

    available = {p.id: p for p in svc.get_available_plugins()}
    assert available["rootrepo@rootrepo"].has_skills is True
    assert available["agentsrepo@agentsrepo"].has_skills is True


def test_empty_repo_contributes_no_plugin(svc):
    """A repo with no skills/commands/agents (or an empty skills dir) yields nothing."""
    clone = _register_marketplace(svc, "emptyrepo")
    (clone / "README.md").write_text("# Empty\n", encoding="utf-8")
    # A skills dir that exists but holds no SKILL.md must not conjure a plugin.
    (clone / ".claude" / "skills").mkdir(parents=True)

    available = svc.get_available_plugins()
    assert all(p.id != "emptyrepo@emptyrepo" for p in available)


@_requires_symlinks
def test_install_materializes_symlinked_skills_as_real_files(svc):
    """remotion layout: real skill under .agents/skills symlinked from .claude/skills."""
    clone = _register_marketplace(svc, "remotion")
    _write_skill(clone / ".agents" / "skills", "foo")
    claude_skills = clone / ".claude" / "skills"
    claude_skills.mkdir(parents=True)
    # A directory link with native separators, as git makes one on checkout:
    # Windows does not resolve "/" in a relative link, and a link made as a
    # file link never opens as a directory.
    os.symlink(os.path.join("..", "..", ".agents", "skills", "foo"), claude_skills / "foo",
               target_is_directory=True)

    info = svc.install_plugin("remotion@remotion")

    assert info.id == "remotion@remotion"
    assert info.enabled is True
    assert info.has_skills is True

    # Install record marks it implicit and points at a real cache dir.
    installed = svc._read_json_file(svc.INSTALLED_FILE, {})
    record = installed["plugins"]["remotion@remotion"][0]
    assert record["implicit"] is True
    install_path = Path(record["installPath"])
    assert install_path.is_dir()

    # Symlinked skill is materialized as a real file, not a symlink.
    materialized = install_path / "skills" / "foo" / "SKILL.md"
    assert materialized.is_file()
    assert not materialized.is_symlink()
    assert not (install_path / "skills" / "foo").is_symlink()


def test_installed_implicit_plugin_drops_off_available(svc):
    clone = _register_marketplace(svc, "remotion")
    _write_skill(clone / ".claude" / "skills", "foo")

    svc.install_plugin("remotion@remotion")
    entry = next(
        (p for p in svc.get_available_plugins() if p.id == "remotion@remotion"), None
    )
    assert entry is not None
    assert entry.installed is True
    assert entry.enabled is True


def test_get_plugin_details_lists_implicit_skills(svc):
    clone = _register_marketplace(svc, "remotion")
    _write_skill(clone / ".claude" / "skills", "foo")
    _write_skill(clone / ".claude" / "skills", "bar")

    svc.install_plugin("remotion@remotion")
    details = svc.get_plugin_details("remotion@remotion")

    assert details is not None
    assert sorted(details.skills) == ["bar", "foo"]
    assert details.has_skills is True


def test_available_details_lists_skills_before_install(svc):
    """Pre-install details view finds skills under .claude/ too, not just root skills/."""
    clone = _register_marketplace(svc, "remotion")
    _write_skill(clone / ".claude" / "skills", "foo")

    details = svc.get_available_plugin_details("remotion@remotion")
    assert details is not None
    assert details.skills == ["foo"]


def test_check_for_updates_implicit_plugin_only_when_content_changes(svc):
    clone = _register_marketplace(svc, "remotion")
    _write_skill(clone / ".claude" / "skills", "foo")
    svc.install_plugin("remotion@remotion")

    updates = check_for_updates(svc)
    assert all(u.plugin_id != "remotion@remotion" for u in updates)
    _write_skill(clone / ".claude" / "skills", "foo", "Changed upstream")
    assert [u.plugin_id for u in check_for_updates(svc)] == ["remotion@remotion"]


@_requires_symlinks
def test_install_ignores_dangling_symlink_skill(svc):
    clone = _register_marketplace(svc, "remotion")
    skills = clone / ".claude" / "skills"
    _write_skill(skills, "foo")
    os.symlink("does-not-exist", skills / "broken")  # dangling symlink

    info = svc.install_plugin("remotion@remotion")
    install_path = Path(info.install_path)

    assert (install_path / "skills" / "foo" / "SKILL.md").is_file()
    assert not (install_path / "skills" / "broken").exists()


def test_a_plugin_a_catalog_free_source_does_not_list_is_a_permanent_miss(svc):
    """``unslop@community`` from a bare skill repo named "community": not listed, so not temporary."""
    from app.core.plugin_install import PluginNotInMarketplace

    clone = _register_marketplace(svc, "community")
    (clone / "SKILL.md").write_text("---\nname: unslop\ndescription: x\n---\n", encoding="utf-8")
    _commit(clone)
    with pytest.raises(PluginNotInMarketplace) as raised:
        svc.install_plugin("unslop@community")
    assert isinstance(raised.value, ValueError)  # callers that catch ValueError keep working
    assert (raised.value.marketplace_id, raised.value.listed) == ("community", ())
    assert str(raised.value) == "Plugin not found in marketplace: unslop"


def test_a_project_install_of_an_unlisted_plugin_is_the_same_permanent_miss(svc, tmp_path):
    """Installing to a project reports the same typed miss as the user-scope install."""
    from app.core.plugin_install import PluginNotInMarketplace

    clone = _register_marketplace(svc, "community")
    (clone / "SKILL.md").write_text("---\nname: unslop\ndescription: x\n---\n", encoding="utf-8")
    _commit(clone)
    project = tmp_path / "proj"
    project.mkdir()
    with pytest.raises(PluginNotInMarketplace) as raised:
        PluginService(project_dir=project).install_plugin_to_project("unslop@community", PluginScope.LOCAL)
    assert (raised.value.marketplace_id, raised.value.listed) == ("community", ())
    assert str(raised.value) == "Plugin not found in marketplace: unslop"
    assert not (project / ".fluid" / "plugins").exists()  # refused before anything is written


def test_a_project_install_after_a_failed_refresh_is_not_a_permanent_miss(svc, tmp_path):
    from app.core.plugin_install import PluginNotInMarketplace

    clone = _register_marketplace(svc, "community")
    (clone / "SKILL.md").write_text("---\nname: unslop\ndescription: x\n---\n", encoding="utf-8")
    _commit(clone)
    data = svc._read_json_file(svc.MARKETPLACES_FILE, {})
    data["community"]["syncError"] = "the download failed; check your connection and source URL"
    svc._write_json_file(svc.MARKETPLACES_FILE, data)
    project = tmp_path / "proj"
    project.mkdir()
    with pytest.raises(ValueError, match="Plugin not found in marketplace") as raised:
        PluginService(project_dir=project).install_plugin_to_project("unslop@community", PluginScope.LOCAL)
    assert not isinstance(raised.value, PluginNotInMarketplace)


def test_a_project_install_from_a_missing_local_folder_is_not_a_permanent_miss(svc, tmp_path):
    """A registered folder source that was moved or unmounted cannot prove the plugin is unlisted."""
    from app.core.plugin_install import PluginNotInMarketplace

    data = svc._read_json_file(svc.MARKETPLACES_FILE, {})
    data["local"] = {
        "source": {"source": "directory", "path": str(tmp_path / "gone")},
        "installLocation": str(tmp_path / "gone"),
        "lastUpdated": "2026-01-01T00:00:00Z",
    }
    svc._write_json_file(svc.MARKETPLACES_FILE, data)
    project = tmp_path / "proj"
    project.mkdir()
    with pytest.raises(ValueError, match="Plugin not found in marketplace") as raised:
        PluginService(project_dir=project).install_plugin_to_project("unslop@local", PluginScope.LOCAL)
    assert not isinstance(raised.value, PluginNotInMarketplace)


def test_auto_update_leaves_alone_a_plugin_its_marketplace_stopped_listing(svc, monkeypatch):
    """Scheduled updates never retry a plugin the catalog no longer lists (the sync path's root cause)."""
    from app.core.plugin_models import AutoUpdateSettings

    clone = _register_marketplace(svc, "community")
    (clone / "unslop" / ".claude-plugin").mkdir(parents=True)
    (clone / "unslop" / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "unslop", "version": "1.0.0"}), encoding="utf-8")
    _write_skill(clone / "unslop" / "skills", "unslop")
    catalog = clone / ".claude-plugin" / "marketplace.json"
    catalog.parent.mkdir()
    catalog.write_text(json.dumps({"name": "community", "plugins": [{"name": "unslop", "source": "./unslop"}]}),
                       encoding="utf-8")
    _commit(clone)
    svc.install_plugin("unslop@community")
    catalog.write_text(json.dumps({"name": "community", "plugins": []}), encoding="utf-8")
    _write_skill(clone / "unslop" / "skills", "unslop", "Changed upstream")

    attempts = []
    monkeypatch.setattr(svc, "sync_all_marketplaces", lambda: {"community": True})
    monkeypatch.setattr(svc, "update_plugin", lambda plugin_id, **kw: attempts.append(plugin_id))
    svc.save_auto_update_settings(AutoUpdateSettings(
        enabled=True, auto_sync_marketplaces=True, auto_update_plugins=True,
    ))
    summary = svc.run_auto_update()
    assert attempts == []
    assert (summary["errors"], summary["updates_available"], summary["updated_plugins"]) == ([], [], [])


def _commit(repo: Path) -> None:
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)


def _unsure_miss(svc, plugin_id: str) -> None:
    """A plain miss (retried soon), not a confirmed permanent one."""
    from app.core.plugin_install import PluginNotInMarketplace

    with pytest.raises(ValueError, match="Plugin not found in marketplace") as raised:
        svc.install_plugin(plugin_id)
    assert not isinstance(raised.value, PluginNotInMarketplace)


def test_an_unreadable_catalog_is_not_a_permanent_miss(svc):
    clone = _register_marketplace(svc, "community")
    (clone / ".claude-plugin").mkdir()
    (clone / ".claude-plugin" / "marketplace.json").write_text('{"plugins": [', encoding="utf-8")
    _unsure_miss(svc, "unslop@community")


def test_a_failed_refresh_is_not_a_permanent_miss(svc):
    clone = _register_marketplace(svc, "community")
    (clone / "SKILL.md").write_text("---\nname: unslop\ndescription: x\n---\n", encoding="utf-8")
    _commit(clone)
    data = svc._read_json_file(svc.MARKETPLACES_FILE, {})
    data["community"]["syncError"] = "the download failed; check your connection and source URL"
    svc._write_json_file(svc.MARKETPLACES_FILE, data)
    _unsure_miss(svc, "unslop@community")


def test_a_download_missing_its_committed_catalog_is_not_a_permanent_miss(svc):
    clone = _register_marketplace(svc, "community")
    (clone / ".claude-plugin").mkdir()
    (clone / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "community", "plugins": [{"name": "unslop", "source": "./unslop"}]}),
        encoding="utf-8")
    _commit(clone)
    (clone / ".claude-plugin" / "marketplace.json").unlink()  # an interrupted checkout
    _unsure_miss(svc, "unslop@community")


def test_a_catalog_whose_plugins_is_not_a_list_is_not_a_permanent_miss(svc):
    clone = _register_marketplace(svc, "community")
    (clone / ".agents" / "plugins").mkdir(parents=True)
    (clone / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps({"name": "community", "plugins": {}}), encoding="utf-8")
    _commit(clone)
    _unsure_miss(svc, "unslop@community")


def test_a_claude_managed_copy_without_its_catalog_is_not_a_permanent_miss(svc):
    clone = _register_marketplace(svc, "community")
    (clone / ".gcs-sha").write_text("abc123", encoding="utf-8")  # catalog lost
    _unsure_miss(svc, "unslop@community")


def test_a_missing_preferred_catalog_is_not_hidden_by_its_fallback(svc):
    clone = _register_marketplace(svc, "community")
    (clone / ".claude-plugin").mkdir()
    (clone / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "community", "plugins": [{"name": "unslop", "source": "./unslop"}]}),
        encoding="utf-8")
    (clone / ".agents" / "plugins").mkdir(parents=True)
    (clone / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps({"name": "community", "plugins": [{"name": "other", "source": {"path": "other"}}]}),
        encoding="utf-8")
    _commit(clone)
    (clone / ".claude-plugin" / "marketplace.json").unlink()  # an interrupted checkout
    _unsure_miss(svc, "unslop@community")


def test_a_plugin_listed_with_an_unsupported_source_is_not_a_permanent_miss(svc):
    clone = _register_marketplace(svc, "community")
    (clone / ".agents" / "plugins").mkdir(parents=True)
    (clone / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps({"name": "community", "plugins": [{"name": "unslop", "source": {"package": "unslop"}}]}),
        encoding="utf-8")
    _commit(clone)
    _unsure_miss(svc, "unslop@community")
