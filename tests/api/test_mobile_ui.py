"""The worker serves the phone UI at /mobile/; the Android and iOS apps load it from there."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import mobile_ui


@pytest.fixture
def build(tmp_path):
    directory = tmp_path / "static" / "mobile"
    (directory / "_app" / "immutable").mkdir(parents=True)
    (directory / "index.html").write_text("<title>Phone UI</title>", encoding="utf-8")
    (directory / "_app" / "immutable" / "start.js").write_text("phone bundle", encoding="utf-8")
    (directory / "robots.txt").write_text("phone robots", encoding="utf-8")
    (tmp_path / "static" / "secret.txt").write_text("outside the phone build", encoding="utf-8")
    return directory


@pytest.fixture
def client(build):
    app = FastAPI()
    assert mobile_ui.install_mobile_ui(app, build)
    return TestClient(app)


def test_every_ui_route_gets_the_entry_page(client):
    for path in ("/mobile/", "/mobile/chat/abc", "/mobile/settings", "/mobile/demo"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "Phone UI" in response.text
        assert response.headers["content-type"].startswith("text/html")


def test_hashed_assets_and_real_files_are_served(client):
    assert client.get("/mobile/_app/immutable/start.js").text == "phone bundle"
    assert client.get("/mobile/robots.txt").text == "phone robots"


def test_missing_files_are_404_not_the_entry_page(client):
    assert client.get("/mobile/_app/immutable/missing.js").status_code == 404
    assert client.get("/mobile/missing.png").status_code == 404


@pytest.mark.parametrize("path", ["/mobile/../secret.txt", "/mobile/%2e%2e/secret.txt", "/mobile/..%2fsecret.txt"])
def test_paths_cannot_leave_the_build(client, path):
    response = client.get(path)
    assert "outside the phone build" not in response.text


def test_no_build_installs_nothing(tmp_path):
    app = FastAPI()
    assert not mobile_ui.install_mobile_ui(app, tmp_path / "missing")
    assert TestClient(app).get("/mobile/").status_code == 404
