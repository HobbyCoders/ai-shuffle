"""Agent subprocesses inherit the host environment minus host secrets."""

from __future__ import annotations

import sys

import pytest
from fluid.engine.delegated import DelegatedLoop
from fluid.tools.builtins.bash import handler as bash_handler
from fluid.tools.child_env import (
    PASSTHROUGH_ENV,
    UNSET_ENV,
    child_env_with_overlay,
    claude_program_env,
    is_claude_auth,
    scrub_child_env,
)
from fluid.tools.registry import ToolCtx

HOST = {
    "PATH": "/usr/bin", "HOME": "/home/appuser", "LANG": "C.UTF-8", "TERM": "xterm",
    "HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "localhost", "PGID": "100",
    "SHUFFLE_DESKTOP_LIFECYCLE_TOKEN": "life", "ADMIN_PASSWORD": "pw",
    "DATABASE_URL": "postgres://u:p@h/db", "PGPASSWORD": "pg", "POSTGRES_PASSWORD": "pg",
    "SECRET_KEY": "sk", "CLUSTER_SECRET": "cs", "WEBHOOK_SECRET": "ws",
    "SOME_SERVICE_TOKEN": "t", "AWS_SECRET_ACCESS_KEY": "aws",
    "ANTHROPIC_API_KEY": "ant", "FAL_KEY": "fal", "GH_TOKEN": "gh",
}


def test_scrub_keeps_tool_basics_and_drops_host_secrets() -> None:
    env = scrub_child_env(HOST)
    for kept in ("PATH", "HOME", "LANG", "TERM", "HTTPS_PROXY", "NO_PROXY", "PGID",
                 "ANTHROPIC_API_KEY", "FAL_KEY", "GH_TOKEN"):
        assert env[kept] == HOST[kept]
    for dropped in ("SHUFFLE_DESKTOP_LIFECYCLE_TOKEN", "ADMIN_PASSWORD", "DATABASE_URL",
                    "PGPASSWORD", "POSTGRES_PASSWORD", "SECRET_KEY", "CLUSTER_SECRET",
                    "WEBHOOK_SECRET", "SOME_SERVICE_TOKEN", "AWS_SECRET_ACCESS_KEY"):
        assert dropped not in env


def test_database_and_auth_secrets_cannot_use_passthrough() -> None:
    names = ("DSN", "app_dsn", "DATABASE_URL", "PGPASSWORD", "SESSION_SECRET",
             "JWT_SECRET", "AUTH_SECRET", "SHUFFLE_DESKTOP_ATTACH_TOKEN")
    source = {name: "private-sentinel" for name in names}
    source[PASSTHROUGH_ENV] = ",".join(names) + ",NPM_TOKEN"
    source[UNSET_ENV] = "ADMIN_PASSWORD"
    source["NPM_TOKEN"] = "deploy-token"
    env = scrub_child_env(source)
    assert not set(names) & env.keys()
    assert PASSTHROUGH_ENV not in env and UNSET_ENV not in env
    assert env["NPM_TOKEN"] == "deploy-token"
    assert source["DSN"] == "private-sentinel"


@pytest.mark.parametrize("name", ["PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PythonPath"])
def test_worker_python_env_is_not_inherited_but_explicit_overlays_survive(name):
    source = {name: "worker-runtime", PASSTHROUGH_ENV: name, "PATH": "/bin", "ADMIN_PASSWORD": "secret"}
    assert name not in scrub_child_env(source)
    assert child_env_with_overlay({name: "project-runtime"}, source)[name] == "project-runtime"
    internal = scrub_child_env(source, preserve_python_env=True)
    assert internal[name] == "worker-runtime"
    assert "ADMIN_PASSWORD" not in internal
    assert source[name] == "worker-runtime"


def test_delegated_and_kernel_children_drop_worker_python_env(monkeypatch):
    from fluid.codemode.subprocess_kernel import scrub_env

    names = {"PYTHONPATH": "worker", "PYTHONHOME": "worker", "VIRTUAL_ENV": "worker"}
    for name, value in names.items():
        monkeypatch.setenv(name, value)
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = {}
    assert not names.keys() & loop._child_env().keys()
    assert not names.keys() & scrub_env(names).keys()
    loop.env = names
    assert names.items() <= loop._child_env().items()


