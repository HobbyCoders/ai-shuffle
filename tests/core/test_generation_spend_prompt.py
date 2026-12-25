"""Over-threshold generation asks on the regular permission prompt."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Dict, Tuple
from unittest.mock import AsyncMock, patch

import pytest

from app.core import owner_confirm as confirm
from app.core import permission_handler as ph
from app.core.agent_types import PermissionResultAllow, PermissionResultDeny
from app.core.generation_confirmations import SPEND_TOOL, ask_on_prompt
from app.core.generation_resolver import (
    Resolver, bind_turn_context, clear_turn_context, continues_approved_generation, turn_context,
)
from app.core.query_options import _continues_approved_generation, _generation_context, _is_interactive_run
from app.services.fal_schema import ParamField
from tests.core.test_approval_pending_message_delivery import (  # noqa: F401
    _pending, _steers, _wakes, assistant_fixture, clean_confirm, decide, home,
    no_connector_delivery, no_gateway_listener, no_push, owner_says, quiet_scheduler,
    reset_backfill_memo_on_setup, reset_interaction_wait_state,
)
from tests.core.test_generation_resolver import FakeBackend, candidate
from tests.core.test_media_edit_spend_gate import EDITS, generating as generating, rig as rig


CANDIDATE = SimpleNamespace(
    price={"currency": "USD", "total": "0.25"}, model="model-a", account="account-a",
    worker="worker-a", options={"size": "square"}, priced_by=None, notice=None,
)


async def _ask(decision):
    calls = []

    async def route(kwargs, request_fn):
        calls.append(kwargs)
        return decision

    with patch("app.core.provider_agent_approvals.route_permission", new=route):
        return await ask_on_prompt("session-1", "profile-1", "image", CANDIDATE, "a tree"), calls[0]


async def test_approval_on_the_prompt_lets_it_run():
    outcome, request = await _ask(PermissionResultAllow())
    assert outcome is None
    assert request["tool_name"] == SPEND_TOOL and request["session_id"] == "session-1"
    assert "$0.25" in request["title"] and "model-a" in request["title"]
    # Asked whatever the mode or saved rules say: spending always asks.
    assert request["skip_saved_rules"] is True and request["safety_check"] is True
    assert request["tool_input"]["prompt"] == "a tree"


async def test_the_price_is_the_whole_runs_and_reads_as_money(monkeypatch):
    for total, shown in (("0.6", "$0.60 in total"), ("2", "$2.00 in total"), ("0.0125", "$0.0125 in total")):
        monkeypatch.setattr(CANDIDATE, "price", {"currency": "USD", "total": total})
        _, request = await _ask(PermissionResultAllow())
        assert f"Spend about {shown}" in request["title"]


async def test_decline_returns_why():
    outcome, _ = await _ask(PermissionResultDeny(message="No thanks"))
    assert outcome == "No thanks"


async def test_a_decline_with_no_message_still_reads_as_declined():
    outcome, _ = await _ask(PermissionResultDeny(message=""))
    assert "did not approve" in outcome


COSTLY = {"currency": "USD", "unit": "item", "amount": "0.25", "total": "0.25", "status": "estimated"}
SESSION_ROW = {"id": "row", "profile_id": "assistant-agent"}
Home = Tuple[str, str]


def _context_for(home_id: str, overrides: Dict[str, Any]) -> Any:
    """The turn's real generation context, as ``query_options`` builds it."""
    return _generation_context(
        {}, SESSION_ROW, None, session_id=home_id,
        unattended=not _is_interactive_run(overrides, SESSION_ROW),
        continues_approval=_continues_approved_generation(overrides, SESSION_ROW),
        turn_source=overrides["turn_source"],
    )


def _executed(backend: FakeBackend) -> int:
    return sum(call[0] == "execute" for call in backend.calls)


