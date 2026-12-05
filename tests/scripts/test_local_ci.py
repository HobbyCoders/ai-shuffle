"""scripts/local_ci.py: suite selection, pass records and the pre-push decision."""
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import local_ci  # noqa: E402  pyright: ignore[reportMissingImports]


@pytest.fixture(autouse=True)
def isolated_python_preflight(monkeypatch):
    # Environment validation is exercised with real subprocesses in test_local_ci_preflight.
    monkeypatch.setattr(local_ci, "python_preflight", lambda python: None)


def context(files):
    return local_ci.Context(mode="changed", base="base", files=files, python=sys.executable)


def suites_for(files):
    ctx = context(files)
    return {suite.name for suite in local_ci.SUITES if ctx.changed(suite.paths)}


@pytest.mark.parametrize("path", [
    "Dockerfile", "entrypoint.sh", "docker/update_contract.py", "requirements.txt",
    "desktop/src/main/installed-entry.ts", "desktop/scripts/publish-source.mjs",
    "desktop/build/installer.nsh", "desktop/electron-builder.yml",
    "desktop/src/pages/recovery.html", "desktop/package-lock.json", "desktop/launcher.json",
    "scripts/source_archive.py", "scripts/ci/update_reach.py",
])
def test_update_reach_watched_paths_run_regression_tests(monkeypatch, path):
    ctx = context([path])
    suite = next(suite for suite in local_ci.SUITES if suite.name == "update-reach")
    assert ctx.changed(suite.paths)
    commands = []
    verdicts = []
    monkeypatch.setattr(local_ci, "run", lambda argv, **kwargs: commands.append((argv, kwargs)))
    monkeypatch.setattr(local_ci, "pytest_args", lambda python: ["-q"])
    monkeypatch.setattr(local_ci, "update_reach", verdicts.append)

    suite.run(ctx)

    assert len(commands) == 1
    argv, kwargs = commands[0]
    assert argv[:3] == [ctx.python, "-m", "pytest"]
    assert set(arg for arg in argv[3:] if arg.endswith(".py")) == {
        "tests/test_update_reach.py",
        "tests/scripts/test_local_ci.py",
        "tests/scripts/test_edge_publication_gate.py",
    }
    assert kwargs["env"] == local_ci.python_env()
    assert verdicts == [ctx]


CONTAINER_CHANGES = [
    ["docker/container_runtime.py"], ["docker/nested/helper.py"], ["Dockerfile"], ["entrypoint.sh"],
    ["docker-compose.yml"], ["app/main.py"], ["tests/core/test_container_runtime.py"],
    ["tests/core/test_container_image_contract.py"],
]
CONTAINER_ENVS = [(pg_source, pressure, pg) for pg_source in ("path", "smoke", None)
                  for pressure in (False, True) for pg in (False, True)]


@pytest.fixture
def records(tmp_path, monkeypatch):
    path = tmp_path / "passes.json"
    monkeypatch.setattr(local_ci, "records_path", lambda: path)
    return path


def push(monkeypatch, lines, *, head="h" * 40, clean=True, trees=None, check=0):
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines)))
    monkeypatch.setattr(local_ci, "git", lambda *args: head)
    monkeypatch.setattr(local_ci, "clean_checkout", lambda: clean)
    monkeypatch.setattr(local_ci, "tree_of", lambda sha: (trees or {}).get(sha, "t-" + sha))
    monkeypatch.setattr(local_ci, "choose_python", lambda: sys.executable)
    ran = []
    monkeypatch.setattr(local_ci, "scan_push", lambda local, remote, target: ran.append(("scan", local)))
    monkeypatch.setattr(local_ci, "security_check", lambda python, **kw: ran.append(("tree", kw["audit"])))
    monkeypatch.setattr(local_ci, "fetch_push_base", lambda remote: ran.append(("fetch", remote)))
    monkeypatch.setattr(local_ci, "push_update_reach", lambda sha, ref: ran.append(("reach", sha, ref)))
    monkeypatch.setattr(local_ci, "cmd_fast", lambda args: pytest.fail("the push gate ran test suites"))
    result = local_ci.cmd_pre_push(local_ci.argparse.Namespace())
    return result, ran


