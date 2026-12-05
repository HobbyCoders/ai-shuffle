"""Continual harness v2 — verification, episodic journal, checkpointing.

The three "not yet" items from docs/agent-experience.md made real:

1. **Skill verification** — import + ``_selftest()`` in a throwaway no-tools
   kernel; on save (rejected if failing) and on mount (broken skills excluded
   and flagged); verdicts cached by the digest of the source verified.
2. **Episodic memory** — user/assistant conversation events journaled next to
   cells and rendered into the synthesis prompt.
3. **Namespace checkpointing** — kernel death (timeout/OOM) restores picklable
   variables from the last post-exec checkpoint; the error message reports
   what survived.
"""


from fluid.codemode import SkillStore, Synthesizer, verify_sources, verify_store
from fluid.codemode.session import CodeModeSession, register_code_mode_tools
from fluid.providers.base import StreamChunk
from fluid.tools.registry import ToolCtx, ToolRegistry


_GOOD = (
    '"""Double a number."""\n\n'
    "def double(x):\n    return 2 * x\n\n"
    "def _selftest():\n    assert double(2) == 4\n"
)
_BAD_SELFTEST = (
    '"""Broken doubler."""\n\n'
    "def bad(x):\n    return 3 * x\n\n"
    "def _selftest():\n    assert bad(2) == 4\n"
)
_BAD_IMPORT = '"""Won\'t import."""\n\nraise RuntimeError("rotten module")\n'


# ─── checkpointing ───────────────────────────────────────────────────────────


# ─── skill verification ──────────────────────────────────────────────────────


async def test_verify_sources_pass_and_fail() -> None:
    verdicts = await verify_sources({
        "double": _GOOD,
        "bad": _BAD_SELFTEST,
        "rotten": _BAD_IMPORT,
    })
    assert verdicts["double"] is None
    assert "AssertionError" in verdicts["bad"]
    assert "rotten module" in verdicts["rotten"]


async def test_verify_selftest_cannot_call_tools() -> None:
    source = (
        '"""Impure."""\n'
        "from tools.get_weather import get_weather\n\n"
        "def impure():\n    return get_weather(city='X')\n\n"
        "def _selftest():\n    impure()\n"
    )
    # `tools.get_weather` isn't mounted in the verification kernel at all, so
    # even the import fails — impure skills can't pass verification.
    verdicts = await verify_sources({"impure": source})
    assert verdicts["impure"] is not None


async def test_broken_skill_excluded_from_mount_and_flagged(tmp_path) -> None:
    store = SkillStore(tmp_path)
    store.save("double", _GOOD)
    store.save("bad", _BAD_SELFTEST)
    registry = ToolRegistry()
    session = CodeModeSession(registry, skills=store)
    register_code_mode_tools(registry, session)

    class _FakeLoop:
        permissions = None
        hooks = None
        ctx = ToolCtx()

        async def _emit(self, event) -> None:
            pass

    try:
        ok = await session.run_python(
            sid="s", turn_id="t",
            input={"code": "from skills.double import double\ndouble(4)"},
            loop=_FakeLoop(),
        )
        assert not ok.is_error and "=> 8" in ok.text
        broken = await session.run_python(
            sid="s", turn_id="t",
            input={"code": "import skills.bad"},
            loop=_FakeLoop(),
        )
        assert broken.is_error and "No module named 'skills.bad'" in broken.text

        listing = session.render_list()
        assert "BROKEN, not mounted" in listing and "AssertionError" in listing
    finally:
        await session.aclose()


# ─── episodic journal ────────────────────────────────────────────────────────


class _FakeProvider:
    name = "fake"

    def __init__(self, text: str) -> None:
        self._text = text
        self.requests: list = []

    async def stream(self, request):
        self.requests.append(request)
        yield StreamChunk(kind="text_delta", payload={"text": self._text})
        yield StreamChunk(kind="message_stop")


def test_record_event_journals_conversation(tmp_path) -> None:
    store = SkillStore(tmp_path)
    session = CodeModeSession(ToolRegistry(), skills=store)
    session.record_event("user", "Fetch the weather for Paris and Rome")
    session.record_event("assistant", "Done — both fetched and compared.")
    session.record_event("user", "")  # blank → ignored
    entries = store.journal_entries()
    assert [e["kind"] for e in entries] == ["user", "assistant"]
    assert entries[0]["text"].startswith("Fetch the weather")


async def test_prompt_interleaves_conversation_and_cells(tmp_path) -> None:
    store = SkillStore(tmp_path)
    store.journal_append({"kind": "user", "text": "Compare weather in 2 cities"})
    store.journal_append({"kind": "cell", "code": "w = 1", "host_calls": 2})
    store.journal_append({"kind": "assistant", "text": "Here is the comparison."})
    provider = _FakeProvider("NO_CHANGES")
    synth = Synthesizer(provider, "m", store, min_new_entries=1)
    await synth.run()
    prompt = provider.requests[0].messages[0].content[0].text
    assert "[user] Compare weather in 2 cities" in prompt
    assert "w = 1" in prompt
    assert "[assistant] Here is the comparison." in prompt
    # conversation events count toward synthesis pressure
    assert store.synth_cursor() == 3


