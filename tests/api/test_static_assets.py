"""Content-hashed UI assets are cacheable for a year; every other file keeps its headers."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import mobile_ui
from app.static_assets import (
    ASSET_CACHE_ENV,
    IMMUTABLE_CACHE_CONTROL,
    HashedAssetFiles,
    is_hashed_asset,
)


@pytest.fixture
def client(tmp_path):
    for folder in (tmp_path / "_app", tmp_path / "mobile" / "_app"):
        (folder / "immutable" / "chunks").mkdir(parents=True)
        (folder / "immutable" / "chunks" / "a1b2.js").write_text("hashed chunk", encoding="utf-8")
        (folder / "version.json").write_text('{"version":"1"}', encoding="utf-8")
    (tmp_path / "mobile" / "index.html").write_text("<title>Phone UI</title>", encoding="utf-8")
    app = FastAPI()
    app.mount("/_app", HashedAssetFiles(directory=str(tmp_path / "_app")))
    assert mobile_ui.install_mobile_ui(app, tmp_path / "mobile")
    return TestClient(app)


@pytest.mark.parametrize("prefix", ["/_app", "/mobile/_app"])
def test_hashed_files_cache_for_a_year(client, prefix):
    response = client.get(prefix + "/immutable/chunks/a1b2.js")
    assert response.status_code == 200
    assert response.text == "hashed chunk"
    assert response.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    revalidated = client.get(prefix + "/immutable/chunks/a1b2.js", headers={"If-None-Match": response.headers["etag"]})
    assert revalidated.status_code == 304
    assert revalidated.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL


@pytest.mark.parametrize("prefix", ["/_app", "/mobile/_app"])
def test_unhashed_and_missing_files_keep_their_headers(client, prefix):
    # version.json drives SvelteKit's update check: it must never be cached for long.
    assert "cache-control" not in client.get(prefix + "/version.json").headers
    missing = client.get(prefix + "/immutable/chunks/missing.js")
    assert missing.status_code == 404
    assert "cache-control" not in missing.headers
    assert "cache-control" not in client.get("/mobile/").headers


@pytest.mark.parametrize("value", ["0", "false", "OFF", "no"])
def test_kill_switch_restores_the_old_headers(client, monkeypatch, value):
    monkeypatch.setenv(ASSET_CACHE_ENV, value)
    for prefix in ("/_app", "/mobile/_app"):
        response = client.get(prefix + "/immutable/chunks/a1b2.js")
        assert response.status_code == 200
        assert "cache-control" not in response.headers


@pytest.mark.parametrize("path,hashed", [
    ("immutable/entry/start.js", True),
    ("immutable/assets/0.css", True),
    ("immutable", False),
    ("version.json", False),
    ("_app/immutable/x.js", False),
    ("env.js", False),
])
def test_only_paths_under_immutable_are_hashed(path, hashed):
    assert is_hashed_asset(path) is hashed
