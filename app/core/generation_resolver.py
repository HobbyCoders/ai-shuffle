"""Selection and spending policy shared by the four generation tools.

No credentials, catalog entries or saved defaults belong in tool descriptions.
The caller supplies trusted run context; agents cannot mark a job interactive or
supply their own price. Choice storage is deliberately outside this module.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Callable, Protocol

from app.core.turn_sources import PERSON_PRESENT_TURN_SOURCES

KINDS = ("image", "video", "audio", "3d")
# What runFalModel may return beside media: a reply to read (a caption, a
# transcript, JSON). Never a kind to remember, pin, browse or pick on a card.
TEXT = "text"
# Owner-tunable ceiling for an unconfirmed item OR batch; never round floats here.
CONFIRM_ABOVE_USD = Decimal("0.10")
UNKNOWN_PRICE = {"currency": "USD", "unit": "item", "amount": None, "total": None, "status": "unknown"}
# A verified subscription route with no per-item charge (ChatGPT/SuperGrok plan
# images). It is a known zero, never a substitute for an unknown price.
INCLUDED_PRICE = {"currency": "USD", "unit": "item", "amount": "0", "total": "0", "status": "included"}
SOURCE_NAMES = ("fal", "openai", "xai", "chatgpt", "supergrok")
SOURCE_ALIASES = {"fal.ai": "fal", "fal-ai": "fal", "grok": "supergrok", "chatgpt-plan": "chatgpt", "supergrok-plan": "supergrok"}
# Every failed or unknown-outcome submission carries this, so an unconfirmed
# outcome is never resubmitted (and possibly paid twice) on the agent's own.
DO_NOT_RETRY = "Do not call again without the user's go-ahead."
REMEMBERED_MESSAGE = ("Used the user's remembered choice. They can change it from this result in the chat, "
                      "in Settings > Default models, or by naming another source or model.")
JOB_CHOICE_MESSAGE = ("Used this job's stored choice. Unattended runs ignore any source, account, model or worker "
                      "named in the call; declared options in the call still apply.")
# Where the user picks the model a kind's generation tool uses.
MODEL_SETTINGS = {"image": "Settings > Default models > Images", "video": "Settings > Default models > Video",
                  "audio": "Settings > Default models > Audio and sound", "3d": "Settings > Default models > 3D models"}
JOB_MODEL_SETTING = "the job's Media generation settings (Automations)"
# Used only when the figures (generation_budget.refusal) cannot be read.
DAILY_CAP_MESSAGE = ("Not started: the daily spending cap was reached. Nothing was submitted or charged. Tell the user they can "
                     "wait for the reset at midnight in their time zone, or change Limit per day in Settings > Usage > Spending. "
                     "Do not call again before then unless they say the limit was changed.")
UNREADABLE_SKIP_MESSAGE = ("Generation skipped: the user's saved generation choices could not be read, so this "
                           "unattended run has no known choice to use. Nothing was submitted.")
UNREADABLE_CHOOSE_MESSAGE = (" The user's saved generation choices could not be read, so none was used; "
                             "tell them briefly.")
# The one loosening of "nothing unpriced runs": in a chat turn with the app's
# permission prompt, the person may approve ONE run of a local fal model whose
# total cannot be bounded, after seeing fal's raw rate. Unattended runs, remote
# workers and clients without a prompt keep refusing. Set False to remove it.
INTERACTIVE_UNPRICED_APPROVAL = True
# The unknown-price reasons it covers: fal's listed rate applies to the picked
# options and only the quantity is unknown. Never a missing, failed or
# inapplicable rate (no_pricing_row, pricing_request_failed, rate_not_listed),
# an unreadable unit (unsupported_unit, unless fal says what a run usually
# costs), unvalidated options (schema_unavailable, invalid_options) or a
# prompt-priced call (needs_prompt).
UNPRICED_APPROVABLE_REASONS = frozenset({"billed_by_usage", "depends_on_input", "needs_option", "length_not_declared"})
# Validates saved options alone when a remembered choice fails to prepare.
_NEUTRAL_PROMPT = "A preview of this choice."
# The chat shows a ``choose`` result as a choice card; the pick arrives as the
# user's next message. Listing the options again in prose would duplicate it.
CHOOSE_MESSAGE = ("The user sees these options as a choice card and can remember a pick. "
                  "Do not list them again or pick for them; wait for their reply.")


# Generation tools whose every call passes this module's admission: a stored
# or job choice for unattended runs, a known price, the confirmation threshold
# and the daily cap. searchModels is listed with them although it never
# generates: it is read-only discovery (catalog and prices) and spends nothing.
# The edit tools (generation_sources.EDIT_TOOLS) pass the same admission but
# keep their unattended Ask: a model set in Settings is not a pick to run unasked.
ADMISSION_GATED_TOOLS = frozenset({
    *(f"mcp__ai-tools__{name}" for name in (
        "generateImage", "generateVideo", "generateAudio", "textTo3D", "runFalModel")),
    "GenerateNativeImage", "GenerateNativeVideo",
})
READ_ONLY_GENERATION_TOOLS = frozenset({"mcp__ai-tools__searchModels", "mcp__ai-tools__getGeneration"})
NO_ACTIVE_TURN_MESSAGE = ("Generation skipped: no active turn is available to authorize this call. "
                          "Nothing was submitted; start a new turn to request generation.")


def is_generation_tool(tool_name) -> bool:
    from app.core.background_permissions import canonical

    return canonical(tool_name) in (ADMISSION_GATED_TOOLS | READ_ONLY_GENERATION_TOOLS)


def continues_approved_generation(payload) -> bool:
    """Whether a turn carries the owner's Approve of a generation.

    A prompt can outlive its turn (#523): the owner sends another message, that
    turn ends, and Approve then queues a wake holding a one-use pass for the
    spend. The wake stays unattended, except that it may finish that one call
    (``Resolver.generate``). Only a spend approval names the resolved call
    exactly; a wake holding any other pass stays wholly unattended.
    """
    from app.core.generation_confirmations import SPEND_TOOL
    from app.core.owner_confirm import approved_tool

    return approved_tool(payload) == SPEND_TOOL


def admission_gates_unattended(tool_name, context, *, session_id=None) -> bool:
    """Whether admission replaces Ask: unattended with no person-present source
    or voice-mode session. Unknown/new sources default to admission, not a wait.

    ``context`` must be the current turn's own ``RunContext``
    (:func:`turn_context`), the one the generation tools run under too, and
    belong to ``session_id``. Person-present sources keep Ask; the caller
    separately denies generation when there is no active binding at all.
    """
    return (isinstance(context, RunContext) and context.unattended and not context.voice_mode
            and context.turn_source not in PERSON_PRESENT_TURN_SOURCES
            and bool(context.session_id) and context.session_id == session_id
            and is_generation_tool(tool_name))


@dataclass(frozen=True)
class RunContext:
    session_id: str | None = None
    unattended: bool = True
    owner: bool = False
    api_user_id: str | None = None
    chat_mode: bool = False
    remembered_choice: dict | None = None
    job_choice: dict | None = None
    last_choice: dict | None = None
    # Per-kind account preferences (app.core.generation_choices). The single
    # fields above take precedence for callers that bind one kind.
    remembered_choices: dict | None = None
    last_choices: dict | None = None
    job_choices: dict | None = None
    # The account's saved choices could not be read (database, account service
    # or identity failure). Nothing saved is known, so nothing runs unasked:
    # an unattended run skips, an interactive one asks with the choice card.
    choices_unreadable: bool = False
    # Re-reads the per-kind choices above from the account's store; the host
    # binds it (app.core.query_options). A tool server outlives one turn (the
    # Claude CLI keeps it for the whole session), so a pick remembered or
    # forgotten in conversation must reach the next call, never a snapshot.
    choices_loader: Callable[[], dict] | None = field(default=None, compare=False, repr=False)
    # The turn's source (user, automation, wakeup, voice, ...), host-supplied.
    turn_source: str | None = None
    # Pooled tools must not fall back to their connect-time snapshot between
    # turns. Standalone callers (voice, catalog, peer requests) keep theirs.
    requires_active_turn: bool = False
    voice_mode: bool = False
    # Where the person has the app's permission prompt: asks it about a spend
    # above the threshold. None where there is no prompt to press.
    spend_prompt: Callable | None = field(default=None, compare=False, repr=False)
    # A wake carrying the owner's Approve of one spend (#523): the spend prompt
    # for that one call. Every other call in the wake stays unattended.
    approved_wake_prompt: Callable | None = field(default=None, compare=False, repr=False)
    # Set while that call runs: what to do if it resolves to anything else.
    not_the_approved_call: Callable | None = field(default=None, compare=False, repr=False)
    # False only for the fail-closed context of an idle pooled tool server.
    active_turn: bool = True
    # This call's own wait_for_completion: False answers once fal has the job.
    wait_for_result: bool = True

    def remembered_for(self, kind):
        return self.remembered_choice or (self.remembered_choices or {}).get(kind)

    def last_for(self, kind):
        return self.last_choice or (self.last_choices or {}).get(kind)


# The run context of each session's current turn, stamped when the turn claims
# its pooled client (``bind_turn_context``). A pooled Claude CLI client keeps
# the tool servers built at connect, so their own context can belong to an
# earlier turn: an interactive connect reused by a wake-up, or the reverse.
# The permission callback and every generation call read this one entry, so
# they always agree on unattended, owner, API user, chat lane and choices.
_TURN_CONTEXTS: "OrderedDict[str, RunContext]" = OrderedDict()
_TURN_CONTEXT_LIMIT = 4096


def clear_turn_context(session_id, *, expected: RunContext | None) -> None:
    """Release only this binding; a missing/invalid binding owns nothing."""
    if isinstance(expected, RunContext) and turn_context(session_id) is expected:
        _TURN_CONTEXTS.pop(session_id, None)


def bind_turn_context(options, *, session_id=None, client=None) -> RunContext | None:
    """Bind this turn; invalid options release only the claimed client's entry.

    The engine supplies the claimed session and client explicitly, so a context
    missing its session id cannot retain that client's previous turn or erase
    a binding owned by another client.
    """
    context = getattr(options, "aih_generation_context", None)
    if session_id is None:
        session_id = getattr(options, "aih_session_id", None)
        if not isinstance(session_id, str) or not session_id:
            session_id = context.session_id if isinstance(context, RunContext) else None
    if not isinstance(context, RunContext) or not context.session_id or context.session_id != session_id:
        clear_turn_context(session_id, expected=getattr(client, "generation_context", None))
        if client is not None:
            client.generation_context = None
        return None
    if client is not None:
        client.generation_context = context
    _TURN_CONTEXTS[session_id] = context
    _TURN_CONTEXTS.move_to_end(session_id)
    while len(_TURN_CONTEXTS) > _TURN_CONTEXT_LIMIT:
        _TURN_CONTEXTS.popitem(last=False)
    return context


def turn_context(session_id) -> RunContext | None:
    """The current turn's run context for ``session_id``, if one was bound."""
    return _TURN_CONTEXTS.get(session_id) if session_id else None


async def with_current_choices(context: RunContext) -> RunContext:
    """``context`` with the account's saved choices as they are now.

    A failed read (the loader or its thread raising) is ``unreadable``:
    unattended runs skip, interactive ones ask. So a pick forgotten
    mid-session is never used or charged afterwards.
    """
    if context.choices_loader is None:
        return context
    from app.db.async_database import run_sync

    try:
        choices = await run_sync(context.choices_loader)
        return replace(context, remembered_choices=choices.get("remembered") or {},
                       last_choices=choices.get("last") or {}, job_choices=choices.get("job"),
                       choices_unreadable=bool(choices.get("unreadable")))
    except Exception:  # noqa: BLE001 - never treat a failed read as "nothing saved"
        return replace(context, remembered_choices={}, last_choices={}, job_choices=None,
                       choices_unreadable=True)


def same_backend_identity(a: RunContext, b: RunContext) -> bool:
    """Whether a source backend built for ``a`` may serve ``b`` (same session,
    principal, chat lane and attendance)."""
    return all(getattr(a, key) == getattr(b, key)
               for key in ("session_id", "owner", "api_user_id", "chat_mode", "unattended"))


def context_for_turn(context: RunContext) -> RunContext:
    """One attendance read for generation and preference writes, including idle clients."""
    current = turn_context(context.session_id)
    if current is not None:
        return current
    if context.requires_active_turn:
        # No active turn: no connect-time principal, choices or loader may be
        # reused. Unattended admission skips without looking up any source.
        return RunContext(session_id=context.session_id, requires_active_turn=True, active_turn=False)
    return context


async def current_context(context: RunContext) -> RunContext:
    """The active turn's context (or a standalone caller), with fresh choices."""
    return await with_current_choices(context_for_turn(context))


@dataclass
class Candidate:
    source: str
    account: str
    worker: str
    model: str
    kind: str
    verified: bool
    options: dict = field(default_factory=dict)
    price: dict = field(default_factory=lambda: dict(UNKNOWN_PRICE))
    schema: dict | None = None
    available: bool = True
    reason: str | None = None
    # Which fal account gave ``price``: a hash of its key (Sources.submission_key).
    # Every approval, receipt and peer message that outlives the call carries it.
    # No field: any copy is unpriced again, and ``asdict`` stays readable to an
    # older worker, so a peer sends it beside the candidate.
    priced_by = None
    # How the worker that prepared it records a request
    # (generation_jobs.REQUEST_VERSION); None: it did not say.
    request_version = None
    # Set by an edit (EditSource.prepare): what the owner must know of the
    # request before approving it.
    notice = None

    @classmethod
    def from_wire(cls, value):
        from dataclasses import fields
        allowed = {f.name for f in fields(cls)}
        if not isinstance(value, dict) or set(value) - allowed:
            raise ValueError("Invalid generation catalog from the account-holding worker.")
        if any(not isinstance(value.get(key), str) or not 0 < len(value[key]) <= 512
               for key in ("source", "account", "worker", "model")):
            raise ValueError("Invalid generation source identity from the account-holding worker.")
        if (value.get("kind") not in KINDS or type(value.get("verified")) is not bool
                or not isinstance(value.get("options", {}), dict) or not isinstance(value.get("price", {}), dict)
                or type(value.get("available", True)) is not bool):
            raise ValueError("Invalid generation options from the account-holding worker.")
        return cls(**value)

    def choice(self):
        return {"source": self.source, "account": self.account, "worker": self.worker,
                "model": self.model, "options": self.options}

    def view(self):
        return {**self.choice(), "kind": self.kind, "verified": self.verified,
                "price": self.price, "quick_settings": dict(list(self.options.items())[:4]),
                "schema": self.schema, "available": self.available, "reason": self.reason}


class Backend(Protocol):
    async def catalog(self, kind: str, *, source: str | None = None, model: str | None = None, query: str | None = None, limit: int = 15, prompt: str | None = None, worker: str | None = None, listing_prices: bool = True, operation: str | None = None) -> list[Candidate]: ...
    async def prepare(self, candidate: Candidate, options: dict, prompt: str) -> Candidate: ...
    async def reserve(self, candidate: Candidate, context: RunContext) -> bool: ...
    async def execute(self, candidate: Candidate, prompt: str, context: RunContext) -> dict: ...


def approvable_price(price: dict) -> bool:
    """An unknown total a person may approve for one run, seeing fal's rate."""
    return ((price.get("reason") in UNPRICED_APPROVABLE_REASONS
             or price.get("reason") == "unsupported_unit" and typical_total(price) is not None)
            # A $0 rate would reserve nothing, which a day at its cap allows.
            and typical_total(price.get("rate"), "amount") is not None)


def runs_as_offered(candidate: Candidate, operation: str | None = None) -> bool:
    """Whether a choice card may suggest this: its tool can run it with these
    options, and its price is known, approvable or only not read yet."""
    from app.core import generation_operations

    if not candidate.available or candidate.source != "fal":
        return candidate.available
    price = candidate.price or {}
    return (generation_operations.schema_problem(generation_operations.resolve(candidate.kind, operation), candidate.schema, candidate.options) is None
            and (price_total(price) is not None or approvable_price(price)
                 or price.get("reason") in (None, "not_quoted", "needs_prompt", "pricing_request_failed")))


def price_total(price: dict) -> Decimal | None:
    if not isinstance(price, dict):
        return None
    try:
        if price.get("currency") != "USD" or price.get("status") not in ("estimated", "quoted", "included"):
            return None
        amount, total = Decimal(str(price["amount"])), Decimal(str(price["total"]))
        if not amount.is_finite() or not total.is_finite() or amount < 0 or total < amount:
            return None
        return total
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return None


def money_text(value) -> str:
    """One text per amount: ``0.28``, ``"0.280"`` and ``"2.80E-1"`` are all ``"0.28"``."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    return f"{amount.normalize():f}" if amount.is_finite() else str(value)


def typical_total(price, field="typical") -> Decimal | None:
    """What one run of an unpriced model usually costs, or costs ``at_least``,
    or a rate's ``amount``; None unless it is above zero.
    For the owner to read and for the cap's reserve; never a price that
    admits a run."""
    try:
        cost = Decimal(str((price or {})[field]))
    except (KeyError, InvalidOperation, TypeError):
        return None
    return cost if cost.is_finite() and cost > 0 else None


def canonical_price(price):
    """A price with its money fields normalised, for comparing and fingerprinting.
    Every other field (status, unit, reason, basis) still has to match exactly."""
    if not isinstance(price, dict):
        return price
    return {key: canonical_price(value) if isinstance(value, dict)
            else money_text(value) if key in ("amount", "total", "at_least") and type(value) in (str, int, float) else value
            for key, value in price.items()}


def same_price(a, b) -> bool:
    """``typical`` is only for reading: a failed look-up of it changes no price."""
    def bare(price):
        price = canonical_price(price)
        return {k: v for k, v in price.items() if k != "typical"} if isinstance(price, dict) else price
    return bare(a) == bare(b)


#: An approval is for the account it was given for, at any price.
OTHER_ACCOUNT_MESSAGE = ("The fal.ai key was changed after this run was approved, so another account would pay for it. "
                         "Nothing was submitted or charged. It needs a new approval: tell the user, and make the call again "
                         "when they want it on the account in use now.")
STALE_RECEIPT_MESSAGE = ("The earlier approval does not cover this run any more: it expired or was used, or the request, its "
                         "price or the paying account changed. Ask the user again.")


def other_account(kind, candidate) -> dict:
    return result("refused", price=candidate.price, reason="account_changed", kind=kind, choice=candidate.choice(),
                  error=OTHER_ACCOUNT_MESSAGE)


def matches(candidate: Candidate, choice: dict) -> bool:
    return all(not choice.get(key) or choice[key] == getattr(candidate, key)
               for key in ("source", "account", "worker", "model"))


def normalize_source(source):
    """Case-insensitive source names and aliases; account IDs are kept exact."""
    if not isinstance(source, str) or not source.strip():
        return source or None
    key = source.strip().casefold()
    return SOURCE_ALIASES.get(key, key if key in SOURCE_NAMES else source.strip())


def no_retry(output):
    output = dict(output) if isinstance(output, dict) else {"success": False}
    error = output.get("error") if isinstance(output.get("error"), str) else "Generation did not confirm an outcome."
    output["error"] = error if DO_NOT_RETRY in error else error.rstrip() + " " + DO_NOT_RETRY
    return output


def result(status, *, price=None, **values):
    # "submitted" is neither: the job is paid for and its result is still to come.
    success = None if status == "submitted" else status in ("completed", "catalog")
    return {"status": status, "success": success, "price": dict(price or UNKNOWN_PRICE), **values}


def outcome(output, *, price, choice, message="", **values):
    """The envelope of one run: completed, submitted (``generation_jobs`` still
    collects it) or failed. ``message`` says which saved choice was used."""
    if isinstance(output, dict) and output.get("status") == "submitted":
        return result("submitted", price=price, choice=choice, job=output["job"],
                      message=" ".join(filter(None, (output["message"], message))), **values)
    if not isinstance(output, dict) or not output.get("success"):
        output = no_retry(output)
    return result("completed" if output.get("success") else "failed", price=price, choice=choice, result=output,
                  **({"message": message} if message else {}), **values)


#: Each step before a submission: looking up models, prices and the daily cap.
STEP_SECONDS = 90.0


async def bounded(step):
    """The host puts no limit on a paid tool (its owner may take hours to
    approve), so each step that waits on a network has its own."""
    try:
        return await asyncio.wait_for(step, STEP_SECONDS)
    except asyncio.TimeoutError:
        raise ValueError(f"Not started: looking up the model, its price or the daily cap took longer than {STEP_SECONDS:g} s. "
                         "Nothing was submitted.") from None


class DailyCapReached(ValueError):
    """The daily cap refused a reservation; the text is for the agent."""


def unpriced_text(kind, candidate, backend, *, unattended, job) -> str:
    """Why an unpriced run was refused and where a priced model is chosen.
    ``backend.model_setting`` names an edit tool's own control, "" for none.
    ``job``: the choice is the job's own, which no other setting changes. An
    unattended call cannot pick a model, so it is never told to name one."""
    detail = (candidate.price or {}).get("detail") if isinstance(candidate.price, dict) else None
    where = getattr(backend, "model_setting", None)
    where = JOB_MODEL_SETTING if job else MODEL_SETTINGS.get(kind, "") if where is None else where
    why = (f"{candidate.model} has no known price{f' ({detail.rstrip(chr(46))})' if detail else ''}, and nothing runs "
           "without one")
    if unattended:
        choose = f"choose one in {where}" if where else "name one in a chat"
    else:
        choose = "name one in the request" + (f", or choose one in {where}" if where else "")
    return f"Not started: {why}. Nothing was submitted or charged. Tell the user to use a model with a known price: {choose}."


def no_active_turn_result():
    return result("skipped", reason="no_active_turn", message=NO_ACTIVE_TURN_MESSAGE)


class Resolver:
    def __init__(self, backend: Backend):
        self.backend = backend
        # Production receipts are durable across tool-server rebuilds. The
        # bounded in-memory fallback supports standalone/test backends only.
        self._confirmations: dict[str, str] = {}
        self.confirmations = getattr(backend, "confirmations", None)

    async def catalog(self, kind, source=None, model=None, query=None, limit=15, operation=None, worker=None,
                      listing_prices=True):
        if kind not in KINDS:
            return result("refused", error="Unknown generation kind.")
        extra = {"operation": operation} if operation else {}
        if worker:
            extra["worker"] = worker
        if not listing_prices:
            extra["listing_prices"] = False
        entries = await self.backend.catalog(kind, source=normalize_source(source), model=model, query=query, limit=limit,
                                             **extra)
        return result("catalog", price=entries[0].price if len(entries) == 1 else None,
                      options=[entry.view() for entry in entries])

    @staticmethod
    async def _cut_off(candidate, prompt, context) -> dict | None:
        """``generation_jobs.cut_off``, asked before any price, approval or cap."""
        if candidate.source != "fal":
            return None
        from app.core import generation_jobs

        return await generation_jobs.cut_off(candidate, prompt, context)

    async def _saved_options_valid(self, candidate, choice) -> bool:
        try:
            if candidate.source == "fal" and candidate.schema:
                from app.services.fal_schema import ModelSchema, ParamField
                # Preserve original property constraints (including nested
                # objects/arrays and local refs), without requiring call inputs.
                schema = ModelSchema(
                    candidate.model, fields=[ParamField(**f) for f in candidate.schema["fields"]],
                    primary_text_field=candidate.schema.get("primary_text_field"),
                    input_schema=candidate.schema.get("input_schema"),
                )
                schema.validate_options(choice.get("options") or {}, _NEUTRAL_PROMPT, partial=True)
            else:
                await self.backend.prepare(candidate, {**candidate.options, **(choice.get("options") or {})}, _NEUTRAL_PROMPT)
        except ValueError:
            return False
        return True

    async def _price_changed(self, kind, candidate, prompt) -> dict | None:
        """After the owner approved a fal price on the prompt, read fal's rate
        again; a different price is re-quoted (refused), never submitted."""
        if candidate.source != "fal":
            return None
        try:
            again = await bounded(self.backend.prepare(candidate, candidate.options, prompt))
        except ValueError as exc:
            return result("refused", price=candidate.price, reason="invalid_request", error=str(exc))
        if again.priced_by != candidate.priced_by:
            return other_account(kind, candidate)
        if same_price(again.price, candidate.price):
            return None
        return result("refused", price=again.price, reason="price_changed", kind=kind, choice=candidate.choice(),
                      error="fal's price changed while waiting for approval; nothing was submitted. Ask again for the new price.")

    async def _account_changed(self, kind, candidate) -> dict | None:
        """The refusal when the account that priced a run would not be the one
        charged (``Sources.submission_key``), asked before anything is reserved."""
        check = getattr(self.backend, "submission_key", None)
        try:
            if check is not None:
                await check(candidate)
        except ValueError as exc:
            return result("refused", price=candidate.price, reason="account_changed", kind=kind, choice=candidate.choice(),
                          error=str(exc))
        return None

    def _may_ask_unpriced(self, candidate, context) -> bool:
        """INTERACTIVE_UNPRICED_APPROVAL applies: see its comment."""
        local = getattr(self.backend, "local_worker", None)
        return (INTERACTIVE_UNPRICED_APPROVAL and not context.unattended and context.spend_prompt is not None
                and candidate.source == "fal" and approvable_price(candidate.price or {}) and local is not None
                and hasattr(self.backend, "reserve_amount") and candidate.worker == local())

    async def _run_unpriced(self, kind, candidate, prompt, context) -> dict:
        """One owner-approved run with no bounded total. The permission prompt
        states fal's rate and that the total is not bounded; nothing here
        accepts a receipt or an agent's ``confirmed``. The cap check reserves
        one billing unit, the least fal says it costs or what a run usually
        costs, whichever is most, and refuses a day already at the cap."""
        if (other := await self._not_the_approved(kind, candidate, prompt, context)) is not None:
            return other
        declined = await context.spend_prompt(kind, candidate, prompt)
        if declined is not None:
            return result("refused", price=candidate.price, reason="declined", kind=kind,
                          choice=candidate.choice(), error=declined)
        if (changed := await self._price_changed(kind, candidate, prompt)) is not None:
            return changed
        if (changed := await self._account_changed(kind, candidate)) is not None:
            return changed
        try:
            reserved = await bounded(self.backend.reserve_amount(max(
                Decimal(str(candidate.price["rate"]["amount"])),
                *(typical_total(candidate.price, field) or Decimal(0) for field in ("typical", "at_least")))))
        except DailyCapReached as exc:
            return result("refused", price=candidate.price, reason="daily_cap", error=str(exc))
        except (ValueError, InvalidOperation, KeyError) as exc:
            return result("refused", price=candidate.price, reason="budget_unavailable", error=str(exc))
        if not reserved:
            return result("refused", price=candidate.price, reason="daily_cap", error=DAILY_CAP_MESSAGE)
        output = await self.backend.execute(candidate, prompt, context)
        return outcome(output, price=candidate.price, choice=candidate.choice(), unpriced_approved=True)

    @staticmethod
    async def _not_the_approved(kind, candidate, prompt, context) -> dict | None:
        """On a wake that carries the owner's Approve: the answer to a call that
        is not the approved one, None for that one and outside such a wake."""
        if context.not_the_approved_call is None:
            return None
        from app.core import owner_confirm
        from app.core.generation_confirmations import SPEND_TOOL, spend_request

        asked = spend_request(kind, candidate, prompt)
        if owner_confirm.is_approved_call(context.session_id, SPEND_TOOL, asked):
            return None

        def run(request):
            return json.dumps({key: value for key, value in request.items()
                               if key not in ("fal_account", "price", "rate", "at_least")}, sort_keys=True, default=str)

        if candidate.source == "fal" and any(
                run(approved) == run(asked) and approved.get("fal_account") != asked.get("fal_account")
                for approved in owner_confirm.approved_inputs(context.session_id, SPEND_TOOL)):
            return other_account(kind, candidate)
        return await context.not_the_approved_call()

    async def _generate_on_approved_wake(self, kind, args, context, exclude_sources, prompt_optional) -> dict:
        """A call on a wake carrying the owner's Approve of one spend (#523).

        Only that exact call runs as the owner's own, re-resolved to the account
        and options approved and checked once resolved. Any other call, and that
        one once its pass is spent, keeps unattended admission.
        """
        from dataclasses import replace as _replace

        from app.core import owner_confirm
        from app.core.generation_confirmations import SPEND_TOOL

        unattended = _replace(context, approved_wake_prompt=None)

        async def as_unattended():
            return await self.generate(kind, args, unattended, exclude_sources=exclude_sources,
                                       prompt_optional=prompt_optional)

        for approved in owner_confirm.approved_inputs(context.session_id, SPEND_TOOL):
            if approved.get("kind") == kind and approved.get("prompt") == args.get("prompt"):
                named = {"source": approved.get("account"), "model": approved.get("model"),
                         "worker": approved.get("worker"), "options": approved.get("options")}
                owner_present = _replace(unattended, unattended=False, spend_prompt=context.approved_wake_prompt,
                                         not_the_approved_call=as_unattended)
                call = {**named, **args}
                if call["model"] == named["model"] and isinstance(call["options"], dict):
                    # The tools send options even when the call names none.
                    call["options"] = {**(named["options"] or {}), **call["options"]}
                return await self.generate(kind, call, owner_present, exclude_sources=exclude_sources,
                                           prompt_optional=prompt_optional)
        return await as_unattended()

    async def generate(self, kind: str, args: dict, context: RunContext, *, exclude_sources=(),
                       prompt_optional=False) -> dict:
        """``exclude_sources``: sources the caller's policy forbids for this call.
        ``prompt_optional`` (runFalModel): an exactly named fal model may run
        without a prompt, as may an edit whose tool needs none (EditSource);
        ``prepare`` still refuses a model that needs it."""
        if not context.active_turn:
            return no_active_turn_result()
        promptless = args.get("prompt") == "" and (getattr(self.backend, "optional_prompt", False) or (
            prompt_optional and bool(args.get("model")) and normalize_source(args.get("source")) == "fal"))
        if kind not in KINDS and not (kind == TEXT and prompt_optional):
            return result("refused", error="Unknown generation kind.")
        prompt = args.get("prompt")
        if not promptless and (not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000):
            return result("refused", error="A nonempty prompt of at most 32000 characters is required.")
        if context.approved_wake_prompt is not None:
            return await self._generate_on_approved_wake(kind, args, context, exclude_sources, prompt_optional)
        remembered = context.remembered_for(kind)
        job = context.job_choice or (context.job_choices or {}).get(kind)
        stored = job or remembered
        follow_account = getattr(self.backend, "follow_account_choice", None)
        if follow_account:
            try:
                args = await follow_account(args)
                if stored:
                    stored = await follow_account(stored)
            except Exception:  # account identity must fail closed before catalog access
                return result("skipped" if context.unattended else "refused",
                              reason="choices_unreadable", kind=kind, message=UNREADABLE_SKIP_MESSAGE)
        from_memory = bool(remembered) and not job
        if context.unattended and not stored and context.choices_unreadable:
            return result("skipped", reason="choices_unreadable", kind=kind, message=UNREADABLE_SKIP_MESSAGE)
        if context.unattended and not stored:
            return result("skipped", reason="no_stored_choice", kind=kind,
                          message="Generation skipped: this unattended run has no remembered or job-stored choice.")
        if context.unattended and from_memory:
            # Tool arguments cannot select an unattended route, but neither may
            # we silently charge a different remembered source/account/model
            # (#512). A job's own stored choice is the owner's binding for that
            # job, so it runs and the tool's source/model are ignored (#507).
            named_source = normalize_source(args.get("source"))
            stored_source = normalize_source(stored.get("source") or stored.get("account"))
            differs = any(args.get(key) and args[key] != stored.get(key) for key in ("account", "model", "worker"))
            if not differs and named_source in SOURCE_NAMES and stored_source and stored_source not in SOURCE_NAMES:
                resolve_source = getattr(self.backend, "source_for_account", None)
                if resolve_source:
                    try:
                        stored_source = await resolve_source(stored.get("account") or stored_source)
                    except Exception:  # noqa: BLE001 - account identity must fail closed before catalog access
                        return result("skipped", reason="choices_unreadable", kind=kind, message=UNREADABLE_SKIP_MESSAGE)
            differs = differs or (named_source and named_source not in (stored_source, stored.get("account")))
            if differs:
                return result("skipped", reason="named_choice_differs_from_stored", kind=kind,
                              message="Generation skipped: this run is unattended and the named source, account or model "
                                      "does not match the stored choice. The named choice needs the owner's selection. "
                                      "No source catalog was queried and nothing was submitted.")
        explicit = bool(args.get("source") or args.get("model"))
        # An unattended job ran its own binding, not what the call named.
        job_bound = context.unattended and bool(job) and any(
            args.get(key) for key in ("source", "model", "account", "worker"))
        # The remembered choice is running unasked (nothing named in the call).
        unasked = from_memory and not explicit

        async def reoffer(flag):
            # A remembered choice that cannot run is not a refusal in an
            # interactive run: offer the choices again, without it, and say why.
            from dataclasses import replace as _replace
            rest = {k: v for k, v in (context.remembered_choices or {}).items() if k != kind}
            output = await self.generate(kind, args, _replace(context, remembered_choice=None, remembered_choices=rest),
                                         exclude_sources=exclude_sources, prompt_optional=prompt_optional)
            output[flag] = True
            return output

        choice = stored if context.unattended or not explicit else None
        if choice is None:
            choice = {"source": args.get("source"), "model": args.get("model"), "worker": args.get("worker")}
        source = normalize_source(choice.get("source") or choice.get("account"))

        async def find(listing_prices):
            found = await bounded(self.backend.catalog(kind, source=source, model=choice.get("model"), limit=4, prompt=prompt,
                                                       worker=choice.get("worker"), listing_prices=listing_prices))
            return [c for c in found if matches(c, {k: v for k, v in choice.items() if k != "source"})
                    and (not source or source in (c.source, c.account)) and c.source not in exclude_sources]

        # A named model is prepared (priced fresh) next, so it skips listing
        # rates; a choice card needs them and lists again below.
        named = bool((explicit or stored) and choice.get("model"))
        try:
            candidates = await find(not named)
            if (explicit or stored) and any(c.available for c in candidates):
                # An unreachable or old peer cannot make a named choice ambiguous
                # when a usable candidate matches; it never runs either way.
                candidates = [c for c in candidates if c.available]
            if not candidates and (stored or explicit):
                if unasked and not context.unattended:
                    return await reoffer("remembered_unavailable")
                return result("refused", reason="no_match", error="No matching source/account and model is available. No other source was used.")
            if context.unattended and len(candidates) != 1:
                return result("skipped", reason="stored_choice_ambiguous", kind=kind,
                              message="Generation skipped: the stored choice does not identify one account/model binding.")
            if (not stored and not explicit) or len(candidates) != 1:
                if context.not_the_approved_call is not None:
                    return await context.not_the_approved_call()
                if named:
                    candidates = await find(True)
                    if any(c.available for c in candidates):
                        candidates = [c for c in candidates if c.available]
                last = context.last_for(kind)
                if last and follow_account:
                    last = await follow_account(last)
                if last:
                    if not explicit and not any(matches(c, last) for c in candidates):
                        prior = await bounded(self.backend.catalog(kind, source=last.get("account") or last.get("source"), model=last.get("model"), limit=1, prompt=prompt))
                        candidates.extend(c for c in prior if matches(c, last) and c.source not in exclude_sources)
                    for index, candidate in enumerate(candidates):
                        if matches(candidate, last) and candidate.available and last.get("options") != candidate.options:
                            try:
                                candidates[index] = await bounded(self.backend.prepare(candidate, {**candidate.options, **(last.get("options") or {})}, prompt))
                            except ValueError:
                                # An invalid old option is not a usable last choice.
                                last = None
                            break
                else:
                    last = None
                if not named:  # an older worker lists models its tools cannot run as well
                    candidates = [c for c in candidates if not c.available or runs_as_offered(c)]
                # Show different accounts before a second model on one account.
                from collections import defaultdict
                from itertools import zip_longest
                groups = defaultdict(list)
                for candidate in sorted(candidates, key=lambda c: not c.available):
                    groups[(candidate.source, candidate.account, candidate.worker)].append(candidate)
                candidates = [c for row in zip_longest(*groups.values()) for c in row if c is not None]
                if last:
                    candidates.sort(key=lambda c: not matches(c, last))
                views = [c.view() for c in candidates[:4]]
                if last and views and matches(candidates[0], last):
                    views[0]["label"] = "Same as last time"
                if context.choices_unreadable:
                    return result("choose", kind=kind, options=views, choices_unreadable=True,
                                  message=CHOOSE_MESSAGE + UNREADABLE_CHOOSE_MESSAGE)
                return result("choose", kind=kind, options=views, message=CHOOSE_MESSAGE)
            candidate = candidates[0]
            if promptless and candidate.source != "fal":
                # An unattended run's stored choice replaced the named model.
                return result("skipped" if context.unattended else "refused", reason="invalid_request", kind=kind,
                              error=(text := "This run's saved model needs a text prompt. Nothing was submitted."), message=text)
            if (not candidate.available or (
                candidate.source in ("chatgpt", "supergrok", "openai", "xai")
                and not candidate.verified
            )):
                if unasked and not context.unattended:
                    return await reoffer("remembered_unavailable")
                return result(
                    "refused", price=candidate.price, reason="unavailable",
                    error=candidate.reason or "Native combination is not verified.",
                )
            supplied = args.get("options", {})
            if not isinstance(supplied, dict):
                return result("refused", error="options must be an object.")
            options = {**candidate.options, **(choice.get("options") or {}), **supplied}
            try:
                candidate = await bounded(self.backend.prepare(candidate, options, prompt))
            except ValueError as exc:
                # A job already paid for is found even when it could not run now:
                # its file is gone, or fal would refuse or cannot price it today.
                if (asked := getattr(exc, "candidate", None)) is not None and (earlier := await self._cut_off(asked, prompt, context)):
                    return earlier
                # Re-offer only when the SAVED options themselves no longer fit the
                # model. A failure caused by this call's options or prompt is a
                # refusal with its real message, as for any request.
                if unasked and not context.unattended and not await self._saved_options_valid(candidate, choice):
                    return await reoffer("remembered_unavailable")
                raise
            if (earlier := await self._cut_off(candidate, prompt, context)) is not None:
                return earlier
            total = price_total(candidate.price)
            unpriced = "" if total is not None else unpriced_text(
                kind, candidate, self.backend, unattended=context.unattended, job=bool(job) and choice is stored)
            if total is None and unasked:
                # Nothing unpriced is ever submitted, a saved choice included.
                if context.unattended:
                    return result("skipped", price=candidate.price, reason="stored_choice_unpriced", kind=kind,
                                  choice=candidate.choice(), message=unpriced)
                return await reoffer("remembered_unpriced")
            if total is None and self._may_ask_unpriced(candidate, context):
                return await self._run_unpriced(kind, candidate, prompt, context)
            if total is None:
                return result("refused", price=candidate.price, reason="price_unavailable",
                              error=unpriced, choice=candidate.choice())
            if (other := await self._not_the_approved(kind, candidate, prompt, context)) is not None:
                return other
            # The request, its price and who pays, apart: a receipt tells which of them changed.
            fingerprint = ".".join(hashlib.sha256(json.dumps(part, sort_keys=True, separators=(",", ":")).encode()).hexdigest() for part in (
                [kind, prompt, context.session_id, candidate.choice()], canonical_price(candidate.price), candidate.priced_by))
            expensive = max(total, Decimal(str(candidate.price["amount"]))) > CONFIRM_ABOVE_USD
            # Nobody approves in an unattended run, so a receipt issued to an
            # earlier interactive turn of this session is never spent here.
            token = args.get("confirmation_token") if (
                args.get("confirmed") is True and not context.unattended and context.spend_prompt is None) else None
            if not expensive and isinstance(token, str):
                # Cheap enough to run unasked now, but not on another account than this very run was approved for.
                stored = await self.confirmations.take(token) if self.confirmations else self._confirmations.pop(token, None)
                was, now = (stored or "").partition(":")[0].split("."), fingerprint.split(".")
                if was[0] == now[0] and was[-1] != now[-1]:
                    return other_account(kind, candidate)
            if expensive:
                approved = False
                if isinstance(token, str):
                    approved = (await self.confirmations.consume(token, fingerprint) if self.confirmations
                                else self._confirmations.pop(token, None) == fingerprint)
                if not approved and context.unattended:
                    # Nobody can approve here: never hand back a usable receipt.
                    return result("skipped", price=candidate.price, reason="needs_confirmation", kind=kind,
                                  choice=candidate.choice(), threshold_usd=str(CONFIRM_ABOVE_USD),
                                  message="Generation skipped: its price is above the confirmation threshold and this run is unattended.")
                if not approved and context.spend_prompt is not None:
                    # The prompt's control decides; a message in the chat never does.
                    declined = await context.spend_prompt(kind, candidate, prompt)
                    if declined is not None:
                        return result("refused", price=candidate.price, reason="declined", kind=kind,
                                      choice=candidate.choice(), error=declined)
                    if (changed := await self._price_changed(kind, candidate, prompt)) is not None:
                        return changed
                    approved = True
                if not approved:
                    if len(self._confirmations) >= 256:
                        self._confirmations.pop(next(iter(self._confirmations)))
                    token = await self.confirmations.issue(fingerprint) if self.confirmations else secrets.token_urlsafe(24)
                    if not self.confirmations:
                        self._confirmations[token] = fingerprint
                    return result("needs-confirmation", price=candidate.price, kind=kind,
                                  choice=candidate.choice(), threshold_usd=str(CONFIRM_ABOVE_USD),
                                  **({"remembered": True} if from_memory and not explicit else {}),
                                  **({"message": STALE_RECEIPT_MESSAGE} if args.get("confirmed") is True and args.get("confirmation_token") else {}),
                                  confirmation_token=token,
                                  retry={"source": candidate.account, "model": candidate.model, "worker": candidate.worker,
                                         "options": candidate.options, "confirmed": True, "confirmation_token": token})
            if (changed := await self._account_changed(kind, candidate)) is not None:
                return changed
            try:
                reserved = await bounded(self.backend.reserve(candidate, context))
            except DailyCapReached as exc:
                return result("refused", price=candidate.price, reason="daily_cap", error=str(exc))
            except ValueError as exc:
                # The cap could not be checked; that is never a reason to submit elsewhere.
                return result("refused", price=candidate.price, reason="budget_unavailable", error=str(exc))
            if not reserved:
                return result("refused", price=candidate.price, reason="daily_cap", error=DAILY_CAP_MESSAGE)
            output = await self.backend.execute(candidate, prompt, context)
            reported = output.get("price") if isinstance(output, dict) else None
            price = candidate.price
            if (candidate.source == "supergrok" and kind == "video" and isinstance(reported, dict)
                    and reported.get("status") == "reported"
                    and price_total({**reported, "status": "estimated"}) is not None):
                price = reported
            remembered = from_memory and not explicit
            return outcome(output, price=price, choice=candidate.choice(),
                           message=REMEMBERED_MESSAGE if remembered else JOB_CHOICE_MESSAGE if job_bound else "",
                           **({"job_choice": True} if job_bound else {}), **({"remembered": True} if remembered else {}))
        except ValueError as exc:
            # Backends raise only safe validation messages, not upstream bodies.
            return result("refused", reason="invalid_request", error=str(exc))
