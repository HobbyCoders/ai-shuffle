"""Workspace file browser routes stay inside the workspace root.

``app.api.workspace_files`` lists, downloads, creates, renames and deletes
paths taken straight from the query string, so every route must refuse ``..``
traversal and symlinks that point out of the workspace, and the delete route
must never remove the workspace root itself. Deleting or renaming a link acts
on the link, never on what it points to.
"""
import os
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PREFIX = "/api/v1/workspace"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """The workspace router alone, rooted at ``tmp_path/workspace``.

    A sibling ``outside`` directory holds a file the routes must never reach.
    """
    from app.api.auth import require_auth
    from app.api.workspace_files import router
    from app.core import config

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    (workspace / "docs").mkdir()
    (workspace / "docs" / "readme.md").write_text("hello")

    monkeypatch.setattr(config.settings, "workspace_dir", workspace)
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", workspace)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-session-token"
    with TestClient(app) as client:
        yield client, workspace.resolve(), outside.resolve()


# ---------------------------------------------------------------------------
# Traversal is refused on every route
# ---------------------------------------------------------------------------

def test_list_refuses_parent_traversal(ws):
    client, _, _ = ws
    response = client.get(f"{PREFIX}/files", params={"path": "../outside"})
    assert response.status_code == 400
    assert "escapes workspace" in response.json()["detail"]


def test_download_refuses_parent_traversal(ws):
    client, _, _ = ws
    response = client.get(f"{PREFIX}/files/download", params={"path": "docs/../../outside/secret.txt"})
    assert response.status_code == 400
    assert "top secret" not in response.text


def test_download_refuses_absolute_path(ws):
    client, _, outside = ws
    response = client.get(f"{PREFIX}/files/download", params={"path": str(outside / "secret.txt")})
    assert response.status_code == 400
    assert "top secret" not in response.text


def test_download_refuses_symlink_out_of_workspace(ws, requires_symlinks):
    client, workspace, outside = ws
    (workspace / "escape").symlink_to(outside / "secret.txt")
    response = client.get(f"{PREFIX}/files/download", params={"path": "escape"})
    assert response.status_code == 400
    assert "top secret" not in response.text


def test_list_refuses_symlinked_directory_out_of_workspace(ws, requires_symlinks):
    client, workspace, outside = ws
    (workspace / "linkdir").symlink_to(outside, target_is_directory=True)
    response = client.get(f"{PREFIX}/files", params={"path": "linkdir"})
    assert response.status_code == 400


def test_create_folder_refuses_traversal_in_parent_and_name(ws):
    client, _, outside = ws
    assert client.post(f"{PREFIX}/files/folder", params={"path": "../outside"},
                       json={"name": "planted"}).status_code == 400
    assert client.post(f"{PREFIX}/files/folder", json={"name": ".."}).status_code == 400
    assert not (outside / "planted").exists()


@pytest.mark.parametrize("name", ["", "   ", "a/b", "a\\b", "../x"])
def test_create_folder_rejects_names_with_separators(ws, name):
    client, workspace, _ = ws
    response = client.post(f"{PREFIX}/files/folder", json={"name": name})
    assert response.status_code == 400
    assert sorted(p.name for p in workspace.iterdir()) == ["docs"]


def test_rename_refuses_traversal_source(ws):
    client, _, outside = ws
    response = client.put(f"{PREFIX}/files/rename", params={"path": "../outside/secret.txt"},
                          json={"new_name": "stolen.txt"})
    assert response.status_code == 400
    assert (outside / "secret.txt").exists()


@pytest.mark.parametrize("new_name", ["../moved.md", "sub/moved.md", "..\\moved.md", "  "])
def test_rename_rejects_target_names_that_leave_the_directory(ws, new_name):
    client, workspace, _ = ws
    response = client.put(f"{PREFIX}/files/rename", params={"path": "docs/readme.md"},
                          json={"new_name": new_name})
    assert response.status_code == 400
    assert (workspace / "docs" / "readme.md").exists()


def test_delete_refuses_traversal(ws):
    client, _, outside = ws
    response = client.delete(f"{PREFIX}/files", params={"path": "../outside/secret.txt"})
    assert response.status_code == 400
    assert (outside / "secret.txt").exists()


def test_delete_refuses_symlink_out_of_workspace(ws, requires_symlinks):
    client, workspace, outside = ws
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    response = client.delete(f"{PREFIX}/files", params={"path": "escape"})
    assert response.status_code == 400
    assert (outside / "secret.txt").exists()


