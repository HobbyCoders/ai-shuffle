"""Content-hashed UI assets are cacheable for a year and go out compressed; every other file keeps its headers."""
import gzip
import ntpath
import posixpath
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette import staticfiles

from app import mobile_ui
from app.static_assets import (
    ASSET_CACHE_ENV,
    IMMUTABLE_CACHE_CONTROL,
    HashedAssetFiles,
    accepts_gzip,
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
    # Windows: StaticFiles hands over os.path.normpath output, with backslashes.
    ("immutable\\chunks\\a1b2.js", True),
    ("immutable\\entry/start.js", True),
    ("immutable", False),
    ("immutable\\", False),
    ("version.json", False),
    ("_app/immutable/x.js", False),
    ("_app\\immutable\\x.js", False),
    ("env.js", False),
    # Never hashed through a dot segment or an empty component.
    ("immutable/../version.json", False),
    ("immutable\\..\\version.json", False),
    ("immutable/./x.js", False),
    ("immutable//x.js", False),
    ("immutable\\\\x.js", False),
    ("/immutable/x.js", False),
    ("\\immutable\\x.js", False),
    ("../immutable/x.js", False),
])
def test_only_paths_under_immutable_are_hashed(path, hashed):
    assert is_hashed_asset(path) is hashed


CHUNK = b"export const text = 'compressed chunk';" * 100


@pytest.fixture
def compressed(client, tmp_path):
    """The build's gzip copies, as frontend/scripts/precompress.mjs leaves them."""
    for folder in (tmp_path / "_app", tmp_path / "mobile" / "_app"):
        for name in ("immutable/chunks/big.js", "immutable/chunks/big.css", "version.json"):
            (folder / name).write_bytes(CHUNK)
            (folder / (name + ".gz")).write_bytes(gzip.compress(CHUNK))
    return client


@pytest.mark.parametrize("prefix", ["/_app", "/mobile/_app"])
@pytest.mark.parametrize("name,media_type", [("big.js", "text/javascript"), ("big.css", "text/css")])
def test_a_client_that_accepts_gzip_gets_the_build_copy(compressed, prefix, name, media_type):
    url = f"{prefix}/immutable/chunks/{name}"
    zipped = compressed.get(url, headers={"Accept-Encoding": "gzip, deflate, br"})
    assert zipped.content == CHUNK  # the client decoded it
    assert zipped.headers["content-encoding"] == "gzip"
    assert int(zipped.headers["content-length"]) == len(gzip.compress(CHUNK)) < len(CHUNK)
    assert zipped.headers["content-type"].startswith(media_type)
    assert zipped.headers["vary"] == "Accept-Encoding"
    assert zipped.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL

    plain = compressed.get(url, headers={"Accept-Encoding": "identity"})
    assert plain.content == CHUNK
    assert "content-encoding" not in plain.headers
    # A shared cache must not hand the compressed bytes to this client.
    assert plain.headers["vary"] == "Accept-Encoding"
    assert plain.headers["etag"] != zipped.headers["etag"]


def test_each_representation_revalidates_only_against_itself(compressed):
    url = "/_app/immutable/chunks/big.js"
    zipped = compressed.get(url, headers={"Accept-Encoding": "gzip"}).headers["etag"]
    plain = compressed.get(url, headers={"Accept-Encoding": "identity"}).headers["etag"]
    for encoding, etag, status in (("gzip", zipped, 304), ("identity", plain, 304),
                                   ("gzip", plain, 200), ("identity", zipped, 200)):
        response = compressed.get(url, headers={"Accept-Encoding": encoding, "If-None-Match": etag})
        assert response.status_code == status
        assert response.headers["vary"] == "Accept-Encoding"


def test_a_range_request_reads_the_original_bytes(compressed):
    url = "/_app/immutable/chunks/big.js"
    part = compressed.get(url, headers={"Accept-Encoding": "gzip", "Range": "bytes=10-19"})
    assert part.status_code == 206
    assert part.content == CHUNK[10:20]
    assert part.headers["content-range"] == f"bytes 10-19/{len(CHUNK)}"
    assert "content-encoding" not in part.headers
    # A resume that started on the compressed copy restarts instead of mixing the two.
    etag = compressed.get(url, headers={"Accept-Encoding": "gzip"}).headers["etag"]
    restarted = compressed.get(url, headers={"Accept-Encoding": "gzip", "Range": "bytes=10-19", "If-Range": etag})
    assert restarted.status_code == 200
    assert restarted.content == CHUNK


def test_files_without_a_copy_and_unhashed_files_stay_plain(compressed):
    for url in ("/_app/immutable/chunks/a1b2.js", "/_app/version.json"):
        response = compressed.get(url, headers={"Accept-Encoding": "gzip"})
        assert response.status_code == 200
        assert "content-encoding" not in response.headers
    for encoding in ("gzip", "identity"):
        assert compressed.get("/_app/immutable/chunks/big.js.gz", headers={"Accept-Encoding": encoding}).status_code == 404
    assert compressed.get("/_app/immutable/chunks/missing.js", headers={"Accept-Encoding": "gzip"}).status_code == 404


@pytest.mark.parametrize("header,accepted", [
    ("gzip, deflate, br", True), ("GZIP;q=0.5", True), ("br, x-gzip", True), ("gzip; q=1.0", True),
    ("", False), ("br", False), ("identity", False), ("gzip;q=0", False), ("gzip; q=0.000, br", False),
    ("gzip;\tq=0", False), ("gzip\t;\tq=0.001", True), ("gzip;q=0e1", False), ("gzip;q=", False), ("gzip;q=x", False),
])
def test_gzip_is_used_only_when_offered(header, accepted):
    assert accepts_gzip(header) is accepted


@pytest.mark.parametrize("flavour", [posixpath, ntpath], ids=["posix", "windows"])
def test_the_path_static_files_hands_over_is_recognised(tmp_path, monkeypatch, flavour):
    # StaticFiles.get_path joins and normalises with os.path: run it with each
    # platform's rules so the Windows form is checked on Linux CI too.
    monkeypatch.setattr(staticfiles, "os", SimpleNamespace(path=flavour))
    files = HashedAssetFiles(directory=str(tmp_path))
    for url, hashed in (("/immutable/chunks/a1b2.js", True), ("/version.json", False),
                        ("/immutable/../version.json", False), ("/immutable//x.js", True),
                        ("/immutable/../../x.js", False)):
        assert is_hashed_asset(files.get_path({"path": url, "root_path": ""})) is hashed, url
