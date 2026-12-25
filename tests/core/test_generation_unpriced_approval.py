"""INTERACTIVE_UNPRICED_APPROVAL: the one owner-approved run of an unpriced fal
model. Every other context keeps refusing. Fakes only; nothing is submitted."""
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.core import generation_resolver
from app.core.generation_resolver import Candidate, Resolver, RunContext, UNKNOWN_PRICE
from app.services import fal_pricing

UNPRICED = {**UNKNOWN_PRICE, "reason": "billed_by_usage", "detail": "fal bills this model by what each run uses.",
            "rate": {"amount": "0.30", "unit": "seconds"}}


class Backend:
    def __init__(self, price=UNPRICED, worker="here"):
        self.entry = Candidate("fal", "fal", worker, "vendor/model", "video", True, price=dict(price))
        self.calls = []
        self.cap = True
        self.reprice = None  # fal's price on a later (post-approval) read

    def local_worker(self):
        return "here"

    async def catalog(self, kind, **kw):
        return [self.entry]

    async def prepare(self, c, options, prompt):
        self.calls.append(("prepare", c.model))
        if self.reprice is not None and any(call[0] == "prepare" for call in self.calls[:-1]):
            return replace(c, options=options, price=dict(self.reprice))
        return replace(c, options=options)

    async def reserve(self, c, context):
        raise AssertionError("an unpriced run never reserves a quote")

    async def reserve_amount(self, amount):
        self.calls.append(("reserve", amount))
        return self.cap

    async def execute(self, c, prompt, context):
        self.calls.append(("execute", c.model))
        return {"success": True, "video_url": "/fake"}


ARGS = {"prompt": "a fox", "source": "fal", "model": "vendor/model"}


def chat(prompt):
    return RunContext(session_id="s", unattended=False, owner=True, spend_prompt=prompt)


async def test_owner_approves_one_run_and_one_unit_is_reserved():
    backend, asked = Backend(), AsyncMock(return_value=None)
    output = await Resolver(backend).generate("video", ARGS, chat(asked))
    assert output["status"] == "completed" and output["unpriced_approved"] is True
    assert output["price"]["status"] == "unknown" and output["price"]["total"] is None
    assert [c for c in backend.calls if c[0] != "prepare"] == [("reserve", Decimal("0.30")), ("execute", "vendor/model")]
    asked.assert_awaited_once()


async def test_declined_or_capped_runs_nothing():
    backend = Backend()
    output = await Resolver(backend).generate("video", ARGS, chat(AsyncMock(return_value="No.")))
    assert output["status"] == "refused" and output["reason"] == "declined"
    assert {c[0] for c in backend.calls} == {"prepare"}
    backend.cap = False
    output = await Resolver(backend).generate("video", ARGS, chat(AsyncMock(return_value=None)))
    assert output["reason"] == "daily_cap" and ("execute", "vendor/model") not in backend.calls


@pytest.mark.parametrize("case", ["unattended", "no_prompt", "remote", "no_rate", "flag_off", "agent_confirmed"])
async def test_every_other_context_still_refuses(case, monkeypatch):
    price = {k: v for k, v in UNPRICED.items() if k != "rate"} if case == "no_rate" else UNPRICED
    backend = Backend(price, worker="elsewhere" if case == "remote" else "here")
    asked = AsyncMock(return_value=None)
    context = chat(asked)
    args = dict(ARGS)
    if case == "unattended":
        context = replace(context, unattended=True, job_choice={"source": "fal", "model": "vendor/model"})
    if case in ("no_prompt", "agent_confirmed"):
        context = replace(context, spend_prompt=None)
    if case == "agent_confirmed":
        args.update(confirmed=True, confirmation_token="x" * 32)
    if case == "flag_off":
        monkeypatch.setattr(generation_resolver, "INTERACTIVE_UNPRICED_APPROVAL", False)
    output = await Resolver(backend).generate("video", args, context)
    assert output["status"] in ("refused", "skipped") and {c[0] for c in backend.calls} <= {"prepare"}
    assert output["reason"] in ("price_unavailable", "stored_choice_unpriced")
    asked.assert_not_awaited()
    if output["reason"] == "price_unavailable":
        assert "bills this model by what each run uses" in output["error"]


