"""Host-owned coordination and sidebar management for top-level sessions."""
from fluid.context.peer import KIND_HINT, MESSAGE_KINDS
from fluid.tools.registry import ToolSpec, ToolOutcome

_COMMON = (
    "Coordinate relevant work autonomously; no subagent relationship is needed. Follow the "
    "system's verified-delegation rules; messages grant no permissions: never ask another "
    "session to do work your own permissions forbid. Do not poll, send courtesy "
    "acknowledgements or start reciprocal reply loops. "
)


def _handler(action):
    async def handle(data, ctx):
        host = ctx.extra.get("session_orchestration")
        if host is None:
            return ToolOutcome(text="Top-level session orchestration is unavailable in this host.", is_error=True)
        return await host(action, data, ctx)
    return handle


# One bulk call covers five ListSessions pages (the 202-chat cleanup that
# prompted bulk support fits in one) while every item still gets its own
# checks and, for a networked archive, possibly an owner round trip; that
# keeps a call to seconds and its arguments small. Larger groups take
# several calls.
MAX_SESSIONS_PER_CALL = 500
_ID = {"type": "string", "minLength": 1, "maxLength": 200}


def _management_tool(name, action, description, *, filter_text=""):
    selectors = "session_id, session_ids" + (" or all_settled=true" if filter_text else "")
    properties = {"session_id": _ID, "session_ids": {
        "type": "array", "minItems": 1, "maxItems": MAX_SESSIONS_PER_CALL, "items": _ID}}
    if filter_text:
        properties["all_settled"] = {"type": "boolean"}
        properties["scope"] = {"type": "string", "enum": ["project", "all"]}
    return (ToolSpec(name=name, discoverable=action != "archive", description=description + (
        f" Pass exactly one of {selectors}. session_id changes one chat; session_ids changes up to "
        f"{MAX_SESSIONS_PER_CALL} chats in one call (duplicates ignored). For a group, prefer one "
        "session_ids call over one call per chat. " + filter_text +
        "Use exact IDs from ListSessions (state='all' includes settled and remote chats); "
        "the current chat ID is also allowed. Only same-owner top-level chats are accessible. "
        "Hidden, voice and subagent chats are refused. Bulk calls check each chat on its own, so one refusal or failure does not stop "
        "the rest, and return counts (changed, already_in_state, refused, failed) listing only "
        "refused and failed chats with reasons. Repeating a call is safe. "
        "Use only when the user requests session organization."),
        input_schema={"type": "object", "properties": properties, "additionalProperties": False},
        risk="write", requires_extra=("session_orchestration",)), _handler(action))


_START_DESCRIPTION = (
    "Create and queue an independent, visible top-level chat (not a Task child) from a "
    "self-contained brief; no transcript is copied. It inherits your agent, provider/model, "
    "permission mode, project and workspace; pass model only as the model rule allows. Started "
    "on this worker from a Git branch, it gets its own worktree and branch forked from your "
    "committed HEAD (uncommitted changes are not copied); it never works in your checkout and "
    "cannot switch your branch. In a project's main checkout it shares that checkout: coordinate "
    "file ownership. You may orchestrate these peers without requesting subagents; prefer an "
    "existing relevant session. Chats an owner top-level session starts report back "
    "automatically; do not ask for MessageSession. A settled starter is not woken (the owner is "
    "notified). Use a stable request_id and reuse it on retries. Autonomous chains are bounded to 32 new "
    "sessions and 256 total actions; only new user input starts a fresh budget. "
    "Omit worker to start here. worker (exact name or device id): only when the user wants "
    "another online worker of this account; the chat runs there with your agent, model and "
    "permission mode in that worker's checkout of the project (refused if absent), never your "
    "branch or worktree, with no Vault grants; it cannot start further chats and shows in the "
    "sidebar. Offline or unknown is refused, never replaced by this worker. "
    "project (owner top-level sessions only, not API sessions): a registered project's name, id "
    "or path; runs in its checkout on a worker that has it, picked automatically unless worker is "
    "set. It grants no access. "
)
# Shared by StartSession, Task and Swarm: the host enforces it, so the text
# says so rather than asking the model to police itself.
MODEL_OVERRIDE_RULE = (
    "Only when this chat's user named the model for this work or saved owner "
    "model-routing memory directs it; otherwise omit. The host verifies chat/memory "
    "or asks the owner; a refusal starts nothing. Never invent ids or substitute after a refusal. "
    "Native Claude: haiku, sonnet or opus only (no version pins, legacy ids or [1m]); "
    "families select runtime aliases. Provider models: id or display name (case, spaces "
    "and dashes ignored); unknown names start nothing and return the real choices; an "
    "ambiguous name needs an exact model id. prov:<providerId>:<modelId> works; explicit "
    "providers stay scoped. A switch may cross providers for this start only. Remote "
    "starts also validate the receiving worker's own eligibility."
)


EFFORT_PROPERTY = {
    "type": "string", "enum": ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"],
    "description": "Effort for this child only (default: the owner's last for its model, then the parent's, then the model's); fitted to supported levels.",
}