def ref_line(sha, ref="refs/heads/topic"):
    return f"refs/heads/topic {sha} {ref} {'0' * 40}"


@pytest.mark.parametrize("recorded", [False, True])
def test_pre_push_runs_scans_and_reach_never_tests(records, monkeypatch, recorded):
    if recorded:
        # A pass record (old or current) never replaces any push check.
        local_ci.save_record("t-" + "h" * 40, {"at": 1, "mode": "fast",
                                               "security_gate": local_ci.SECURITY_GATE_VERSION})
    assert push(monkeypatch, [ref_line("h" * 40)]) == (0, [
        ("scan", "h" * 40), ("tree", False), ("fetch", None), ("reach", "h" * 40, "refs/heads/topic")])


def test_pre_push_scans_every_ref_before_anything_else(records, monkeypatch):
    lines = [ref_line("a" * 40), ref_line("b" * 40, ref="refs/heads/other")]
    result, ran = push(monkeypatch, lines)
    assert result == 0
    assert ran[:2] == [("scan", "a" * 40), ("scan", "b" * 40)]
    assert ran[2:] == [("tree", False), ("fetch", None),
                       ("reach", "a" * 40, "refs/heads/topic"), ("reach", "b" * 40, "refs/heads/other")]


def test_pre_push_ignores_deletions_and_scans_tags_only(records, monkeypatch):
    lines = [ref_line("0" * 40), ref_line("x" * 40, ref="refs/tags/v1.0.0")]
    assert push(monkeypatch, lines) == (0, [("scan", "x" * 40)])


