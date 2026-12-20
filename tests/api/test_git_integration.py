"""Exercise worker Git settings through the owner API and a real, isolated Git."""

import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import auth
from app.core.git_integration import git_integration
from app.core.gitlab_service import gitlab_service
from tests.git_repo_helpers import GIT_IDENTITY, git, hermetic_git_env
from tests.gitlab_stub import HOST, TOKEN, FakeGitLab

BASE = "/api/v1/auth/git/"
SERVER = {"server": "git.example.com:8443", "username": "reader", "token": "sample-secret"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    hermetic_git_env(monkeypatch, tmp_path)
    for key in GIT_IDENTITY:
        monkeypatch.delenv(key)
    for obj, folder in [(git_integration, "server"), (git_integration.identity, "identity"), (gitlab_service, "lab")]:
        monkeypatch.setattr(obj, "_config_dir_override", tmp_path / folder)
    app = FastAPI()
    app.include_router(auth.router)
    app.dependency_overrides[auth.require_admin] = lambda: "owner"
    with TestClient(app) as session:
        yield session


def fill(host, protocol="https"):
    return subprocess.run(
        ["git", "-c", "credential.interactive=never", "credential", "fill"],
        input=f"protocol={protocol}\nhost={host}\n\n", capture_output=True, text=True, check=False,
    ).stdout


def test_restore_after_worker_home_replacement(client, tmp_path, monkeypatch):
    identity = {"name": "Dev Author", "email": "author@example.com"}
    assert client.post(BASE + "identity", json=identity).status_code == 200
    assert client.post(BASE + "connect", json=SERVER).status_code == 200
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "new-home.gitconfig"))
    git(tmp_path, "config", "--global", "user.name", "Worker Default")
    assert not fill(SERVER["server"])
    assert git(tmp_path, "config", "user.name") == "Worker Default"
    assert client.get(BASE + "status").status_code == 400  # never show detached settings as active
    # Startup, before an owner opens Settings, must recover both includes.
    git_integration.restore_includes()
    git_integration.restore_includes()
    assert SERVER["token"] in fill(SERVER["server"])
    assert git(tmp_path, "config", "user.name") == identity["name"]
    assert len(git(tmp_path, "config", "--global", "--get-all", "include.path").splitlines()) == 2
    assert client.post(BASE + "reset").json()["name"] == "Worker Default"
    assert client.post(BASE + "disconnect").json()["server"] is None
    git_integration.restore_includes()
    assert not fill(SERVER["server"])


def test_commit_identity_is_independent_and_reversible(client, tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "--global", "user.name", "Original")
    assert client.get(BASE + "status").json()["name"] == "Original"
    identity = {"name": 'Zoë "Git" #1', "email": "zoe@example.com"}
    assert client.post(BASE + "identity", json=identity).json()["managed"]
    git(tmp_path, "commit", "--allow-empty", "-m", "example")
    assert git(tmp_path, "log", "-1", "--format=%an <%ae>") == 'Zoë "Git" #1 <zoe@example.com>'
    git(tmp_path, "config", "user.name", "Local")
    assert git(tmp_path, "config", "user.name") == "Local"
    assert client.post(BASE + "connect", json=SERVER).json()["managed"]
    reset = client.post(BASE + "reset").json()
    assert not reset["managed"] and reset["name"] == "Original" and not reset["email"]
    assert SERVER["token"] in fill(SERVER["server"])


def test_https_credential_scope_and_disconnect(client, monkeypatch):
    saved = client.post(BASE + "connect", json=SERVER)
    assert saved.json()["server"] == "https://git.example.com:8443"
    status = client.get(BASE + "status")
    assert status.json()["username"] == "reader"
    assert SERVER["token"] not in saved.text + status.text
    assert "password=sample-secret" in fill(SERVER["server"])
    assert not fill(SERVER["server"], "http")
    assert not fill("git.example.com")
    assert not fill("other.example.com:8443")

    def fail_registration():
        raise OSError()

    with monkeypatch.context() as patch:
        patch.setattr(git_integration, "_register_include", fail_registration)
        assert client.post(BASE + "connect", json={**SERVER, "token": "changed"}).status_code == 400
    assert "password=sample-secret" in fill(SERVER["server"])
    assert client.post(BASE + "disconnect").json()["server"] is None
    assert not fill(SERVER["server"])
    assert not list(git_integration.config_dir.iterdir())


def test_preserves_spaces_in_password(client):
    assert client.post(BASE + "connect", json={**SERVER, "token": " with spaces "}).status_code == 200
    assert "password= with spaces \n" in fill(SERVER["server"])


def test_independent_of_gitlab(client, monkeypatch):
    FakeGitLab(monkeypatch)
    assert gitlab_service.login(TOKEN, HOST)["success"]
    assert client.post(BASE + "connect", json={**SERVER, "server": HOST}).status_code == 400
    assert client.post(BASE + "connect", json=SERVER).status_code == 200
    assert TOKEN in fill("gitlab.example.com")
    assert SERVER["token"] in fill(SERVER["server"])
    assert gitlab_service.logout()["success"]
    assert not fill("gitlab.example.com")
    assert SERVER["token"] in fill(SERVER["server"])
    assert client.post(BASE + "connect", json={**SERVER, "server": HOST}).status_code == 200
    assert not gitlab_service.login(TOKEN, HOST)["success"]
    assert SERVER["token"] in fill("gitlab.example.com")


@pytest.mark.parametrize("invalid", [
    {"server": "http://git.example.com"}, {"server": "*.example.com"}, {"server": "https://me@git.example.com"},
    {"server": "git.example.com/path"}, {"server": "github.com"}, {"server": "gitlab.com"},
    {"username": "name\npassword=oops"}, {"token": "bad\rinput"},
])
def test_reject_bad_settings_without_echoing_secret(client, invalid):
    response = client.post(BASE + "connect", json={**SERVER, **invalid})
    assert response.status_code == 400 and SERVER["token"] not in response.text
    assert client.get(BASE + "status").json()["server"] is None


def test_invalid_identity_does_not_change_config(client):
    for name, email in [("a\n[credential]", "me@example.com"), ("Test", "missing")]:
        assert client.post(BASE + "identity", json={"name": name, "email": email}).status_code == 400
    assert not client.get(BASE + "status").json()["managed"]
