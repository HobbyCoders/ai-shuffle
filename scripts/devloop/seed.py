"""Seed data for a dev-loop instance, written INSIDE the app process.

Started by ``app.preview_run.seed_dev_instance`` at the startup point after
owner setup, only on a launcher-marked disposable preview (the same guard as
``initialize_preview_access``). Everything goes through the app's own service
and DB functions (the provider create/fetch-models/curate handlers, project
creation, the branch-session path, the event log), never HTTP on the owner port.

Runs at most once per data directory. The seed itself is not idempotent (it
creates chats), so ``dev_seed:<name>`` records ``started`` before any write
and ``done`` (with the result) or ``failed`` after. A later app start skips a
done seed and never re-runs a started or failed one: it reports that the data
is partial (``run down then up``) instead of piling duplicates on top. The
outcome of every start is written to ``SHUFFLE_DEV_SEED_FILE`` for the
launcher's status file.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEV_AGENT_ID = "dev-agent"
PROVIDER_NAME = "Fake AI (dev)"
MAIN_PROJECT = "dev-sandbox"
OTHER_PROJECT = "dev-other"
SECOND_BRANCH = "feature/second"
MANY_TURNS = 90  # past what a chat opens with (TAIL_WINDOW_TURNS), see _many_turns
LONG_TURNS = 70  # 4 transcript rows each (prompt, text, tool card, answer) = 280
#: The seed's own ids (chats, turns, tool calls) come from this namespace and a
#: per-kind counter, so every run seeds the same ids (the branch session's and
#: the access session's ids come from the app and stay random).
_ID_NAMESPACE = uuid.UUID("5f0c9b4e-2d7a-4f43-9a1e-3c6d8e0b7a21")
_id_counters: dict[str, int] = {}


def seed_id(kind: str) -> uuid.UUID:
    """The next deterministic id of ``kind`` in this seed run."""
    _id_counters[kind] = _id_counters.get(kind, 0) + 1
    return uuid.uuid5(_ID_NAMESPACE, f"{kind}:{_id_counters[kind]}")


def ensure_dev_agent() -> str:
    """The seeded agent. Created before the access session so that session
    (and the picker) uses it; bound to the provider by :func:`seed`."""
    from app.core.config import settings
    from app.db.profiles import create_profile, get_profile
    from scripts.devloop import fake_fal

    # Runs at every start on disposable data, before anything can call fal.
    fake_fal.point_app(settings.effective_data_dir.resolve().parent)

    if get_profile(DEV_AGENT_ID) is None:
        create_profile(
            DEV_AGENT_ID, "Dev agent", "Seeded by the dev loop. Runs on the Fake AI provider.",
            {"system_prompt": {"type": "preset", "preset": "claude_code"}},
            if_absent=True,
        )
    return DEV_AGENT_ID


# ─── git ────────────────────────────────────────────────────────────────────


def _git(cwd: Path, *args: str) -> str:
    from fluid.tools.child_env import scrub_child_env

    env = {**scrub_child_env(), "GIT_AUTHOR_NAME": "Dev Seed", "GIT_AUTHOR_EMAIL": "dev@localhost",
           "GIT_COMMITTER_NAME": "Dev Seed", "GIT_COMMITTER_EMAIL": "dev@localhost",
           "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, env=env, check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


def make_repository(path: Path, name: str, *, second_branch: bool,
                    remote: Path | None = None) -> None:
    """A small real repository: a few commits on main, optionally a branch.

    With ``remote``, a local bare repository there becomes ``origin``
    (``file://``) with every branch pushed and tracked, so Fetch, Pull and
    ahead/behind work offline (no network, no credentials).
    """
    if (path / ".git").exists():
        return
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    files = [
        ("README.md", f"# {name}\n\nA throwaway repository seeded by the AI Shuffle dev loop.\n"),
        ("src/app.py", "def greet(name: str) -> str:\n    return f\"Hello, {name}!\"\n"),
        ("src/math_utils.py", "def add(a: int, b: int) -> int:\n    return a + b\n"),
        ("tests/test_app.py", ("from src.app import greet\n\n\ndef test_greet():\n"
                               "    assert greet('dev') == 'Hello, dev!'\n")),
    ]
    for index, (relative, content) in enumerate(files, 1):
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(path, "add", relative)
        _git(path, "commit", "-q", "-m", f"Add {relative} (seed commit {index})")
    if second_branch:
        _git(path, "checkout", "-q", "-b", SECOND_BRANCH)
        (path / "src/feature.py").write_text("FEATURE_FLAG = True\n", encoding="utf-8")
        _git(path, "add", "src/feature.py")
        _git(path, "commit", "-q", "-m", "Add the second-branch feature flag")
        _git(path, "checkout", "-q", "main")
    if remote is not None:
        remote.parent.mkdir(parents=True, exist_ok=True)
        _git(remote.parent, "init", "-q", "--bare", str(remote))
        _git(path, "remote", "add", "origin", remote.resolve().as_uri())
        _git(path, "push", "-q", "-u", "origin", "--all")


# ─── transcripts ────────────────────────────────────────────────────────────


_TOOLS = [
    ("Bash", {"command": "pytest -q tests", "description": "Run the tests"},
     "1 passed in 0.02s", False),
    ("Read", {"file_path": "src/app.py"},
     "1\tdef greet(name: str) -> str:\n2\t    return f\"Hello, {name}!\"", False),
    ("Grep", {"pattern": "def ", "path": "src"},
     ("src/app.py:1:def greet(name: str) -> str:\n"
      "src/math_utils.py:1:def add(a: int, b: int) -> int:"), False),
    ("Edit", {"file_path": "src/math_utils.py", "old_string": "return a + b",
              "new_string": "return int(a) + int(b)"},
     "The file src/math_utils.py has been updated.", False),
    ("Bash", {"command": "cat missing.txt", "description": "Show a file that is not there"},
     "cat: missing.txt: No such file or directory", True),
    # The native engine's default (code mode): work tools called from Python.
    ("run_python",
     {"code": ("from tools.Bash import Bash\n"
               "log = Bash(command='git log --oneline -3')\nprint(log)")},
     ("a1b2c3d Add tests/test_app.py (seed commit 4)\n"
      "d4e5f6a Add src/math_utils.py (seed commit 3)\n"
      "0718293 Add src/app.py (seed commit 2)"), False),
]


class Transcript:
    """Turns built from the same contract events the live recorder writes."""

    def __init__(self, session_id: str, profile_id: str, model: str) -> None:
        self.session_id, self.profile_id, self.model = session_id, profile_id, model
        self.events: list[dict] = []

    def _event(self, cls: type, turn_id: str, **fields: Any) -> None:
        from app.core.turn_recorder import _build_event

        self.events.append(_build_event(cls, self.session_id, turn_id=turn_id, **fields))

    def _id(self, kind: str) -> uuid.UUID:
        return seed_id(kind)

    def turn(self, prompt: str, *, reply: str = "", tools: list[tuple] = (),
             answer: str = "", finished: bool = True) -> None:
        from app.contract import events as contract

        turn_id = str(self._id("turn"))
        self._event(contract.TurnStarted, turn_id, profile_id=self.profile_id, source="user")
        self._event(contract.MessageUser, turn_id, content=prompt, profile_id=self.profile_id)
        if reply:
            self._event(contract.MessageAssistant, turn_id, content=reply, model=self.model)
        for name, tool_input, result, is_error in tools:
            call_id = "toolu_seed_" + self._id("tool").hex[:16]
            self._event(contract.ToolUse, turn_id, tool_use_id=call_id, name=name,
                        input=tool_input)
            if result is not None:
                self._event(contract.ToolResult, turn_id, tool_use_id=call_id,
                            is_error=is_error, content_preview=result)
        if not finished:
            return
        if answer:
            self._event(contract.MessageAssistant, turn_id, content=answer, model=self.model)
        self._event(contract.TurnCompleted, turn_id, stop_reason="end_turn", usage={
            "tokens_in": 1800, "tokens_out": 240, "cache_read_tokens": 0,
            "cache_creation_tokens": 0, "total_cost_usd": 0.0, "duration_ms": 2400,
            "num_turns": 1 + len(tools)})

    def save(self) -> int:
        from app.db.session_events import append_events

        if self.events:
            append_events(self.session_id, self.events)
        return len(self.events)


def _long_transcript(transcript: Transcript) -> None:
    for number in range(1, LONG_TURNS + 1):
        name, tool_input, result, is_error = _TOOLS[number % len(_TOOLS)]
        answer = (f"Step {number} is done. "
                  + ("The command failed as expected, so nothing changed. " if is_error else "")
                  + "Here is a short summary with `inline code` and a list:\n\n"
                  "- checked the file\n- ran the tool\n- reported back")
        if number % 10 == 0:
            answer += (f"\n\n```python\ndef step_{number}(value: int) -> int:\n"
                       f"    return value * {number}\n```")
        transcript.turn(f"Seeded request {number}: please check step {number}.",
                        reply=f"Looking at step {number} with {name}.",
                        tools=[(name, tool_input, result, is_error)], answer=answer)


def _many_turns(transcript: Transcript) -> None:
    """Long enough to open on its newest turns only, with a prompt that repeats
    on both sides of where it opens."""
    from app.contract import events as contract

    for number in range(1, MANY_TURNS + 1):
        prompt = "continue" if number % 5 == 0 else f"Turn {number}: carry on with part {number}."
        transcript.turn(prompt, answer=f"Part {number} is done.\n\n" + "\n\n".join(
            f"Paragraph {line} about part {number}, long enough to give the reader "
            "something to scroll through on a phone and on a desktop." for line in range(1, 4)))
        # The per-call usage records of a real turn, which show no row.
        completed = transcript.events.pop()
        for call in range(20):
            transcript._event(contract.TurnUsage, completed["turn_id"], usage={
                "input_tokens": 1800, "output_tokens": 240, "model_call_index": call, "cost_usd": 0})
        transcript.events.append(completed)


# ─── provider ───────────────────────────────────────────────────────────────


async def _fake_provider(fake_url: str) -> tuple[str, str]:
    """Create, discover and curate the Fake AI row through the provider API's
    own handlers (the Settings flow: add, Refresh models, save).

    An existing row is reused only once it is curated; one left without a
    default model (cut off between create and save) is discovered and saved
    again rather than handing an empty model to the agent and chats.
    """
    from app.api import model_providers as api
    from app.db.model_providers import get_all_model_providers

    existing = [row for row in get_all_model_providers() if row.get("name") == PROVIDER_NAME]
    if existing and existing[0].get("default_model"):
        return existing[0]["id"], existing[0]["default_model"]
    if existing:
        provider_id = existing[0]["id"]
    else:
        provider_id = (await api.create_provider(api.ModelProviderCreate(
            name=PROVIDER_NAME, provider_type="custom", api_dialect="openai", base_url=fake_url,
            auth_token="dev-fake-key-not-secret",
        ), token="dev-seed")).id
    fetched = await api._fetch_models(provider_id)
    if not fetched.models:
        raise RuntimeError(f"Fake AI at {fake_url} listed no models")
    model = fetched.models[0]["id"]
    await api.update_provider(provider_id, api.ModelProviderUpdate(
        models=fetched.models, default_model=model, small_fast_model=model,
    ), token="dev-seed")
    return provider_id, model


# ─── chats ──────────────────────────────────────────────────────────────────


def _project(project_id: str) -> tuple[str | None, str | None]:
    from app.api.common import require_origin_access

    access = require_origin_access(api_user=None, project_id=project_id)
    return (access.get("legacy") or {}).get("id"), (access.get("project_v2") or {}).get("id")


def _chat(title: str, composite: str, project_id: str | None = None) -> str:
    from app.db import database

    session_id = str(seed_id("chat"))
    legacy, v2 = _project(project_id) if project_id else (None, None)
    database.create_session(session_id=session_id, profile_id=DEV_AGENT_ID, project_id=legacy,
                            project_v2_id=v2, title=title, is_active=True, model=composite)
    return session_id


async def seed_default() -> dict:
    from app.api.projects import create_project_record
    from app.api.sessions_helpers import CreateWorktreeSessionRequest
    from app.api.sessions_worktree import _create_v2_branch_session
    from app.core.config import settings
    from app.core.models import ProjectCreate, ProjectSettings
    from app.db import database
    from app.db.async_database import run_sync
    from app.db.profiles import get_profile, update_profile

    _id_counters.clear()
    fake_url = os.environ.get("SHUFFLE_DEV_FAKE_AI_URL")
    if not fake_url:
        raise RuntimeError("SHUFFLE_DEV_FAKE_AI_URL is not set")
    provider_id, model = await _fake_provider(fake_url)
    composite = f"prov:{provider_id}:{model}"

    ensure_dev_agent()
    config = dict((get_profile(DEV_AGENT_ID) or {}).get("config") or {})
    config.update(provider=provider_id, model=composite)
    update_profile(DEV_AGENT_ID, config=config)
    await run_sync(make_dev_agent_the_default)
    await run_sync(make_fake_ai_the_subagent_default, composite)

    workspace = Path(settings.effective_workspace_dir).resolve()
    # Beside the data and workspace in the launcher's scratch directory: not a
    # folder the workspace lists as a project, and removed with the instance.
    remotes = Path(os.environ.get("SHUFFLE_DEV_REMOTES_DIR") or
                   Path(settings.effective_data_dir).resolve().parent / "remotes")
    projects, remote_urls = {}, {}
    for project_id, name, branch in ((MAIN_PROJECT, "Dev sandbox", True),
                                     (OTHER_PROJECT, "Dev other", False)):
        remote = remotes / f"{project_id}.git"
        await run_sync(make_repository, workspace / project_id, name, second_branch=branch,
                       remote=remote)
        if database.get_project(project_id) is None:
            await create_project_record(ProjectCreate(
                id=project_id, name=name,
                settings=ProjectSettings(default_profile_id=DEV_AGENT_ID)))
        projects[project_id] = str(workspace / project_id)
        remote_urls[project_id] = remote.as_uri()

    chats: dict[str, str] = {}

    def transcript(key: str, title: str, project: str | None = None) -> Transcript:
        chats[key] = _chat(title, composite, project)
        return Transcript(chats[key], DEV_AGENT_ID, model)

    long = transcript("long", "Long transcript (seeded)", MAIN_PROJECT)
    _long_transcript(long)
    long_events = await run_sync(long.save)

    running = transcript("running", "Tool call in progress (seeded)", MAIN_PROJECT)
    running.turn("Run the tests please.", reply="Running them now.",
                 tools=[_TOOLS[0][:3] + (False,)], answer="All tests pass.")
    running.turn("Now run the slow integration suite.", reply="Starting the slow suite.",
                 tools=[("Bash", {"command": "sleep 600 && pytest -q integration",
                                  "description": "Run the slow integration suite"}, None, False)],
                 finished=False)
    await run_sync(running.save)

    cleared = transcript("cleared", "Cleared chat (seeded)", MAIN_PROJECT)
    cleared.turn("This conversation gets cleared.", answer="Understood.")
    await run_sync(cleared.save)
    await run_sync(database.clear_session_conversation, chats["cleared"])

    other = transcript("other_project", "Other project chat (seeded)", OTHER_PROJECT)
    other.turn("What is in this repository?", reply="Let me look.",
               tools=[("Bash", {"command": "ls", "description": "List files"},
                       "README.md\nsrc\ntests", False)],
               answer="A README, a `src` package and a `tests` folder.")
    await run_sync(other.save)

    loose = transcript("no_project", "Quick question (seeded)")
    loose.turn("What is 2 + 2?", answer="4.")
    await run_sync(loose.save)

    # The composer's "new branch session" path: the deterministic checkout of
    # an existing branch under the project's .fluid/worktrees.
    _legacy, v2 = await run_sync(_project, MAIN_PROJECT)
    created = await _create_v2_branch_session(
        CreateWorktreeSessionRequest(project_id=MAIN_PROJECT, branch_name=SECOND_BRANCH,
                                     base_branch="main", profile_id=DEV_AGENT_ID,
                                     create_new_branch=False, overrides={"model": composite}),
        await run_sync(database.get_project, MAIN_PROJECT), None,
        await run_sync(_project_v2_row, v2),
    )
    chats["worktree"] = created.session_id
    await run_sync(database.update_session, created.session_id, title="Worktree chat (seeded)")
    worktree = Transcript(created.session_id, DEV_AGENT_ID, model)
    worktree.turn("Which branch is this?", reply="Checking.",
                  tools=[("Bash", {"command": "git branch --show-current",
                                   "description": "Show the branch"}, SECOND_BRANCH, False)],
                  answer=f"This chat works on `{SECOND_BRANCH}` in its own checkout.")
    await run_sync(worktree.save)

    # Four native rows with deliberately heterogeneous markdown costs. Keep
    # existing chats/ids untouched: these session ids use their own namespace
    # names and are seeded after every existing native transcript.
    def boundary_body(cost: int) -> str:
        if cost < 100:
            return "Boundary prompt"
        length = (cost - 64) * 4
        prefix = "```text\nBoundary\n```\n\n"
        line = "- A readable boundary row with **bold text**.\n"
        return (prefix + line * ((length + len(line) - 1) // len(line)))[:length]

    for key, costs in (("boundary_overlap", (65, 6000, 65, 9000)),
                       ("boundary_disjoint", (65, 9000, 9000, 65))):
        chats[key] = str(uuid.uuid5(_ID_NAMESPACE, f"chat:{key}"))
        await run_sync(database.create_session, session_id=chats[key],
                       profile_id=DEV_AGENT_ID, title=f"{key} (seeded)",
                       is_active=True, model=composite)
        boundary = Transcript(chats[key], DEV_AGENT_ID, model)
        content = [boundary_body(cost) for cost in costs]
        for prompt, answer in zip(content[::2], content[1::2]):
            boundary.turn(prompt, answer=answer)
        await run_sync(boundary.save)

    # Settled, so no other journey's sidebar shows it.
    chats["many_turns"] = str(uuid.uuid5(_ID_NAMESPACE, "chat:many_turns"))
    await run_sync(database.create_session, session_id=chats["many_turns"],
                   profile_id=DEV_AGENT_ID, title="Many turns (seeded)",
                   is_active=False, model=composite)
    many = Transcript(chats["many_turns"], DEV_AGENT_ID, model)
    await run_sync(_many_turns, many)
    await run_sync(many.save)

    from scripts.devloop.fake_agy import seed_usage

    await run_sync(seed_usage)
    from app.core import claude_accounts, claude_api_models

    # Seed an inactive test key only when the catalog resolves to the fake.
    # Subscription stays active and the fake key cannot run a paid query.
    try:
        claude_api_models._catalog_url(claude_api_models.DEV_KEY)
    except claude_api_models.CatalogError:
        pass
    else:
        await run_sync(claude_accounts.add_api_key, claude_api_models.DEV_KEY, activate=False)
    return {
        "provider_id": provider_id, "model": model, "agent_id": DEV_AGENT_ID,
        "projects": projects, "remotes": remote_urls, "worktree_path": created.worktree_path,
        "chats": chats, "long_chat_events": long_events,
        "claude_cli": await seed_claude_cli(),
        "voice": await seed_voice(fake_url),
    }


# ─── voice calls (the dev loop's fake voice provider) ───────────────────────


#: ``up --voice-engine`` → (provider name, provider type, engine id).
VOICE_SETUPS = {
    "gpt-live": ("Fake voice (dev, GPT Live)", "openai", "gpt-live-1"),
    # Same dummy OpenAI row; GPT-Live-1.2 runs over WebRTC with live video
    # where the fake's answerer is up (scripts.devloop.fake_voice_rtc).
    "gpt-live-1.2": ("Fake voice (dev, GPT Live)", "openai", "gpt-live-1.2"),
    "grok": ("Fake voice (dev, Grok)", "xai", "grok-voice-latest"),
}


async def seed_voice(fake_ai_url: str) -> dict:
    """Voice calls on, on the engine ``SHUFFLE_DEV_VOICE_ENGINE`` names.

    One OpenAI and one xAI provider row with a dummy key fund the GPT Live and
    Grok engines, created and selected through the Settings handlers. Only
    when the app resolves voice calls to the dev loop's fake
    (``app.core.voice_endpoints``), so no call can reach a real provider with
    them. The rows list no chat models, and their base URL is the fake AI, so
    nothing else in the app sends them anywhere either.
    """
    from app.api import model_providers as api
    from app.api.settings import VoiceSettingsUpdateRequest, update_voice_settings
    from app.core.voice_endpoints import fake_voice_origin
    from app.db.model_providers import get_all_model_providers

    if fake_voice_origin() is None:
        return {"skipped": "voice calls do not resolve to the dev loop's fake voice provider"}
    engine = os.environ.get("SHUFFLE_DEV_VOICE_ENGINE") or "gpt-live"
    if engine not in VOICE_SETUPS:
        raise RuntimeError(f"unknown SHUFFLE_DEV_VOICE_ENGINE {engine!r}")
    existing = {row.get("name"): row["id"] for row in get_all_model_providers()}
    providers = {}
    for key, (name, provider_type, _model) in VOICE_SETUPS.items():
        if name not in existing:  # Engines on one provider row share it.
            existing[name] = (await api.create_provider(api.ModelProviderCreate(
                name=name, provider_type=provider_type, base_url=fake_ai_url,
                auth_token="dev-fake-voice-key-not-secret",
            ), token="dev-seed")).id
        providers[key] = existing[name]
    model = VOICE_SETUPS[engine][2]
    await update_voice_settings(VoiceSettingsUpdateRequest(
        voice_mode_enabled=True, voice_model=model, voice_provider_id=providers[engine],
    ), token="dev-seed")
    return {"engine": engine, "model": model, "providers": providers}


#: The composer's agent pick (frontend composer-preferences ``composer.profile``).
COMPOSER_PROFILE_KEY = "composer.profile"


def make_dev_agent_the_default() -> None:
    """New chats use the Dev agent (and so the Fake AI) without a click.

    The agent browser's preview cookie may not write preferences, so the seed
    stores the composer's pick directly, through the same storage and for the
    same identity the preferences API resolves for an owner request (the
    preview cookie is one).
    """
    from app.core.preference_identity import principal_preference_identity
    from app.db import database

    user_type, user_id = principal_preference_identity({"kind": "admin"})
    database.set_user_preference(user_type, user_id, COMPOSER_PROFILE_KEY, DEV_AGENT_ID)


def make_fake_ai_the_subagent_default(composite: str) -> None:
    """Task and Swarm workers run on the Fake AI without an owner's pick.

    A chat never lists its own agent as a worker target, so the Dev agent's
    workers are other agents, and an agent with no model for the caller's
    provider runs on the owner's subagent default. Unset, every Task or Swarm
    start waits on a "Which model should subagents use?" card. A default
    already set (picked on this instance) is kept.
    """
    from app.core import subagent_default

    if not subagent_default.read().model:
        subagent_default.write(composite)


# ─── Claude Code CLI (the dev loop's fake) ──────────────────────────────────


CLAUDE_AGENT_ID = "dev-claude-code"
CLAUDE_MODEL = "sonnet"


def _fake_claude_cli() -> str:
    """The ``claude`` this app would run, when it is the dev loop's fake shim.

    The same PATH-only resolution the delegated leg uses. Anything else (no
    CLI, a real one) raises, so the Claude Code agent is never seeded beside a
    CLI that could reach a real sign-in.
    """
    from app.core.provider.harness_adapter import _resolve_claude_cmd
    from scripts.devloop import fake_claude

    path = _resolve_claude_cmd()[0]
    if not fake_claude.is_fake(path):
        raise RuntimeError(f"the claude on PATH ({path}) is not the dev loop's fake")
    return path


async def seed_claude_cli() -> dict:
    """The **Dev (Claude Code)** agent and one chat on it, when the fake CLI is on PATH.

    The agent picks a Claude model and no provider row, so its turns take the
    delegated leg (the ``claude`` CLI) in subscription mode; the fake reports a
    sign-in for an ``.invalid`` account. No credential is stored anywhere.
    """
    from app.db import database
    from app.db.async_database import run_sync
    from app.db.profiles import create_profile, get_profile

    try:
        cli = await run_sync(_fake_claude_cli)
    except Exception as exc:  # noqa: BLE001 — not seeded, and the status says why
        return {"skipped": f"{type(exc).__name__}: {exc}"}
    if get_profile(CLAUDE_AGENT_ID) is None:
        create_profile(
            CLAUDE_AGENT_ID, "Dev (Claude Code)",
            "Seeded by the dev loop. Runs on the fake Claude Code CLI "
            "(scripts/devloop/fake_claude): no model, no network, no credential.",
            {"system_prompt": {"type": "preset", "preset": "claude_code"},
             "model": CLAUDE_MODEL},
            if_absent=True,
        )
    legacy, v2 = await run_sync(_project, MAIN_PROJECT)
    session_id = str(seed_id("chat"))
    await run_sync(lambda: database.create_session(
        session_id=session_id, profile_id=CLAUDE_AGENT_ID, project_id=legacy,
        project_v2_id=v2, title="Claude Code CLI (seeded)", is_active=True,
        model=CLAUDE_MODEL))
    return {"agent_id": CLAUDE_AGENT_ID, "chat": session_id, "cli": cli}


def _project_v2_row(project_v2_id: str | None) -> dict | None:
    if not project_v2_id:
        return None
    from app.db import projects_v2

    return projects_v2.get_project_v2(project_v2_id)


async def seed_long() -> dict:
    from scripts.devloop.seed_long import seed_long as apply_long

    return await apply_long()


async def seed_empty() -> dict:
    """Worker B has no local projects; it learns shared rows through enrollment."""
    return {"projects": {}, "chats": {}}


SEEDS = {"default": seed_default, "long": seed_long, "empty": seed_empty}


def _write_result(result: dict) -> None:
    path = os.environ.get("SHUFFLE_DEV_SEED_FILE")
    if path:
        Path(path).write_text(json.dumps(result, indent=2), encoding="utf-8")


#: ``seed.json`` error for a seed an earlier start began but never finished.
PARTIAL_SEED = ("partial seed from an interrupted start; run `down` then `up` for a fresh "
                "instance")


def _record(name: str) -> dict | None:
    from app.db import database

    raw = database.get_system_setting(f"dev_seed:{name}")
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        record = None
    return record if isinstance(record, dict) else {"state": "started"}


def _save_record(name: str, record: dict) -> None:
    from app.db import database

    database.set_system_setting(f"dev_seed:{name}", json.dumps(record))


async def seed(name: str) -> None:
    """Run seed ``name`` at most once per data directory; record the outcome."""
    from app.db.async_database import run_sync

    if name not in SEEDS:
        _write_result({"ok": False, "seed": name,
                       "error": f"unknown seed {name!r}; known: {', '.join(sorted(SEEDS))}"})
        logger.error("Unknown dev seed %r", name)
        return
    record = await run_sync(_record, name)
    if record is not None:
        state = record.get("state")
        if state == "done":
            result = record.get("result") or {}
            _write_result({"ok": True, "seed": name, "reused": True, **result})
            logger.info("Dev seed %r already applied to this data directory", name)
            return
        error = PARTIAL_SEED
        if state == "failed":
            error = (f"the seed failed on an earlier start ({record.get('error')}); run `down` "
                     "then `up` for a fresh instance")
        _write_result({"ok": False, "seed": name, "error": error})
        logger.error("Dev seed %r not re-run: %s", name, error)
        return
    # Before any write: a start cut off past here leaves "started" behind,
    # which the next start reports instead of seeding a second copy.
    await run_sync(_save_record, name, {"state": "started"})
    try:
        result = await SEEDS[name]()
    except Exception as exc:
        logger.exception("Dev seed %r failed", name)
        error = f"{type(exc).__name__}: {exc}"
        await run_sync(_save_record, name, {"state": "failed", "error": error})
        _write_result({"ok": False, "seed": name, "error": error})
        return
    await run_sync(_save_record, name, {"state": "done", "result": result})
    _write_result({"ok": True, "seed": name, **result})
    logger.info("Dev seed %r applied: %s", name, json.dumps(result))