async def test_a_generation_approved_after_its_turn_ended_runs_exactly_once(
    home: Home, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    home_id, _ = home
    _steers(monkeypatch)
    costly = replace(candidate(), price=dict(COSTLY))
    backend = FakeBackend([costly])
    resolver = Resolver(backend)
    args = {"prompt": "a tree", "source": costly.account, "model": costly.model}

    # The prompt waits; the owner sends another message; the call is let go.
    first = asyncio.create_task(resolver.generate("image", args, _context_for(home_id, {"turn_source": "user"})))
    [request] = await _pending(home_id)
    await owner_says(home_id, "and also check CI")
    parked = await asyncio.wait_for(first, 12.0)
    assert parked["status"] == "refused" and parked["reason"] == "declined"
    assert _executed(backend) == 0

    # That turn has ended by now. Approve wakes the agent with a one-use pass.
    await decide(home_id, request, "allow")
    [wake] = _wakes(home_id)
    assert wake["source"] == "wakeup"
    wake_context = _context_for(home_id, {
        "turn_source": "wakeup",
        "continues_approved_generation": continues_approved_generation(wake["payload"]),
    })
    assert wake_context.unattended is True and wake_context.approved_wake_prompt is not None
    assert confirm.arm_pass(home_id, wake["payload"], wake["id"])

    # The retry is admitted without asking again, and is submitted once.
    retry = await asyncio.wait_for(resolver.generate("image", args, wake_context), 5.0)
    assert retry["status"] == "completed"
    assert _executed(backend) == 1
    assert confirm.pending_requests(home_id) == []

    # The same call again is a new spend, and nobody approved that one.
    again = await asyncio.wait_for(resolver.generate("image", args, wake_context), 5.0)
    assert again["status"] == "skipped" and _executed(backend) == 1
    assert confirm.pending_requests(home_id) == []


@pytest.mark.parametrize("approved,other", [({}, {"prompt": "Extend video"}), ({"prompt": "Extend video"}, {})],
                         ids=["none approved", "the label approved"])
async def test_a_parked_approval_tells_no_prompt_from_the_tools_label(
    home: Home, monkeypatch: pytest.MonkeyPatch, rig, approved, other,  # noqa: F811
) -> None:
    home_id, _ = home
    _steers(monkeypatch)
    rig.rate["unit_price"] = "0.25"

    def call(args, overrides):
        context = _context_for(home_id, overrides)
        bind_turn_context(SimpleNamespace(aih_generation_context=context), session_id=home_id)
        return rig.call("extendVideo", args, context=context, bind=False)

    first = asyncio.create_task(call(approved, {"turn_source": "user"}))
    [request] = await _pending(home_id)
    assert request["tool_input"]["prompt"] == approved.get("prompt", "")
    await owner_says(home_id, "and also check CI")
    assert (await asyncio.wait_for(first, 12.0))["reason"] == "declined"
    await decide(home_id, request, "allow")
    [wake] = _wakes(home_id)
    assert confirm.arm_pass(home_id, wake["payload"], wake["id"])
    woken = {"turn_source": "wakeup", "continues_approved_generation": continues_approved_generation(wake["payload"])}

    assert (await call(other, woken))["status"] == "skipped" and rig.sent == []
    assert (await call(approved, woken))["status"] == "completed"
    assert [args["input"].get("prompt") for _, args in rig.sent] == [approved.get("prompt")]
    clear_turn_context(home_id, expected=turn_context(home_id))


@pytest.mark.parametrize("later", ["0.25", "0.30"], ids=["same price", "other price"])
async def test_a_parked_approval_is_for_the_account_it_was_given_for(
    home: Home, monkeypatch: pytest.MonkeyPatch, later: str,  # noqa: F811
) -> None:
    class Keyed(FakeBackend):
        account = "account-of-key-a"

        async def prepare(self, candidate, options, prompt):
            prepared = await super().prepare(candidate, options, prompt)
            prepared.priced_by = self.account
            return prepared

    home_id, _ = home
    _steers(monkeypatch)
    monkeypatch.setattr("app.core.generation_jobs.cut_off", AsyncMock(return_value=None))
    costly = replace(candidate(source="fal", account="fal-ai"), price=dict(COSTLY))
    backend = Keyed([costly])
    resolver = Resolver(backend)
    args = {"prompt": "a tree", "source": "fal", "model": costly.model}
    first = asyncio.create_task(resolver.generate("image", args, _context_for(home_id, {"turn_source": "user"})))
    [request] = await _pending(home_id)
    await owner_says(home_id, "and also check CI")
    assert (await asyncio.wait_for(first, 12.0))["status"] == "refused"

    # The key is replaced while the prompt waits, then the owner approves.
    backend.account, backend.entries = "account-of-key-b", [replace(costly, price={**COSTLY, "amount": later, "total": later})]
    await decide(home_id, request, "allow")
    [wake] = _wakes(home_id)
    assert confirm.arm_pass(home_id, wake["payload"], wake["id"])
    wake_context = _context_for(home_id, {
        "turn_source": "wakeup",
        "continues_approved_generation": continues_approved_generation(wake["payload"]),
    })
    refused = await asyncio.wait_for(resolver.generate("image", args, wake_context), 5.0)
    assert refused["status"] == "refused" and refused["reason"] == "account_changed" and "key was changed" in refused["error"]
    assert not any(call[0] in ("reserve", "execute") for call in backend.calls)

    # Nothing was spent, so the approval still covers the account it names.
    backend.account, backend.entries = "account-of-key-a", [costly]
    assert (await asyncio.wait_for(resolver.generate("image", args, wake_context), 5.0))["status"] == "completed"
    assert _executed(backend) == 1


@pytest.mark.parametrize("tool,args,other", [
    ("generateImage", {"prompt": "a hat"}, {"options": {"num_images": 3}}),  # the remembered choice makes two
    ("runFalModel", {"endpoint_id": "vendor/picture", "input": {"prompt": "a hat", "num_images": 2}},
     {"input": {"prompt": "a hat", "num_images": 3}}),
])
async def test_a_tool_call_repeated_as_it_was_is_the_approved_one(
    home: Home, monkeypatch: pytest.MonkeyPatch, generating, tool, args, other,  # noqa: F811
) -> None:
    home_id, _ = home
    _steers(monkeypatch)
    generating.rate["unit_price"] = "0.06"
    generating.extra_fields = (ParamField("num_images", type="integer", default=1),)
    monkeypatch.setitem(EDITS, tool, (args, "IMAGE_MODEL", "vendor/picture", "image_url"))
    remembered = {"image": {"source": "fal", "account": "fal-ai", "model": "vendor/picture", "options": {"num_images": 2}}}

    def call(overrides, **changed):
        context = replace(_context_for(home_id, overrides), remembered_choices=remembered, choices_loader=None)
        bind_turn_context(SimpleNamespace(aih_generation_context=context), session_id=home_id)
        return generating.call(tool, changed, context=context, bind=False)

    first = asyncio.create_task(call({"turn_source": "user"}))
    [request] = await _pending(home_id)
    assert request["tool_input"]["options"]["num_images"] == 2 and request["tool_input"]["price"] == "0.12"
    await owner_says(home_id, "and also check CI")
    assert (await asyncio.wait_for(first, 12.0))["reason"] == "declined"
    await decide(home_id, request, "allow")
    [wake] = _wakes(home_id)
    assert confirm.arm_pass(home_id, wake["payload"], wake["id"])
    woken = {"turn_source": "wakeup", "continues_approved_generation": continues_approved_generation(wake["payload"])}

    assert (await call(woken, **other))["status"] == "skipped" and generating.sent == []
    assert (await call(woken))["status"] == "completed"
    assert (await call(woken))["status"] == "skipped", "one approval, one run"
    assert [sent["input"]["num_images"] for _, sent in generating.sent] == [2]
    clear_turn_context(home_id, expected=turn_context(home_id))


@pytest.mark.parametrize("other", [
    {"prompt": "a different picture"},
    {"prompt": "a tree", "account": "other-account"},
])
async def test_an_approval_covers_only_the_call_it_named(
    home: Home, monkeypatch: pytest.MonkeyPatch, other: Dict[str, Any],  # noqa: F811
) -> None:
    home_id, _ = home
    _steers(monkeypatch)
    costly = replace(candidate(), price=dict(COSTLY))
    cheap = replace(candidate(account="other-account"), price={**COSTLY, "amount": "0.05", "total": "0.05"})
    backend = FakeBackend([costly, cheap])
    resolver = Resolver(backend)
    args = {"prompt": "a tree", "source": costly.account, "model": costly.model}

    first = asyncio.create_task(resolver.generate("image", args, _context_for(home_id, {"turn_source": "user"})))
    [request] = await _pending(home_id)
    await owner_says(home_id, "and also check CI")
    assert (await asyncio.wait_for(first, 5.0))["status"] == "refused"
    await decide(home_id, request, "allow")
    [wake] = _wakes(home_id)
    assert confirm.arm_pass(home_id, wake["payload"], wake["id"])
    wake_context = _context_for(home_id, {
        "turn_source": "wakeup",
        "continues_approved_generation": continues_approved_generation(wake["payload"]),
    })

    unrelated = {"source": cheap.account, "model": cheap.model, **other}
    unrelated.pop("account", None)
    output = await asyncio.wait_for(resolver.generate("image", unrelated, wake_context), 5.0)

    assert output["status"] == "skipped" and output["reason"] == "no_stored_choice"
    assert _executed(backend) == 0
    # The approved call is still there to spend it, exactly once.
    retry = await asyncio.wait_for(resolver.generate("image", args, wake_context), 5.0)
    assert retry["status"] == "completed" and _executed(backend) == 1


async def test_a_wake_without_a_generation_approval_stays_unattended(
    home: Home,  # noqa: F811
) -> None:
    home_id, _ = home
    costly = replace(candidate(), price=dict(COSTLY))
    backend = FakeBackend([costly])
    context = _context_for(home_id, {
        "turn_source": "wakeup",
        "continues_approved_generation": continues_approved_generation(
            {confirm.PASS_KEY: {"tool_name": "Bash", "tool_input": {"command": "ls"}, "interaction_id": "x"}}),
    })
    assert context.unattended is True and context.spend_prompt is None and context.approved_wake_prompt is None
    output = await Resolver(backend).generate("image", {"prompt": "a tree", "source": costly.account}, context)
    assert output["status"] == "skipped" and _executed(backend) == 0


@pytest.mark.parametrize("payload,expected", [
    (None, False),
    ({}, False),
    ({confirm.PASS_KEY: {"tool_name": SPEND_TOOL, "interaction_id": "x"}}, True),
    ({confirm.PASS_KEY: {"tool_name": "mcp__ai-tools__generateImage", "interaction_id": "x"}}, False),
    ({confirm.PASS_KEY: {"tool_name": "Bash", "interaction_id": "x"}}, False),
])
def test_only_an_approved_generation_continues(payload, expected):
    assert continues_approved_generation(payload) is expected


def test_a_worker_or_automation_never_becomes_interactive():
    overrides = {"turn_source": "wakeup", "continues_approved_generation": True}
    assert _continues_approved_generation(overrides, SESSION_ROW)
    for blocked in ({"is_worker": True}, {"automation_id": "a"}, {"hidden": True}, {"mode": "voice"}):
        assert not _continues_approved_generation(overrides, {**SESSION_ROW, **blocked})


async def test_a_prompt_answered_while_the_call_still_waits_needs_no_wake(
    home: Home,  # noqa: F811
) -> None:
    home_id, _ = home
    costly = replace(candidate(), price=dict(COSTLY))
    backend = FakeBackend([costly])
    args = {"prompt": "a tree", "source": costly.account, "model": costly.model}
    task = asyncio.create_task(Resolver(backend).generate(
        "image", args, _context_for(home_id, {"turn_source": "user"})))
    [request] = await _pending(home_id)
    await ph.permission_handler.respond(request["request_id"], home_id, "allow", broadcast_func=AsyncMock())
    assert (await asyncio.wait_for(task, 12.0))["status"] == "completed"
    assert _executed(backend) == 1 and _wakes(home_id) == []


@pytest.mark.parametrize("fresh,runs", [
    ({"at_least": "8.46"}, False),       # the least it costs has doubled
    ({}, False),                         # or is no longer known
    ({"at_least": "4.230", "typical": "9"}, True),  # what it usually costs is only shown
])
async def test_an_unpriced_approval_covers_the_least_the_run_costs(
    home: Home, monkeypatch: pytest.MonkeyPatch, fresh: Dict[str, Any], runs: bool,  # noqa: F811
) -> None:
    from app.core.generation_resolver import UNKNOWN_PRICE
    home_id, _ = home
    _steers(monkeypatch)
    unpriced = {**UNKNOWN_PRICE, "reason": "depends_on_input", "detail": "It depends.", "rate": {"amount": "0.14", "unit": "seconds"}}
    entry = replace(candidate(source="fal", account="fal-ai", model="vendor/model"), price={**unpriced, "at_least": "4.23"})
    backend = FakeBackend([entry])
    backend.local_worker = lambda: entry.worker
    backend.reserve_amount = AsyncMock(return_value=True)
    resolver, args = Resolver(backend), {"prompt": "a tree", "source": "fal", "model": entry.model}

    first = asyncio.create_task(resolver.generate("image", args, _context_for(home_id, {"turn_source": "user"})))
    [request] = await _pending(home_id)
    await owner_says(home_id, "and also check CI")
    assert (await asyncio.wait_for(first, 12.0))["status"] == "refused"
    await decide(home_id, request, "allow")
    [wake] = _wakes(home_id)
    assert confirm.arm_pass(home_id, wake["payload"], wake["id"])
    wake_context = _context_for(home_id, {
        "turn_source": "wakeup", "continues_approved_generation": continues_approved_generation(wake["payload"])})

    entry.price = {**unpriced, **fresh}
    output = await asyncio.wait_for(resolver.generate("image", args, wake_context), 5.0)
    assert (_executed(backend) == 1) is runs and (output["status"] == "completed") is runs, output