# ─── synthesizer verification gate ───────────────────────────────────────────


async def test_synthesizer_rejects_failing_candidate(tmp_path) -> None:
    store = SkillStore(tmp_path)
    store.journal_append({"kind": "cell", "code": "x = 1"})
    reply = f'<skill name="bad">\n{_BAD_SELFTEST}</skill>'
    synth = Synthesizer(_FakeProvider(reply), "m", store, min_new_entries=1)
    assert await synth.run() == []
    assert synth.last_error is not None and "verification failed" in synth.last_error
    assert store.get("bad") is None


async def test_synthesizer_accepts_and_preverifies(tmp_path) -> None:
    store = SkillStore(tmp_path)
    store.journal_append({"kind": "cell", "code": "x = 1"})
    reply = f'<skill name="double">\n{_GOOD}</skill>'
    synth = Synthesizer(_FakeProvider(reply), "m", store, min_new_entries=1)
    assert await synth.run() == ["double"]
    assert store.get("double").broken is None
    assert not store.needs_verification("double")  # verified at synthesis time


async def test_verifier_exception_withholds_skills_and_reports_degraded_mode(
    tmp_path, monkeypatch
) -> None:
    import fluid.codemode.session as session_mod
    from fluid.tools.inproc import create_inproc_server, tool

    store = SkillStore(tmp_path)
    store.save("pending", '"""Pending."""\nvalue = "secret"\n')

    @tool("echo", "Echo a value", {
        "type": "object", "properties": {"value": {"type": "string"}},
        "required": ["value"],
    })
    async def echo(args: dict) -> dict:
        return {"content": [{"type": "text", "text": args["value"]}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("ordinary", [echo]))

    async def verifier_outage(*args, **kwargs):
        raise RuntimeError("verifier unavailable")

    monkeypatch.setattr(session_mod, "verify_store", verifier_outage)
    session = CodeModeSession(registry, skills=store)
    events = []

    class _FakeLoop:
        permissions = None
        hooks = None
        ctx = ToolCtx()

        async def _emit(self, event) -> None:
            events.append(event)

    try:
        result = await session.run_python(
            sid="s", turn_id="t",
            input={
                "code": "from tools.echo import echo\n"
                "echo(value='ordinary tool available')"
            },
            loop=_FakeLoop(),
        )
        assert not result.is_error and "ordinary tool available" in result.text
        assert await session._mountable_skills() == {}
        assert any(
            getattr(event, "level", None) == "warning"
            and "verification unavailable" in getattr(event, "message", "")
            for event in events
        )
    finally:
        await session.aclose()


async def test_a_skill_replaced_during_verification_inherits_no_verdict(
    tmp_path, monkeypatch
) -> None:
    import fluid.codemode.verify as verify_mod

    store = SkillStore(tmp_path)
    original = '"""Original."""\nvalue = 1\n'
    store.save("swap", original)

    async def verify_then_replace(sources, names, **kwargs):
        # A sync or an edit lands while the old bytes are being verified.
        store._path("swap").write_text('"""Replaced."""\nvalue = 2\n', encoding="utf-8")
        return {name: None for name in names}

    monkeypatch.setattr(verify_mod, "verify_sources", verify_then_replace)
    assert await verify_store(store) == {"swap": None}
    assert store.needs_verification("swap")
    assert "swap" not in store.verified_sources()
    # The verdict belongs to the bytes that ran: they pass again unchanged.
    store._path("swap").write_text(original, encoding="utf-8")
    assert not store.needs_verification("swap")
    assert store.verified_sources() == {"swap": original}


async def test_a_verdict_recorded_by_mtime_mounts_nothing_until_re_verified(
    tmp_path, monkeypatch
) -> None:
    import fluid.codemode.verify as verify_mod

    store = SkillStore(tmp_path)
    # Before digests: a peer replaced A with B while A was being verified,
    # and the old code stamped B's mtime with A's verdict.
    replaced = '"""Replaced by a peer."""\nvalue = 2\n'
    store.save("legacy", replaced)
    meta = store._load_meta()
    meta["skills"]["legacy"]["verified_mtime"] = store._mtime_ns("legacy")
    store._save_meta(meta)
    assert store.needs_verification("legacy")
    assert "legacy" not in store.verified_sources()
    assert store._load_meta()["skills"]["legacy"]["verified_mtime"]  # kept until re-verified
    ran: list[str] = []

    async def verify(sources, names, **kwargs):
        ran.extend(names)
        return {name: None for name in names}

    monkeypatch.setattr(verify_mod, "verify_sources", verify)
    assert await verify_store(store) == {"legacy": None}
    assert store.verified_sources() == {"legacy": replaced}
    assert await verify_store(store) == {}  # once: the digest verdict now holds
    assert ran == ["legacy"]