@pytest.fixture
def asset_repo(tmp_path):
    """Real hook, scanner and git history; no git or check-pass mocks."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "LOCAL_CI_PYTHON": sys.executable}
    # This isolated repository supplies its own base; never inherit the caller's.
    env.pop("LOCAL_CI_BASE", None)
    # Exercise ordinary CPython bytecode generation, even when the caller
    # disables it or redirects caches outside the checkout.
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop("PYTHONPYCACHEPREFIX", None)

    def git(*args, check=True, input=None):
        return subprocess.run(["git", *args], cwd=repo, env=env, input=input,
                              text=True, capture_output=True, check=check)

    git("init", "-q")
    git("config", "user.name", "Local CI test")
    git("config", "user.email", "local-ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", ".githooks")
    for name in ("scripts/local_ci.py", "app/__init__.py", "app/core/__init__.py",
                 "app/core/temp_scratch.py", "scripts/secret_scan.py", ".githooks/pre-push", ".gitleaks.toml"):
        destination = repo / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    (repo / ".githooks/pre-push").chmod(0o755)
    # Match the real checkout: importing the scratch helper must not make an
    # otherwise clean fixture dirty just because Python writes its cache.
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    # A harmless deterministic scanner rule exercises the real failure path.
    with (repo / ".gitleaks.toml").open("a", encoding="utf-8") as config:
        config.write('\n[[rules]]\nid = "local-ci-test"\ndescription = "Test sentinel"\n'
                     'regex = "LOCAL_CI_TEST_SECRET"\n')

    def commit(name, content="screenshot fixture"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git("add", "--", name)
        git("commit", "-qm", "Add fixture")
        return git("rev-parse", "HEAD").stdout.strip()

    def pre_push(local, remote="0" * 40, ref="refs/heads/topic"):
        return subprocess.run(
            [sys.executable, "scripts/local_ci.py", "pre-push"], cwd=repo, env=env,
            input=f"refs/heads/assets {local} {ref} {remote}\n",
            text=True, capture_output=True,
        )

    return repo, git, commit, pre_push


def test_pre_push_scan_failure_refuses_the_push(asset_repo):
    _, _, commit, pre_push = asset_repo
    tip = commit("README.md", "LOCAL_CI_TEST_SECRET")
    result = pre_push(tip)
    assert result.returncode == 1
    assert "local-ci-test" in result.stdout
    assert "LOCAL_CI_TEST_SECRET" not in result.stdout + result.stderr


@pytest.mark.parametrize("ref", ["refs/heads/pr-assets", "refs/heads/topic"])
def test_secret_added_then_removed_still_blocks_a_real_push(asset_repo, tmp_path, ref):
    _, git, commit, _ = asset_repo
    remote = tmp_path / "remote.git"
    git("init", "--bare", "-q", str(remote))
    commit("README.md")
    commit("notes.txt", "LOCAL_CI_TEST_SECRET")
    git("rm", "-q", "notes.txt")
    git("commit", "-qm", "Remove it again")
    commit("screenshot.png")
    result = git("push", str(remote), f"HEAD:{ref}", check=False)
    assert result.returncode != 0
    assert "local-ci-test" in result.stdout + result.stderr
    assert git("ls-remote", str(remote)).stdout == ""


def test_clean_orphan_pr_assets_push_is_accepted(asset_repo, tmp_path):
    # The documented screenshot flow: an orphan pr-assets branch shares no
    # history with main, so it gets the secret scans but not update-reach.
    repo, git, commit, _ = asset_repo
    remote = tmp_path / "remote.git"
    git("init", "--bare", "-q", str(remote))
    # The fixture's sentinel rule matches its own text in the whole-tree scan;
    # a self-excluding regex keeps this clean push clean.
    config = repo / ".gitleaks.toml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        'regex = "LOCAL_CI_TEST_SECRET"', 'regex = "LOCAL_CI_TEST_SECRE[T]"'), encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "Code history")
    code_branch = git("branch", "--show-current").stdout.strip()
    git("checkout", "-q", "--orphan", "pr-assets")
    git("rm", "-rq", "--cached", ".")
    commit("pr-123/screenshot.png")
    # As documented: push it from the code checkout, not from the orphan tree.
    git("checkout", "-q", "-f", code_branch)
    result = git("push", str(remote), "pr-assets:refs/heads/pr-assets", check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "secret scan passed for pr-assets" in result.stdout + result.stderr
    assert git("ls-remote", str(remote)).stdout != ""


def gate_fixture(repo, git):
    # This commits the gate itself; the fixture's sentinel rule deliberately
    # matches its own regex, so use the production config here.
    (repo / ".gitleaks.toml").write_bytes((ROOT / ".gitleaks.toml").read_bytes())
    for name in ("scripts/ci/update_reach.py", "scripts/source_archive.py"):
        destination = repo / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    git("add", ".")
    git("commit", "-qm", "Gate fixture baseline")
    git("branch", "main")


@pytest.mark.parametrize("cached", [False, True])
def test_scan_failure_blocks_even_a_recorded_tree(records, monkeypatch, cached):
    head = "h" * 40
    if cached:
        local_ci.save_record("tree", {"mode": "fast", "security_gate": local_ci.SECURITY_GATE_VERSION})
    monkeypatch.setattr(sys, "stdin", io.StringIO(ref_line(head)))
    monkeypatch.setattr(local_ci, "git", lambda *args: head)
    monkeypatch.setattr(local_ci, "tree_of", lambda sha: "tree")
    monkeypatch.setattr(local_ci, "push_update_reach", lambda *args: pytest.fail("reach before scan"))
    def fail(*args):
        raise local_ci.Failure("scanner rejected range")
    monkeypatch.setattr(local_ci, "scan_push", fail)
    with pytest.raises(local_ci.Failure, match="scanner rejected"):
        local_ci.cmd_pre_push(local_ci.argparse.Namespace())


def test_fast_cannot_attest_or_limit_suites():
    for attest, only in [(True, None), (False, ["docs"])]:
        with pytest.raises(local_ci.Failure, match="fast does not accept"):
            local_ci.cmd_fast(local_ci.argparse.Namespace(attest=attest, only=only))


@pytest.mark.parametrize("state,labels,gh_error,expected,note", [
    (None, [], "no pull requests found for branch", 0, "no PR exists"),
    (True, [], "", 0, "PR is a draft"),
    (False, [], "", 1, ""),
    (False, ["update-reach:windows-launcher"], "", 0, ""),
    (None, [], "authentication required", 0, "authentication or API failure"),
])
def test_update_reach_pr_policy(monkeypatch, capsys, state, labels, gh_error, expected, note):
    import importlib.util
    import json
    import subprocess

    spec = importlib.util.spec_from_file_location("reach_policy", ROOT / "scripts/ci/update_reach.py")
    reach = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reach)
    # Drive the real classifier and CLI verdict using a changed launcher entry.
    monkeypatch.setattr(reach, "git", lambda *a: "desktop/src/main/managed-entry.ts")
    # The head raises launcher.json's version, as a launcher change must (#97).
    monkeypatch.setattr(reach, "reader", lambda rev: lambda path:
                        b"export const version = 2;" if path == reach.LAUNCHER_ENTRY
                        else b'{"version": 2, "minimum": 0}' if path == reach.LAUNCHER_JSON and rev == "HEAD"
                        else None)
    monkeypatch.setattr(local_ci.shutil, "which", lambda name: "/bin/gh")
    calls = []

    def gh(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if gh_error else 0,
                                           json.dumps({"isDraft": state, "labels": [{"name": x} for x in labels]}),
                                           gh_error)

    def run(argv):
        assert argv[1] == "scripts/ci/update_reach.py"
        if reach.main(argv[2:]):
            raise local_ci.Failure("update-reach failed")

    monkeypatch.setattr(local_ci.subprocess, "run", gh)
    monkeypatch.setattr(local_ci, "run", run)
    monkeypatch.setattr(local_ci, "run_suites", lambda *a: (local_ci.update_reach(context([])), [], []))
    monkeypatch.setattr(local_ci, "security_check", lambda *a, **kw: None)
    monkeypatch.setattr(local_ci, "choose_python", lambda: sys.executable)
    monkeypatch.setattr(local_ci, "git", lambda *a: "head")
    monkeypatch.setattr(local_ci, "clean_checkout", lambda: False)
    assert local_ci.main(["check"]) == expected
    assert calls == [["gh", "pr", "view", "--json", "isDraft,labels"]]
    output = capsys.readouterr().out
    if note:
        assert note in output
        assert "NOTE — OUT OF REACH: windows-launcher" in output
        assert "update-reach:windows-launcher" in output
        assert "FAILED:" not in output
    elif expected:
        assert "FAILED:" in output and "update-reach:windows-launcher" in output
    else:
        assert "ACKNOWLEDGED: windows-launcher" in output


def test_recorded_draft_pass_rechecks_reach_on_push(records, monkeypatch):
    local_ci.save_record("tree", {"security_gate": local_ci.SECURITY_GATE_VERSION})
    monkeypatch.setattr(local_ci, "git", lambda *a: "head")
    monkeypatch.setattr(local_ci, "tree_of", lambda *a: "tree")
    monkeypatch.setattr(local_ci, "scan_push", lambda *a: None)
    monkeypatch.setattr(local_ci, "choose_python", lambda: sys.executable)
    monkeypatch.setattr(local_ci, "security_check", lambda *a, **kw: None)
    monkeypatch.setattr(local_ci, "fetch_push_base", lambda remote: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(ref_line("head")))
    calls = []
    def refuse(sha, ref):
        calls.append((sha, ref))
        raise local_ci.Failure("ready PR lacks update-reach:windows-launcher")
    monkeypatch.setattr(local_ci, "push_update_reach", refuse)
    assert local_ci.main(["pre-push"]) == 1
    assert calls == [("head", "refs/heads/topic")]


@pytest.mark.parametrize("accepted", [False, True])
def test_attestation_requires_reach_acceptance(monkeypatch, accepted):
    from ci import edge_publication_gate

    monkeypatch.setattr(edge_publication_gate, "update_reach_readiness", lambda sha: (accepted, "PR #42 needs label"))
    monkeypatch.setattr(local_ci, "choose_python", lambda: sys.executable)
    monkeypatch.setattr(local_ci, "git", lambda *a: "head")
    monkeypatch.setattr(local_ci, "clean_checkout", lambda: True)
    monkeypatch.setattr(local_ci, "resolve_base", lambda **kw: "public/main")
    monkeypatch.setattr(local_ci, "fetch_base", lambda base, **kw: None)
    monkeypatch.setattr(local_ci.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(local_ci, "security_check", lambda *a, **kw: None)
    monkeypatch.setattr(local_ci, "run_suites", lambda *a: ([], [], []))
    monkeypatch.setattr(local_ci, "save_record", lambda *a: None)
    posted = []
    descriptions = []

    def record(state, description, revision):
        posted.append(state)
        descriptions.append(description)

    monkeypatch.setattr(local_ci, "attest", record)
    assert local_ci.main(["full", "--attest"]) == (0 if accepted else 1)
    assert posted == (["pending", "success"] if accepted else [])
    assert all("known Windows failures skipped" not in text for text in descriptions)


def test_attestation_rechecks_labels_before_success(monkeypatch):
    from ci import edge_publication_gate

    decisions = iter([(True, "accepted"), (False, "PR #42 label removed")])
    monkeypatch.setattr(edge_publication_gate, "update_reach_readiness", lambda sha: next(decisions))
    monkeypatch.setattr(local_ci, "choose_python", lambda: sys.executable)
    monkeypatch.setattr(local_ci, "git", lambda *a: "head")
    monkeypatch.setattr(local_ci, "clean_checkout", lambda: True)
    monkeypatch.setattr(local_ci, "resolve_base", lambda **kw: "public/main")
    monkeypatch.setattr(local_ci, "fetch_base", lambda base, **kw: None)
    monkeypatch.setattr(local_ci.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(local_ci, "security_check", lambda *a, **kw: None)
    monkeypatch.setattr(local_ci, "run_suites", lambda *a: ([], [], []))
    posted = []
    monkeypatch.setattr(local_ci, "attest", lambda state, *a: posted.append(state))
    assert local_ci.main(["full", "--attest"]) == 1
    assert posted == ["pending", "failure"]

@pytest.fixture
def base_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(local_ci, "ROOT", tmp_path)
    monkeypatch.delenv("LOCAL_CI_BASE", raising=False)
    git = local_ci.git
    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("remote", "add", "origin", "https://github.com/example/archive.git")
    git("remote", "add", "public", "https://github.com/HobbyCoders/ai-shuffle.git")
    return git


@pytest.mark.parametrize("url", [
    "https://github.com/HobbyCoders/ai-shuffle.git",
    "https://github.com/hobbycoders/ai-shuffle/",
    "git@github.com:HobbyCoders/ai-shuffle.git",
    "ssh://git@github.com/HobbyCoders/ai-shuffle.git",
])
def test_base_selects_public_remote_not_origin(base_repo, url):
    base_repo("remote", "set-url", "public", url)
    assert local_ci.resolve_base() == "public/main"
    base_repo("remote", "set-url", "origin", url)
    assert local_ci.resolve_base() == "origin/main"


def test_fetch_refreshes_a_real_remote_tracking_ref(base_repo):
    base_repo("commit", "--allow-empty", "-qm", "Root")
    revision = base_repo("rev-parse", "HEAD")
    base_repo("update-ref", "refs/heads/main", revision)
    base_repo("remote", "add", "mirror", str(local_ci.ROOT))
    local_ci.fetch_base("mirror/main")
    assert base_repo("rev-parse", "refs/remotes/mirror/main") == revision


def _failing_fetch(base_repo, monkeypatch):
    calls = []

    def git(*args):
        if args[0] == "fetch":
            calls.append(args)
            raise subprocess.CalledProcessError(1, args)
        return base_repo(*args)

    monkeypatch.setattr(local_ci, "git", git)
    monkeypatch.setattr(local_ci.time, "sleep", lambda seconds: None)
    return calls


def test_fetch_failure_without_a_local_base_stops_checks(base_repo, monkeypatch):
    calls = _failing_fetch(base_repo, monkeypatch)
    with pytest.raises(local_ci.Failure, match="Could not refresh.*public/main"):
        local_ci.run_suites("changed", None, sys.executable)
    assert len(calls) == 2  # retried once


def test_fetch_failure_keeps_the_existing_base_for_changed_checks(base_repo, monkeypatch, capsys):
    # Concurrent local CI runs in worktrees of one clone race for the ref lock.
    base_repo("commit", "--allow-empty", "-qm", "Public root")
    base_repo("update-ref", "refs/remotes/public/main", base_repo("rev-parse", "HEAD"))
    _failing_fetch(base_repo, monkeypatch)
    local_ci.fetch_base("public/main")
    assert "comparing with the copy already fetched" in capsys.readouterr().out
    with pytest.raises(local_ci.Failure, match="Could not refresh"):
        local_ci.fetch_base("public/main", strict=True)


def test_changed_suites_and_push_use_public_history(base_repo, monkeypatch):
    base_repo("commit", "--allow-empty", "-qm", "Public root")
    public = base_repo("rev-parse", "HEAD")
    tree = base_repo("rev-parse", "HEAD^{tree}")
    archive = base_repo("commit-tree", tree, "-m", "Unrelated archive root")
    base_repo("update-ref", "refs/remotes/origin/main", archive)
    base_repo("update-ref", "refs/remotes/public/main", public)
    (local_ci.ROOT / "example.py").write_text("value = 1\n")
    base_repo("add", "example.py")
    base_repo("commit", "-qm", "Change")
    fetched, contexts = [], []
    monkeypatch.setattr(local_ci, "fetch_base", lambda base, **kw: fetched.append(base))
    monkeypatch.setattr(local_ci, "SUITES", [local_ci.Suite("example", ["*.py"], contexts.append, "test")])
    monkeypatch.setattr(local_ci, "NOT_LOCAL", [])
    assert local_ci.run_suites("changed", None, sys.executable) == (["example"], [], [])
    assert fetched == ["public/main"]
    assert contexts[0].base == public
    assert contexts[0].files == ["example.py"]
    monkeypatch.setattr(local_ci, "update_reach", lambda ctx, **kw: contexts.append(ctx))
    local_ci.push_update_reach("HEAD", "refs/heads/topic")
    assert contexts[-1].base == public
    with pytest.raises(local_ci.Failure, match="No common history.*origin/main"):
        local_ci.comparison_base("origin/main", "HEAD")


@pytest.mark.parametrize("clean,public_head", [(False, "head"), (True, "other")])
def test_attestation_refuses_dirty_or_non_public_head(base_repo, monkeypatch, clean, public_head):
    monkeypatch.setenv("LOCAL_CI_BASE", "origin/main")
    fetched, posted = [], []
    monkeypatch.setattr(local_ci, "choose_python", lambda: sys.executable)
    monkeypatch.setattr(local_ci, "clean_checkout", lambda: clean)
    monkeypatch.setattr(local_ci, "fetch_base", lambda base, **kw: fetched.append(base))
    monkeypatch.setattr(local_ci, "attest", lambda *args: posted.append(args))

    def git(*args):
        if args == ("rev-parse", "HEAD") or args == ("rev-parse", "origin/main"):
            return "head"
        if args == ("rev-parse", "public/main"):
            return public_head
        return base_repo(*args)

    monkeypatch.setattr(local_ci, "git", git)
    with pytest.raises(local_ci.Failure, match="current public main"):
        local_ci.cmd_check(local_ci.argparse.Namespace(command="full", attest=True, only=None))
    assert fetched == ["public/main"]
    assert posted == []


@pytest.mark.parametrize("resumed,history,ok", [
    (True, "tip\nhead\nroot", True),   # staged run started on head, then main moved: finish it
    (False, "tip\nhead\nroot", False),  # a new run must start on the current tip
    (True, "tip\nroot", False),          # head is not (or no longer) a merged main revision
])
def test_a_started_staged_attest_survives_main_moving(base_repo, monkeypatch, capsys, resumed, history, ok):
    monkeypatch.setattr(local_ci, "clean_checkout", lambda: True)
    monkeypatch.setattr(local_ci, "fetch_base", lambda base, **kw: None)
    monkeypatch.setattr(local_ci, "resolve_base", lambda public_only=False: "public/main")
    reach = []
    monkeypatch.setattr(local_ci, "attest_update_reach", reach.append)

    def git(*args):
        if args == ("rev-parse", "public/main"):
            return "tip"
        if args == ("rev-list", "--first-parent", "public/main"):
            return history
        return base_repo(*args)

    monkeypatch.setattr(local_ci, "git", git)
    if ok:
        local_ci.attest_preflight("head", resumed=resumed)
        assert reach == ["head"]
        assert "Main moved to tip after this staged run started; finishing head" in capsys.readouterr().out
    else:
        with pytest.raises(local_ci.Failure, match="current public main"):
            local_ci.attest_preflight("head", resumed=resumed)
        assert reach == []