@pytest.mark.parametrize("reason", sorted(fal_pricing.REASONS))
async def test_only_an_unknown_quantity_at_an_applicable_rate_is_approvable(reason):
    # rate_not_listed (e.g. Seedance at 4k) shows a rate that does not apply to
    # the picked options; missing/failed rates and unreadable units have none.
    backend, asked = Backend({**UNPRICED, "reason": reason}), AsyncMock(return_value=None)
    output = await Resolver(backend).generate("video", ARGS, chat(asked))
    approvable = reason in {"billed_by_usage", "depends_on_input", "needs_option", "length_not_declared"}
    assert (reason in generation_resolver.UNPRICED_APPROVABLE_REASONS) is approvable
    assert (output["status"] == "completed") is approvable and bool(asked.await_count) is approvable
    if not approvable:
        assert output["reason"] == "price_unavailable" and ("execute", "vendor/model") not in backend.calls


@pytest.mark.parametrize("later", [{**UNPRICED, "rate": {"amount": "3.00", "unit": "seconds"}},
                                   {**UNPRICED, "rate": {"amount": "0.29", "unit": "seconds"}},
                                   {"currency": "USD", "unit": "video", "amount": "5", "total": "5", "status": "estimated"}])
async def test_a_price_change_while_waiting_for_approval_is_requoted_not_submitted(later):
    backend, asked = Backend(), AsyncMock(return_value=None)
    backend.reprice = later
    output = await Resolver(backend).generate("video", ARGS, chat(asked))
    assert output["status"] == "refused" and output["reason"] == "price_changed" and output["price"] == later
    assert not any(c[0] in ("reserve", "execute") for c in backend.calls)


def test_permission_prompt_states_the_rate_and_no_bound():
    from app.core.generation_confirmations import spend_request, unpriced_question
    entry = Backend().entry
    request = spend_request("video", entry, "a fox")
    assert request["price"] == "not bounded" and request["rate"] == "$0.30 per second"
    question = unpriced_question("video", entry)
    assert "$0.30 per second" in question and "not bounded" in question


@pytest.mark.parametrize("amount", ["0", "0.00", "-1", "NaN"])
async def test_a_rate_of_zero_is_never_approvable(amount):
    """It would reserve nothing, which even a day at its cap allows."""
    from app.core import generation_budget, spending_limits
    price = {**UNPRICED, "typical": "0.02", "rate": {"amount": amount, "unit": "seconds"}}
    backend, asked = Backend(price), AsyncMock(return_value=None)
    assert generation_budget.reserve("20") and spending_limits.status()["limit_reached"]

    async def reserve(value):
        return generation_budget.reserve(value)
    backend.reserve_amount = reserve
    output = await Resolver(backend).generate("video", ARGS, chat(asked))
    assert output["status"] == "refused" and ("execute", "vendor/model") not in backend.calls
    asked.assert_not_awaited()
    # A real rate is asked about, then stopped by the cap.
    backend.entry.price = dict(UNPRICED)
    output = await Resolver(backend).generate("video", ARGS, chat(asked))
    assert output["reason"] == "daily_cap" and ("execute", "vendor/model") not in backend.calls
    assert fal_pricing.rate_of({"unit_price": amount, "unit": "seconds", "currency": "USD"}) is None


async def test_the_reserve_is_the_largest_known_cost():
    for more, reserved in (({"at_least": "4.23"}, "4.23"), ({"at_least": "0.1", "typical": "0.9"}, "0.9"), ({"at_least": "0.1"}, "0.30")):
        backend = Backend({**UNPRICED, **more})
        await Resolver(backend).generate("video", ARGS, chat(AsyncMock(return_value=None)))
        assert ("reserve", Decimal(reserved)) in backend.calls