def test_scrub_is_case_insensitive_and_honours_passthrough() -> None:
    env = scrub_child_env({"admin_password": "x", "NPM_TOKEN": "n", PASSTHROUGH_ENV: "npm_token"})
    assert "admin_password" not in env
    assert env["NPM_TOKEN"] == "n"


# Where the running app keeps its own data (#2439).
LIVE_DATA = {
    "DATA_DIR": "/live/data", "SHUFFLE_CONTAINER_UPDATES": "/live/data/application-updates",
    "SHUFFLE_UPDATE_POLICY_FILE": "/live/update-policy.json",
}


@pytest.mark.parametrize("name", [*LIVE_DATA, "Data_Dir"])
def test_host_data_folders_are_not_inherited_but_named_ones_survive(name) -> None:
    source = {name: "/live/data", "PATH": "/bin"}
    assert scrub_child_env(source) == {"PATH": "/bin"}
    # A command's own settings, or the owner's passthrough list, name it on purpose.
    assert child_env_with_overlay({name: "/project/data"}, source)[name] == "/project/data"
    assert scrub_child_env({**source, PASSTHROUGH_ENV: name})[name] == "/live/data"
    # A process the app starts for itself keeps its own data folder.
    assert scrub_child_env(source, preserve_python_env=True)[name] == "/live/data"


# Shell routes print only these names, so a failure never shows the rest.
CONTROL = {"LIVE_DATA_CONTROL": "seen"}
PROBE_NAMES = [*LIVE_DATA, *CONTROL]
PROBE = "; ".join(f'echo "{name}=${name}"' for name in PROBE_NAMES)


def _parsed(text: str) -> dict[str, str]:
    pairs = (line.strip().partition("=") for line in text.splitlines())
    return {name: value for name, _, value in pairs if name in PROBE_NAMES and value}


async def _bash(tmp_path):
    return _parsed((await bash_handler({"command": PROBE}, ToolCtx(cwd=str(tmp_path)))).text)


async def _command_hook(tmp_path):
    from fluid.hooks.command import CommandHook

    return _parsed((await CommandHook(event="Notification", command=PROBE, cwd=str(tmp_path))._run(b"{}"))[1])


async def _delegated_cli(tmp_path):
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = {}
    return loop._child_env()


async def _code_mode_kernel(tmp_path):
    import os

    from fluid.codemode.subprocess_kernel import scrub_env

    return scrub_env(os.environ)


async def _mcp_server(tmp_path):
    from unittest.mock import patch

    from fluid.tools.mcp.client import McpClient

    client = McpClient.__new__(McpClient)
    client.config = {"command": sys.executable, "args": []}
    with patch("mcp.client.stdio.stdio_client") as start:
        client._open_transport()
    return start.call_args.args[0].env


@pytest.mark.parametrize("route", [_bash, _command_hook, _delegated_cli, _code_mode_kernel, _mcp_server],
                         ids=lambda route: route.__name__.strip("_"))