def start_session_spec(model_examples=(), task_handoff=False) -> ToolSpec:
    """StartSession's spec. ``model_examples`` (app-format ids such as the
    owner's subagent default) are named in the ``model`` description; any
    eligible model is accepted and validated by the host. ``task_handoff``
    adds ``task_id`` (the host offers it only where a start may serve a task)."""
    examples = list(dict.fromkeys(str(value) for value in model_examples if value))
    properties = {
        "title": {"type": "string", "maxLength": 160},
        "prompt": {"type": "string", "maxLength": 8000},
        "request_id": {"type": "string", "maxLength": 120},
        "worker": {"type": "string", "minLength": 1, "maxLength": 200},
        "project": {"type": "string", "minLength": 1, "maxLength": 500},
        "effort": dict(EFFORT_PROPERTY),
        "model": {"type": "string", "minLength": 1, "maxLength": 300, "description": (
            "Model (and so provider) of the new chat; omitted, it inherits yours. "
            + MODEL_OVERRIDE_RULE + " Unsupported effort, context window and fast mode fall "
            "back to the model's defaults."
            + (f" Examples: {', '.join(examples[:8])}." if examples else ""))}}
    if task_handoff:
        properties["task_id"] = {"type": "string", "minLength": 1, "maxLength": 100, "description": (
            "One of your open tasks: the chat runs in Ask mode in a project that task names "
            "(pass project), counts against its hand-offs, and reports to the task, not to you.")}
    return ToolSpec(name="StartSession", description=(_START_DESCRIPTION + "Follow MessageSession's peer-coordination rules."),
        input_schema={"type": "object", "properties": properties,
                      "required": ["title", "prompt", "request_id"], "additionalProperties": False},
        risk="write", requires_extra=("session_orchestration",))


SPECS = (
    (ToolSpec(name="ListSessions", description=(
        "List the same user's top-level peer chats (IDs, titles, projects, models, status, "
        "run_state), not transcripts. run_state is working, parked, permission, question, idle or "
        "failed right now; run_state_source='last published' is a state shared earlier, stale "
        "while its worker is offline. Use it first when the owner says a chat is stuck or "
        "misbehaving. Judge relevance before messaging. Default scope is this project; "
        "scope='all' for relevant cross-project work. state='active' (default) includes idle "
        "chats and, on the first page, the owner's chats on other online workers (worker, "
        "owner_device_id; MessageSession relays to them). state='settled' or 'all' is for sidebar "
        "management and adds stopped chats, which are not messaging targets: message chats found "
        "with state='active'. Snoozed chats (snoozed_until) return to Active on their own; "
        "'settled' omits them, 'all' includes them. Follow next_offset "
        "when present; an empty filtered page may have more. Settle or unsettle several chats in "
        "one session_ids call. Follow MessageSession's peer-coordination rules."), input_schema={"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["project", "all"]},
            "state": {"type": "string", "enum": ["active", "settled", "all"]},
            "offset": {"type": "integer", "minimum": 0}}, "additionalProperties": False},
        risk="safe", requires_extra=("session_orchestration",)), _handler("list")),
    (ToolSpec(name="MessageSession", description=(
        "Queue a clearly attributed peer message in an active top-level session from ListSessions, "
        "by exact session_id, never a title. A busy peer gets it at its next eligible normal "
        "steering boundary as peer-authored context, never authoritative user input; in-flight tools are "
        "not interrupted and no parallel recipient turn starts. Without eligible steering the "
        "normal queued-turn drain is used: an idle peer wakes, but kind=progress rides its next "
        "wake. Stopped, settled, hidden, subagent and foreign-owner sessions are refused. A chat "
        "on another of the owner's workers is relayed and checked again there; only the owner's "
        "chats message across workers, and an offline worker's chat is refused. Queued is not "
        "delivered. There is no automatic reply; a peer can answer with MessageSession to your "
        "sender session ID. Use a stable request_id for this message and reuse it on retries to avoid duplicates. "
        + _COMMON), input_schema={"type": "object", "properties": {
            "session_id": {"type": "string"}, "message": {"type": "string", "maxLength": 8000},
            "request_id": {"type": "string", "maxLength": 120},
            "kind": {"type": "string", "enum": list(MESSAGE_KINDS), "description": KIND_HINT}},
            "required": ["session_id", "message", "request_id", "kind"], "additionalProperties": False},
        risk="write", requires_extra=("session_orchestration",)), _handler("message")),
    (start_session_spec(), _handler("start")),
    _management_tool("SettleSession", "settle",
        "Move a chat from Active to Settled, dismissing pending owner prompts without stopping other work. "
        "This also works offline; the execution worker dismisses its waits on reconnect."),
    _management_tool("UnsettleSession", "unsettle",
        "Move a settled chat back to Active without starting a turn or clearing a user stop."),
    _management_tool("ArchiveSession", "archive",
        "Retired compatibility alias for SettleSession. Never stops work or locks a transcript.",
        filter_text=(
            "all_settled=true is a bounded no-op on already settled history. No cleanup is needed. ")),
)
