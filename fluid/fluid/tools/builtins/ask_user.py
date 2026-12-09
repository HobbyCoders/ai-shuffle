"""AskUser posts persistent questions without waiting for human answers."""

from __future__ import annotations

from typing import Any

import json

from fluid.tools.registry import ToolCtx, ToolOutcome, ToolSpec

MAX_QUESTIONS = 4
MAX_OPTIONS = 4

# What a question receives when no human is attached (a one-shot ``fluid run``
# off a terminal). Worded for the model: proceed rather than wait.
NO_USER_ANSWER = (
    "(no interactive user is attached to this session, so nobody will answer — "
    "proceed with your best judgment, taking your recommended option where you "
    "gave one, and state the assumption you made)"
)

# The same rule for the prompt and the description when nobody can answer.
UNATTENDED_RULE = (
    "No user is attached to this run, so nobody can answer a question: when a "
    "decision would be the user's, take your recommended option (or the "
    "conventional reversible default), state the assumption, and keep going. "
    "Never end your turn to wait for an answer, and never ask in prose instead."
)


async def answer_unattended(questions: list[dict[str, Any]]) -> str:
    """``ctx.extra["auto_answer_questions"]`` for a session nobody attends."""
    return NO_USER_ANSWER


def describe(tools: frozenset[str] | None = None, *, attended: bool = True) -> str:
    """AskUser's description, specialized to the session's tool surface.

    ``attended=False`` is the session no human can answer: the call is
    answered at once (:func:`answer_unattended`), so nothing promises a reply.
    """
    if not attended:
        return (
            f"{UNATTENDED_RULE} This tool posts nothing and returns at once "
            "saying the same. It does not grant permission for a tool call or "
            "replace the harness permission prompt."
        )
    return (
        "Ask only when blocked on a decision that is genuinely the user's: not "
        "resolvable from the request, the code or sensible defaults, and "
        "changing what you do next. With an obvious conventional reversible "
        "default, take it, say so, and keep going. Do not use it for facts a "
        "tool could establish or for permission the harness already gates; this grants no "
        "permission and does not replace the harness permission prompt. For a "
        "blocking decision call AskUser, not prose or a guess, and hold "
        "dependent work until it is answered.\n"
        "\n"
        "Posts persistent questions and returns request ids at once; continue "
        "independent work; end your turn only when blocked. Answers arrive "
        "automatically during work or in a new turn; never poll or wait.\n"
        f"- 1–{MAX_QUESTIONS} questions per call share one form and one "
        "response: batch a task's independent decisions into ONE call, not a "
        "chain; ask a dependent one after its prerequisite is answered.\n"
        "- For a non-specialist: one plain-language sentence per question or "
        "option description on what it changes, no jargon. Check a gate or term against the current code first; do not "
        "present retired features as blockers.\n"
        '- Each question: {"question": "...?", "header": "Topic", "options": '
        '[{"label": "A", "description": "What it means"}, {"label": "B"}], '
        '"multiSelect": false}.\n'
        f"- Concrete choices go ONLY in options (2–{MAX_OPTIONS}; omit for an "
        "open question; one option is not a choice), never listed in the "
        "question text. Put a recommended option first, its label ending "
        "\"(recommended)\". multiSelect: true allows several answers. Users can "
        "always answer in their own text, which overrides the options."
    )

SPEC = ToolSpec(
    name="AskUser",
    description=describe(),
    input_schema={
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "description": f"1–{MAX_QUESTIONS} questions to ask together.",
                "items": {
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "The complete question, ending with '?'.",
                        },
                        "header": {
                            "type": "string",
                            "description": "Short topic label (max ~12 chars).",
                        },
                        "options": {
                            "type": "array",
                            "description": (
                                f"2–{MAX_OPTIONS} mutually exclusive choices; "
                                "omit for open-ended."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string"},
                                    "description": {
                                        "type": "string",
                                        "description": "What choosing this means.",
                                    },
                                },
                                "required": ["label"],
                            },
                        },
                        "multiSelect": {
                            "type": "boolean",
                            "description": "Allow choosing several options.",
                        },
                    },
                    "required": ["question"],
                },
            },
        },
        "required": ["questions"],
    },
    risk="safe",
)


def _render_message(q: dict[str, Any]) -> str:
    """Plain-text rendering for hosts without a structured question UI."""
    lines = [str(q.get("question", "")).strip()]
    options = q.get("options") or []
    for i, opt in enumerate(options, 1):
        label = str(opt.get("label", "")).strip()
        desc = str(opt.get("description", "")).strip()
        lines.append(f"  {i}. {label}" + (f" — {desc}" if desc else ""))
    if options:
        lines.append(
            "(answer with a number"
            + (", several comma-separated" if q.get("multiSelect") else "")
            + ", or your own text)"
        )
    return "\n".join(lines)


def _validate(questions: Any) -> str | None:
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
        return f"questions must be an array of 1–{MAX_QUESTIONS} items"
    for i, q in enumerate(questions):
        if not isinstance(q, dict) or not str(q.get("question", "")).strip():
            return f"questions[{i}] needs non-empty question text"
        options = q.get("options")
        if options is not None:
            if not isinstance(options, list) or len(options) > MAX_OPTIONS:
                return f"questions[{i}]: options must be a list of at most {MAX_OPTIONS}"
            if len(options) == 1:
                return (
                    f"questions[{i}]: one option is not a choice — offer at "
                    "least two, or ask open-ended"
                )
    return None


async def handler(input: dict[str, Any], ctx: ToolCtx) -> ToolOutcome:
    questions = input.get("questions")
    error = _validate(questions)
    if error is not None:
        return ToolOutcome(text=error, is_error=True)

    # A host may answer at once (an absent owner's recommended defaults)
    # instead of posting; ``None`` means post as usual.
    auto = ctx.extra.get("auto_answer_questions")
    if auto is not None:
        answered = await auto(questions)
        if answered is not None:
            return ToolOutcome(text=answered)
    post = ctx.extra.get("post_questions")
    if post is None:
        return ToolOutcome(text="AskUser requires a persistent question host.", is_error=True)
    request_ids = await post(questions)
    return ToolOutcome(text=json.dumps({
        "status": "queued", "request_ids": request_ids,
        "message": "Questions posted. Continue independent work, or end your turn "
        "if blocked. Answers will arrive automatically; do not poll.",
    }))


def _resolve_answer(raw: str, q: dict[str, Any]) -> str:
    options = q.get("options") or []
    if not options or not raw:
        return raw
    picks: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit() and 1 <= int(part) <= len(options):
            picks.append(str(options[int(part) - 1].get("label", part)))
        else:
            return raw  # free text (or mixed input) overrides the options
    return ", ".join(picks)