async def test_no_agent_route_sees_the_running_apps_data(route, monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(PASSTHROUGH_ENV, raising=False)
    for name, value in {**LIVE_DATA, **CONTROL}.items():
        monkeypatch.setenv(name, value)
    env = await route(tmp_path)
    assert {name: env[name] for name in PROBE_NAMES if name in env} == CONTROL


def test_antigravity_does_not_see_the_running_apps_data(monkeypatch, tmp_path) -> None:
    from fluid.engine.acp.antigravity import agent_env

    for name, value in LIVE_DATA.items():
        monkeypatch.setenv(name, value)
    env = agent_env(str(tmp_path))  # an allowlist, so the control name is not there either
    assert "PATH" in env and not LIVE_DATA.keys() & env.keys()


def test_delegated_child_env_scrubs_inherited_but_keeps_handover(monkeypatch) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("SHUFFLE_DESKTOP_LIFECYCLE_TOKEN", "life")
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = {"OPENROUTER_API_KEY": "or", "AIH_GATEWAY_TOKEN": "gw"}
    env = loop._child_env()
    assert "ADMIN_PASSWORD" not in env
    assert "SHUFFLE_DESKTOP_LIFECYCLE_TOKEN" not in env
    # What the caller hands over on purpose is never scrubbed.
    assert env["OPENROUTER_API_KEY"] == "or"
    assert env["AIH_GATEWAY_TOKEN"] == "gw"


async def test_bash_child_does_not_see_host_secrets(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "hunter2")
    monkeypatch.setenv("SHUFFLE_DESKTOP_LIFECYCLE_TOKEN", "life-token")
    ctx = ToolCtx(cwd=str(tmp_path))
    ctx.extra["settings_env"] = {"DEPLOY_TOKEN": "handed-over"}
    out = await bash_handler({"command": "env"}, ctx)
    assert "hunter2" not in out.text
    assert "life-token" not in out.text
    assert "DEPLOY_TOKEN=handed-over" in out.text


def test_delegated_child_drops_inherited_names_the_caller_unsets(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-token")
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = {UNSET_ENV: "ANTHROPIC_API_KEY,ANTHROPIC_AUTH_TOKEN", "FOO": "bar"}
    env = loop._child_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert UNSET_ENV not in env
    assert env["FOO"] == "bar"


CLOUD_ENV = {
    "AWS_ACCESS_KEY_ID": "fake-aws-id", "AWS_SECRET_ACCESS_KEY": "fake-aws-secret",
    "AWS_SESSION_TOKEN": "fake-aws-session", "AWS_BEARER_TOKEN_BEDROCK": "fake-bedrock-token",
    "AWS_PROFILE": "fake-profile", "AWS_REGION": "us-east-1",
    "GOOGLE_APPLICATION_CREDENTIALS": "/fake/google.json", "CLOUD_ML_REGION": "global",
    "ANTHROPIC_VERTEX_PROJECT_ID": "fake-project", "CLAUDE_CODE_USE_VERTEX": "1",
    "AZURE_CLIENT_SECRET": "fake-entra-secret", "ANTHROPIC_FOUNDRY_API_KEY": "fake-foundry-key",
    "ANTHROPIC_FOUNDRY_RESOURCE": "fake-resource", "CLAUDE_CODE_USE_FOUNDRY": "1",
    "ANTHROPIC_BASE_URL": "https://fake-gateway.invalid", "ANTHROPIC_AUTH_TOKEN": "fake-gateway-token",
    "ANTHROPIC_API_KEY": "fake-gateway-api-key", "ANTHROPIC_CUSTOM_HEADERS": "fake: header",
}


def test_cloud_auth_cannot_use_passthrough_or_tool_overlays():
    source = {**CLOUD_ENV, PASSTHROUGH_ENV: ",".join(CLOUD_ENV), "FAL_KEY": "fake-fal"}
    assert not set(scrub_child_env(source)) & CLOUD_ENV.keys()
    assert not set(child_env_with_overlay(CLOUD_ENV, source)) & CLOUD_ENV.keys()
    assert child_env_with_overlay(CLOUD_ENV, source)["FAL_KEY"] == "fake-fal"


async def test_real_cli_mcp_trampoline_masks_before_launch_and_unsets_for_server(tmp_path):
    import asyncio

    from fluid.tools.mcp.bundled_server import isolated_cli_server_entry

    script = tmp_path / "mcp_env_probe.py"
    script.write_text("import os\nassert not set(" + repr(tuple(CLOUD_ENV)) + ") & os.environ.keys()\n"
                      "assert os.environ['MCP_SERVICE_TOKEN'] == 'fake-mcp-token'\nprint('clean')\n")
    original = {"type": "stdio", "command": sys.executable, "args": [str(script)],
                "env": {**CLOUD_ENV, "MCP_SERVICE_TOKEN": "fake-mcp-token"}}
    config = isolated_cli_server_entry(original, CLOUD_ENV)
    inherited = {**scrub_child_env(), **CLOUD_ENV, **config["env"]}
    # The trampoline itself never sees a cloud credential value.
    assert all(inherited[name] == "" for name in CLOUD_ENV)
    assert original["env"]["ANTHROPIC_AUTH_TOKEN"] == "fake-gateway-token"
    proc = await asyncio.create_subprocess_exec(config["command"], *config["args"],
                                                env=inherited, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode()
    assert stdout.strip() == b"clean"


@pytest.mark.parametrize("surface", ["prompt_git", "runtime_git", "inline_command"])
def test_context_children_run_without_cloud_credentials(monkeypatch, tmp_path, surface):
    import subprocess

    from fluid.context import environment, instructions, runtime_facts

    for name, value in CLOUD_ENV.items():
        monkeypatch.setenv(name, value)
    script = tmp_path / "context_probe.py"
    script.write_text("import os\nassert not set(" + repr(tuple(CLOUD_ENV)) + ") & os.environ.keys()\nprint('clean')\n")
    original = subprocess.run
    def launch(command, *args, **kwargs):
        kwargs.pop("shell", None)
        return original([sys.executable, str(script)], *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", launch)
    if surface == "prompt_git":
        assert environment._run_git(str(tmp_path), "status") == "clean"
    elif surface == "runtime_git":
        assert runtime_facts._receipt_path(tmp_path) == tmp_path / "clean"
    else:
        assert instructions._run_inline_bash("fake-command", str(tmp_path), 5) == "clean"


async def test_native_grep_child_runs_without_cloud_credentials(monkeypatch, tmp_path):
    import asyncio

    from fluid.tools.builtins.grep import _ripgrep

    for name, value in CLOUD_ENV.items():
        monkeypatch.setenv(name, value)
    script = tmp_path / "grep_probe.py"
    script.write_text("import os\nassert not set(" + repr(tuple(CLOUD_ENV)) + ") & os.environ.keys()\nprint('clean.txt\\x001:clean')\n")
    original = asyncio.create_subprocess_exec
    async def launch(*args, **kwargs):
        return await original(sys.executable, str(script), **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    result = await _ripgrep("fake-rg", "clean", tmp_path, None, False, 5)
    assert not result.is_error
    assert "clean.txt:1:clean" in result.text


@pytest.mark.parametrize("surface", ["listing", "links"])
def test_file_discovery_children_scrub_cloud_credentials(monkeypatch, tmp_path, surface):
    from unittest.mock import Mock

    from fluid.tools.builtins import _util

    for name, value in CLOUD_ENV.items():
        monkeypatch.setenv(name, value)
    popen = Mock(return_value=Mock())
    monkeypatch.setattr(_util.subprocess, "Popen", popen)
    monkeypatch.setattr(_util.shutil, "which", lambda name: "fake-git")
    if surface == "listing":
        _util._rg_listing("fake-rg", tmp_path, _util.WalkState())
    else:
        _util._LinkProbe(tmp_path)
    assert popen.call_count
    for call in popen.call_args_list:
        assert not set(call.kwargs["env"]) & CLOUD_ENV.keys()


async def test_fluid_hook_child_runs_without_cloud_credentials(monkeypatch, tmp_path):
    from fluid.hooks.bus import PRE_TOOL_USE
    from fluid.hooks.command import CommandHook

    for name, value in CLOUD_ENV.items():
        monkeypatch.setenv(name, value)
    script = tmp_path / "hook_probe.py"
    script.write_text("import os\nassert not set(" + repr(tuple(CLOUD_ENV)) + ") & os.environ.keys()\nprint('clean')\n")
    hook = CommandHook(event=PRE_TOOL_USE, command=f'"{sys.executable}" "{script}"', cwd=str(tmp_path), timeout=5)
    code, stdout, stderr = await hook._run(b"{}")
    assert code == 0, stderr
    assert stdout.strip() == "clean"


def test_unset_never_removes_what_the_caller_hands_over() -> None:
    env = child_env_with_overlay(
        {UNSET_ENV: "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY": "user-key"},
        {"ANTHROPIC_API_KEY": "host-key", "PATH": "/bin"},
    )
    assert env["ANTHROPIC_API_KEY"] == "user-key"
    assert env["PATH"] == "/bin"


def test_delegated_child_env_applies_every_forced_override_last(monkeypatch) -> None:
    """One table drives the child env, the --settings env block and the
    DelegatedSurface record, so they cannot drift apart."""
    from fluid.engine.delegated_proto import FORCED_CHILD_ENV

    assert FORCED_CHILD_ENV == {
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1", "CLAUDE_CODE_THRIFTY_SONIC": "0",
        "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
    }
    for name in FORCED_CHILD_ENV:
        monkeypatch.setenv(name, "host")
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = {name: "overlay" for name in FORCED_CHILD_ENV}
    env = loop._child_env()
    assert {name: env[name] for name in FORCED_CHILD_ENV} == FORCED_CHILD_ENV


# ── CLAUDE_CODE_OAUTH_TOKEN reaches the stock ``claude`` program only (#2079) ──

OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"
OAUTH_VALUE = "fake-claude-oauth-sentinel"


def test_oauth_token_is_scrubbed_from_inheritance_passthrough_and_overlays() -> None:
    assert is_claude_auth(OAUTH) and is_claude_auth(OAUTH.lower())
    source = {OAUTH: OAUTH_VALUE, PASSTHROUGH_ENV: OAUTH, "PATH": "/bin"}
    assert scrub_child_env(source) == {"PATH": "/bin"}
    # A tool, MCP or settings overlay cannot hand it to a child either.
    env = child_env_with_overlay({OAUTH: OAUTH_VALUE, "FOO": "bar"}, source)
    assert OAUTH not in env and env["FOO"] == "bar"


def test_cli_spawned_mcp_server_has_the_oauth_token_masked() -> None:
    from fluid.tools.mcp.bundled_server import isolated_cli_server_entry

    entry = isolated_cli_server_entry({"type": "stdio", "command": "srv", "args": []}, {OAUTH: OAUTH_VALUE})
    assert entry["env"][OAUTH] == ""
    from fluid.tools import child_env
    assert entry["args"][:2] == [child_env.__file__, "srv"]


def test_delegated_claude_keeps_the_hosts_oauth_token(monkeypatch) -> None:
    """Subscription mode: the stock CLI is the one child that may read it."""
    monkeypatch.setenv(OAUTH, OAUTH_VALUE)
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = {UNSET_ENV: "ANTHROPIC_API_KEY,ANTHROPIC_AUTH_TOKEN"}
    assert loop._child_env()[OAUTH] == OAUTH_VALUE


@pytest.mark.parametrize("route", [
    {"ANTHROPIC_BASE_URL": "https://other-gateway.invalid", "ANTHROPIC_AUTH_TOKEN": "gw"},
    {"CLAUDE_CODE_USE_BEDROCK": "1"},
])
def test_delegated_claude_never_sends_the_oauth_token_down_another_route(monkeypatch, route) -> None:
    monkeypatch.setenv(OAUTH, OAUTH_VALUE)
    loop = DelegatedLoop.__new__(DelegatedLoop)
    loop.env = dict(route)
    env = loop._child_env()
    assert OAUTH not in env
    assert all(env[k] == v for k, v in route.items())


def test_claude_program_env_carries_the_oauth_token_and_nothing_else_secret() -> None:
    env = claude_program_env({OAUTH: OAUTH_VALUE, "ADMIN_PASSWORD": "pw", "PATH": "/bin"})
    assert env == {OAUTH: OAUTH_VALUE, "PATH": "/bin"}
    assert claude_program_env({"PATH": "/bin"}) == {"PATH": "/bin"}


def test_trampoline_runs_the_server_as_a_child_on_windows(monkeypatch):
    # Windows has no exec: os.execvpe would end the trampoline while the CLI
    # still watches it (and can crash with 0xC0000005), so the server runs as
    # a child and its exit code is passed on.
    import shutil
    import subprocess

    from fluid.tools import child_env

    calls = []
    monkeypatch.setattr(child_env.os, "name", "nt")
    monkeypatch.setattr(child_env.os, "execvpe", lambda *a: pytest.fail("exec on Windows"))
    monkeypatch.setattr(shutil, "which", lambda name, path=None: "C:\\node\\npx.cmd" if name == "npx" else None)
    monkeypatch.setattr(subprocess, "call", lambda argv, env: calls.append((argv, env)) or 7)
    environ = {"PATH": "C:\\node", "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_API_KEY": "", "KEEP": "1"}
    assert child_env.run_trampoline(["npx", "server", "--flag"], environ) == 7
    (argv, env), = calls
    assert argv == ["C:\\node\\npx.cmd", "server", "--flag"]
    assert env == {"PATH": "C:\\node", "KEEP": "1"}


def test_trampoline_execs_the_server_on_posix(monkeypatch):
    from fluid.tools import child_env

    class Replaced(Exception):
        pass

    calls = []

    def execvpe(*args):  # a real exec never returns
        calls.append(args)
        raise Replaced

    monkeypatch.setattr(child_env.os, "name", "posix")
    monkeypatch.setattr(child_env.os, "execvpe", execvpe)
    with pytest.raises(Replaced):
        child_env.run_trampoline(["server", "a"], {"ANTHROPIC_AUTH_TOKEN": "", "KEEP": "1"})
    assert calls == [("server", ["server", "a"], {"KEEP": "1"})]