@pytest.mark.parametrize("path", ["", ".", "./"])
def test_delete_never_removes_the_workspace_root(ws, path):
    client, workspace, _ = ws
    response = client.delete(f"{PREFIX}/files", params={"path": path})
    assert response.status_code == 400
    assert "workspace root" in response.json()["detail"]
    assert (workspace / "docs" / "readme.md").exists()


# ---------------------------------------------------------------------------
# Delete and rename act on a link itself, never on its target
# ---------------------------------------------------------------------------

@pytest.fixture
def links(ws, requires_symlinks):
    """``real/keep.txt``, plus ``alias -> real`` and ``docs/link.txt -> ../real/keep.txt``."""
    client, workspace, outside = ws
    (workspace / "real").mkdir()
    (workspace / "real" / "keep.txt").write_text("keep")
    (workspace / "alias").symlink_to(workspace / "real", target_is_directory=True)
    (workspace / "docs" / "link.txt").symlink_to(os.path.join("..", "real", "keep.txt"))
    return client, workspace, outside


@pytest.mark.parametrize("path", ["alias", "alias/", "docs/link.txt", "docs/../alias"])
def test_delete_removes_the_link_not_its_target(links, path):
    client, workspace, _ = links
    response = client.delete(f"{PREFIX}/files", params={"path": path})
    assert response.status_code == 200
    assert not (workspace / path).is_symlink()
    assert (workspace / "real" / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize("path, new_path, kind", [
    ("alias", "renamed", "directory"),
    ("docs/link.txt", "docs/moved.txt", "file"),
])
def test_rename_renames_the_link_not_its_target(links, path, new_path, kind):
    client, workspace, _ = links
    name = new_path.rpartition("/")[2]
    response = client.put(f"{PREFIX}/files/rename", params={"path": path}, json={"new_name": name})
    assert response.status_code == 200
    assert response.json() == {"name": name, "path": new_path, "type": kind}
    assert not (workspace / path).is_symlink()
    assert (workspace / new_path).is_symlink()
    assert (workspace / "real" / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize("operation", ["delete", "rename"])
@pytest.mark.parametrize("path", ["broken/../alias", "missing/../alias", "broken/../chain"])
def test_link_reached_past_a_missing_folder_is_not_followed(links, path, operation):
    """The OS cannot probe such a path as written, though it resolves."""
    client, workspace, _ = links
    (workspace / "broken").symlink_to(workspace / "gone")
    (workspace / "chain").symlink_to("alias", target_is_directory=True)
    if operation == "delete":
        response = client.delete(f"{PREFIX}/files", params={"path": path})
    else:
        response = client.put(f"{PREFIX}/files/rename", params={"path": path}, json={"new_name": "renamed"})
    assert response.status_code == 200
    assert (workspace / "real" / "keep.txt").read_text() == "keep"
    assert not (workspace / path.rpartition("/")[2]).is_symlink()
    assert (workspace / "renamed").is_symlink() == (operation == "rename")


def test_link_that_disappears_midway_never_selects_its_target(links, monkeypatch):
    """A link probe that misses must not hand back what the link pointed to."""
    _, workspace, _ = links
    import app.api.workspace_files as mod
    monkeypatch.setattr(mod, "is_link", lambda path: False)
    assert mod.validate_workspace_entry("alias") == workspace / "alias"


def test_plain_entries_and_dotdot_in_the_middle_still_work(links):
    client, workspace, _ = links
    (workspace / "docs" / "sub").mkdir()
    (workspace / "docs" / "sub" / "a.txt").write_text("a")
    assert client.delete(f"{PREFIX}/files", params={"path": "docs/sub/../readme.md"}).status_code == 200
    assert not (workspace / "docs" / "readme.md").exists()
    assert client.delete(f"{PREFIX}/files", params={"path": "docs/sub/"}).status_code == 200
    assert not (workspace / "docs" / "sub").exists() and (workspace / "docs").is_dir()
    for path in ("docs/../../workspace", str(workspace)):
        assert client.delete(f"{PREFIX}/files", params={"path": path}).status_code == 400, path
    assert (workspace / "real" / "keep.txt").read_text() == "keep"


@pytest.mark.parametrize("operation", ["delete", "rename"])
@pytest.mark.parametrize("path", [
    "alias/sub/..", "alias/missing/..", "alias/..", "docs/..", "..", "alias/sub/../", "alias/sub/../.",
])
def test_path_ending_in_dotdot_is_refused(links, path, operation):
    """It names whatever folder it resolves to, which can be a link's target."""
    client, workspace, _ = links
    (workspace / "real" / "sub").mkdir()
    before = sorted(str(p) for p in workspace.rglob("*"))
    if operation == "delete":
        response = client.delete(f"{PREFIX}/files", params={"path": path})
    else:
        response = client.put(f"{PREFIX}/files/rename", params={"path": path}, json={"new_name": "taken"})
    assert response.status_code == 400
    assert response.json()["detail"] == 'Path cannot end in ".."'
    assert sorted(str(p) for p in workspace.rglob("*")) == before


@pytest.mark.skipif(os.name != "nt", reason="Win32 name aliases")
@pytest.mark.parametrize("path", ["...", "docs.", "docs ", "docs/...", "docs::$INDEX_ALLOCATION"])
def test_windows_name_aliases_are_refused(ws, path):
    """Windows strips trailing dots and spaces, so ``...`` is the workspace itself."""
    client, workspace, _ = ws
    assert client.delete(f"{PREFIX}/files", params={"path": path}).status_code == 400
    assert client.put(f"{PREFIX}/files/rename", params={"path": path},
                      json={"new_name": "taken"}).status_code == 400
    assert (workspace / "docs" / "readme.md").read_text() == "hello"


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive names")
def test_windows_case_differences_reach_the_same_entry(links):
    client, workspace, _ = links
    assert client.delete(f"{PREFIX}/files", params={"path": "ALIAS"}).status_code == 200
    assert not (workspace / "alias").is_symlink()
    assert (workspace / "real" / "keep.txt").read_text() == "keep"
    assert client.delete(f"{PREFIX}/files", params={"path": "DOCS/README.MD"}).status_code == 200
    assert not (workspace / "docs" / "readme.md").exists()
    assert client.delete(f"{PREFIX}/files", params={"path": str(workspace).upper()}).status_code == 400
    assert (workspace / "docs").is_dir()


def test_paths_through_a_linked_folder_still_reach_the_real_entry(links):
    client, workspace, _ = links
    assert client.delete(f"{PREFIX}/files", params={"path": "alias/keep.txt"}).status_code == 200
    assert (workspace / "alias").is_symlink() and (workspace / "real").is_dir()
    assert not (workspace / "real" / "keep.txt").exists()


def test_dangling_link_can_be_renamed_and_deleted(links):
    client, workspace, _ = links
    (workspace / "broken").symlink_to(workspace / "gone")
    assert client.put(f"{PREFIX}/files/rename", params={"path": "broken"},
                      json={"new_name": "still-broken"}).status_code == 200
    assert (workspace / "still-broken").is_symlink() and not (workspace / "broken").is_symlink()
    assert client.delete(f"{PREFIX}/files", params={"path": "still-broken"}).status_code == 200
    assert not (workspace / "still-broken").is_symlink()


def test_rename_does_not_replace_a_dangling_link(links):
    client, workspace, _ = links
    (workspace / "docs" / "broken.md").symlink_to(workspace / "gone")
    response = client.put(f"{PREFIX}/files/rename", params={"path": "docs/readme.md"},
                          json={"new_name": "broken.md"})
    assert response.status_code == 409
    assert (workspace / "docs" / "broken.md").is_symlink()
    assert (workspace / "docs" / "readme.md").read_text() == "hello"


def test_delete_of_a_link_to_the_workspace_root_removes_only_the_link(links):
    client, workspace, _ = links
    (workspace / "docs" / "up").symlink_to(workspace, target_is_directory=True)
    assert client.delete(f"{PREFIX}/files", params={"path": "docs/up"}).status_code == 200
    assert not (workspace / "docs" / "up").is_symlink()
    assert (workspace / "real" / "keep.txt").exists()


def test_links_that_live_outside_the_workspace_are_refused(links):
    """A link outside is not ours to touch, even when it points back inside."""
    client, workspace, outside = links
    (outside / "back").symlink_to(workspace / "real", target_is_directory=True)
    (workspace / "out").symlink_to(outside, target_is_directory=True)
    for path in ("out/back", "../outside/back", str(outside / "back")):
        assert client.delete(f"{PREFIX}/files", params={"path": path}).status_code == 400, path
        assert client.put(f"{PREFIX}/files/rename", params={"path": path},
                          json={"new_name": "taken"}).status_code == 400, path
    assert (outside / "back").is_symlink()
    assert (workspace / "real" / "keep.txt").read_text() == "keep"


def test_rename_refuses_symlink_out_of_workspace(links):
    client, workspace, outside = links
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    response = client.put(f"{PREFIX}/files/rename", params={"path": "escape"}, json={"new_name": "taken"})
    assert response.status_code == 400
    assert (workspace / "escape").is_symlink() and (outside / "secret.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows link")
def test_junction_is_renamed_and_deleted_as_a_link(ws):
    client, workspace, _ = ws
    subprocess.run(["cmd", "/c", "mklink", "/J", str(workspace / "alias"), str(workspace / "docs")],
                   check=True, capture_output=True)
    response = client.put(f"{PREFIX}/files/rename", params={"path": "alias"}, json={"new_name": "renamed"})
    assert response.status_code == 200
    assert (workspace / "docs" / "readme.md").read_text() == "hello"
    assert client.delete(f"{PREFIX}/files", params={"path": "renamed"}).status_code == 200
    assert not os.path.lexists(workspace / "renamed")
    assert (workspace / "docs" / "readme.md").read_text() == "hello"


# ---------------------------------------------------------------------------
# In-bounds behaviour and error mapping
# ---------------------------------------------------------------------------


def test_list_hides_dotfiles_unless_asked(ws):
    client, workspace, _ = ws
    (workspace / ".hidden").write_text("x")
    names = {f["name"] for f in client.get(f"{PREFIX}/files").json()["files"]}
    assert ".hidden" not in names and "docs" in names
    names = {f["name"] for f in client.get(f"{PREFIX}/files", params={"show_hidden": True}).json()["files"]}
    assert ".hidden" in names


def test_download_missing_and_directory(ws):
    client, _, _ = ws
    assert client.get(f"{PREFIX}/files/download", params={"path": "docs/none.md"}).status_code == 404
    assert client.get(f"{PREFIX}/files/download", params={"path": "docs"}).status_code == 400
    ok = client.get(f"{PREFIX}/files/download", params={"path": "docs/readme.md"})
    assert ok.status_code == 200 and ok.content == b"hello"


def test_create_folder_inside_parent_and_conflict(ws):
    client, workspace, _ = ws
    response = client.post(f"{PREFIX}/files/folder", params={"path": "docs"}, json={"name": "new"})
    assert response.status_code == 200
    assert response.json() == {"name": "new", "path": "docs/new", "type": "directory"}
    assert (workspace / "docs" / "new").is_dir()
    assert client.post(f"{PREFIX}/files/folder", params={"path": "docs"},
                       json={"name": "new"}).status_code == 409


def test_rename_in_place_missing_and_conflict(ws):
    client, workspace, _ = ws
    (workspace / "docs" / "other.md").write_text("x")
    assert client.put(f"{PREFIX}/files/rename", params={"path": "docs/none.md"},
                      json={"new_name": "x.md"}).status_code == 404
    assert client.put(f"{PREFIX}/files/rename", params={"path": "docs/readme.md"},
                      json={"new_name": "other.md"}).status_code == 409
    response = client.put(f"{PREFIX}/files/rename", params={"path": "docs/readme.md"},
                          json={"new_name": "renamed.md"})
    assert response.status_code == 200
    assert response.json() == {"name": "renamed.md", "path": "docs/renamed.md", "type": "file"}
    assert (workspace / "docs" / "renamed.md").read_text() == "hello"


def test_delete_file_and_folder(ws):
    client, workspace, _ = ws
    (workspace / "docs" / "sub").mkdir()
    (workspace / "docs" / "sub" / "a.txt").write_text("a")
    assert client.delete(f"{PREFIX}/files", params={"path": "docs/readme.md"}).json() == {"deleted": "docs/readme.md"}
    assert not (workspace / "docs" / "readme.md").exists()
    assert client.delete(f"{PREFIX}/files", params={"path": "docs"}).status_code == 200
    assert not (workspace / "docs").exists()
    assert client.delete(f"{PREFIX}/files", params={"path": "docs"}).status_code == 404


def test_delete_failure_is_500(ws, monkeypatch):
    client, workspace, _ = ws
    import app.api.workspace_files as mod

    def fail(path):
        raise OSError("busy")

    monkeypatch.setattr(mod.shutil, "rmtree", fail)
    response = client.delete(f"{PREFIX}/files", params={"path": "docs"})
    assert response.status_code == 500
    assert (workspace / "docs").exists()


def test_upload_rejects_dotfile_and_traversal_target(ws):
    client, workspace, outside = ws
    dot = client.post(f"{PREFIX}/upload", files={"file": (".env", b"x", "text/plain")})
    assert dot.status_code == 400
    assert not (workspace / ".env").exists()
    escape = client.post(f"{PREFIX}/upload", files={"file": ("a.txt", b"x", "text/plain")},
                         data={"path": "../outside"})
    assert escape.status_code == 400
    assert sorted(os.listdir(outside)) == ["secret.txt"]


def test_upload_strips_directory_components_from_filename(ws):
    client, workspace, outside = ws
    response = client.post(f"{PREFIX}/upload",
                           files={"file": ("../../outside/evil.txt", b"x", "text/plain")})
    assert response.status_code == 200
    assert response.json()["path"] == "evil.txt"
    assert (workspace / "evil.txt").exists()
    assert not (outside / "evil.txt").exists()
