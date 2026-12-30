"""Which API user a session runs as, and what that key may reach.

A session belongs to the key that started it (``sessions.api_user_id``); NULL
is the owner. Worker sessions minted before workers inherited that column
carry NULL and belong to whoever owns the session that spawned them, so every
lookup walks ``is_worker`` parents the same way
:func:`app.api.sessions_helpers.api_user_owns_session` does.

Synchronous (DB reads): async callers go through ``run_sync``/``to_thread``.
"""

from __future__ import annotations

from functools import cache
from typing import Any, Callable, Iterable, Mapping, Optional, Set

_OWNER_DEPTH = 8


def session_api_user_id(row: Optional[Mapping[str, Any]], cursor: Any = None) -> Optional[str]:
    """The API user ``row`` runs as; ``None`` means the owner. A worker from
    before workers stored their key has its parent chat's, read on ``cursor``
    when the caller holds a transaction."""
    from app.db import database

    for _ in range(_OWNER_DEPTH):
        if not row:
            return None
        owner = row.get("api_user_id")
        if owner or not row.get("is_worker") or not row.get("parent_session_id"):
            return owner or None
        if cursor is None:
            row = database.get_session(row["parent_session_id"])
        else:
            cursor.execute("SELECT * FROM sessions WHERE id = %s", (row["parent_session_id"],))
            row = cursor.fetchone()
    return None


# The owner's own chat socket (web app, desktop, a paired phone) stamps its turns
# with the socket's ``user_id``: ``"admin"`` for the owner, ``"paired:<id>"`` for
# a device paired to the owner (app/api/websocket.py). A key's socket stamps the
# key instead, and every other submit path (wakes, voice, connectors, workers,
# scheduler successors) stamps neither or copies them onto its own source.
_OWNER_SOCKET_SOURCES = frozenset({"user", "queue"})

# Who asked, on work the owner did not type: a follow-up of their request, or a
# worker it started. Set where that is known, never copied from a chat's latest
# turn. Such a turn still runs as the chat's key.
OWNER_ASKED_KEY = "owner_asked"
# On a card: who its turn ran for (:func:`asked_by`).
ASKED_BY_KEY = "asked_by"


def _owner_sent(payload: Mapping[str, Any], source: Optional[str]) -> bool:
    return (source or "user") in _OWNER_SOCKET_SOURCES and _owner_user(payload)


def owner_asked(payload: Mapping[str, Any], source: Optional[str]) -> bool:
    """Whether the owner asked for this turn: typed on their own chat socket,
    spoken on their own voice call, or recorded (:data:`OWNER_ASKED_KEY`). A wake
    is theirs when all the work it reports is."""
    if _owner_sent(payload, source):
        return True
    if OWNER_ASKED_KEY in payload:
        return payload[OWNER_ASKED_KEY] is True
    frames = payload.get("pending_frames")
    return bool(frames) and all(frame.get(OWNER_ASKED_KEY) is True for frame in frames)


def _owner_user(payload: Mapping[str, Any]) -> bool:
    user_id = payload.get("user_id")
    return isinstance(user_id, str) and (user_id == "admin" or user_id.startswith("paired:"))


def turn_api_user_id(
    payload: Optional[Mapping[str, Any]],
    source: Optional[str],
    session_row: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """The API user a turn on ``session_row`` runs as; ``None`` means the owner.

    An explicit ``payload.api_user_id`` wins. Otherwise the turn runs as the key
    that owns the session (walking worker parents): a turn submitted without a
    principal on a key's session must never get the owner's admin tools and
    credentials. The one way to run as the owner on a key's session is the
    owner path, a message the owner typed or queued on their own chat socket
    (``user``/``queue`` source stamped with the owner's socket ``user_id``). An
    owner stamp on any other source (a wake or continuation that copied it from
    an earlier turn) is refused and the turn runs as the key.
    """
    payload = payload or {}
    explicit = payload.get("api_user_id")
    if explicit:
        return explicit
    owner_key = session_api_user_id(session_row)
    if not owner_key:
        return None
    if _owner_sent(payload, source):
        return None
    return owner_key


def requester_of(
    payload: Optional[Mapping[str, Any]], source: Optional[str], session_row: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """The key that asked for a turn, or ``None`` when the owner did.

    Not always who it runs as (:func:`turn_api_user_id`): what the owner says on
    a voice call in a key's chat is theirs and runs as the key."""
    payload = payload or {}
    return None if owner_asked(payload, source) else turn_api_user_id(payload, source, session_row)


def follow_up(turn: Optional[Mapping[str, Any]]) -> dict:
    """What a turn that goes on with ``turn`` carries of who asked for it."""
    turn = turn or {}
    return {OWNER_ASKED_KEY: True} if owner_asked(turn.get("payload") or {}, turn.get("source")) else {}


# The owner wrote this message to a worker of the key's: it starts whatever the
# key's state, and is the key's work in every other way.
OWNER_SENT_KEY = "owner_sent"

OWNERS_WORKER = "The owner started this worker, so only the owner can send to it or change it."


ONE_AGENT = "This worker keeps the agent it started with. Start a new chat to use another agent."
NO_AGENT = "That agent no longer exists. Pick another agent."


class WorkerRefused(ValueError):
    """A Task worker in an API key's chat does not take this request."""


def worker_side(row: Optional[Mapping[str, Any]]) -> Optional[bool]:
    """Whose a Task worker in an API key's chat is, for as long as it exists: True
    is the owner's, False the key's. None for every other chat, where each
    request has a requester of its own. Blocking."""
    if not row or not row.get("is_worker") or not session_api_user_id(row):
        return None
    return bool(row.get("owner_worker"))


def worker_refusal_for(sender: Optional[Mapping[str, Any]], row: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Why ``sender`` may not send to this worker or change it, or None. A sender
    nobody named is read as the key. Blocking."""
    if worker_side(row) is not True or requester_of(sender or {}, "user", row) is None:
        return None
    return OWNERS_WORKER


# What a worker is started with beside its agent: its role and its tool limits.
_LAUNCH_SETTINGS = ("system_prompt_append", "tool_allowlist", "tool_denylist")


def launch_record(profile_id: str, settings: Mapping[str, Any], checkout: Any = None) -> dict:
    """What ``sessions.worker_launch`` keeps of a worker of a key's. The text about
    its checkout is kept apart: it is true only where that checkout is."""
    record = {"profile_id": profile_id, **{name: settings[name] for name in _LAUNCH_SETTINGS if settings.get(name)}}
    if checkout:
        record["checkout"] = {"path": checkout.path, "branch": checkout.branch, "instructions": checkout.instructions()}
    return record


def worker_launch(row: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """What a worker of a key's was started with; it keeps the role and the tool
    limits for as long as it exists. None for every other chat, and for a worker
    from before this was kept. Blocking."""
    from app.db.base import parse_jsonb

    launch = parse_jsonb((row or {}).get("worker_launch"))
    return launch if isinstance(launch, dict) and launch.get("profile_id") and worker_side(row) is False else None


def worker_agent_refusal(row: Optional[Mapping[str, Any]], named: Optional[str]) -> Optional[str]:
    """Why no request may name the agent ``named`` in the chat ``row``, or None. A
    worker of a key's has one agent, the saved one. Once that is deleted, the next
    one named takes its place, if the key may use it. Blocking."""
    if not named or named == (row or {}).get("profile_id") or worker_side(row) is not False:
        return None
    if row.get("profile_id"):
        return ONE_AGENT
    from app.db import database

    refusal = worker_refusal(session_api_user_id(row), named, for_owner=True)
    if refusal:
        return f"{refusal} Pick another agent."
    return None if database.get_profile(named) else NO_AGENT


def settle_worker_agent(cursor: Any, row: Mapping[str, Any], named: Optional[str]) -> bool:
    """Make the agent a request names the one of the worker ``row``, whose own was
    deleted, and of what waits there; True when it did. Part of taking that request:
    ``cursor`` holds the row's lock, and a refusal undoes both. :class:`WorkerRefused`
    unless the worker runs on exactly that agent, so of two at once the first is kept."""
    if not named or named == row["profile_id"] or worker_side(row) is not False:
        return False
    if row["profile_id"]:
        raise WorkerRefused(ONE_AGENT)
    cursor.execute("UPDATE sessions SET profile_id = %s WHERE id = %s AND EXISTS (SELECT 1 FROM agents WHERE id = %s)",
                   (named, row["id"], named))
    if not cursor.rowcount:
        raise WorkerRefused(NO_AGENT)
    cursor.execute("UPDATE turns SET profile_id = %s WHERE session_id = %s AND state = 'queued'", (named, row["id"]))
    return True


def worker_run(row: Optional[Mapping[str, Any]], payload: Mapping[str, Any],
               profile_id: Optional[str], overrides: Optional[Mapping[str, Any]]) -> tuple:
    """The agent and settings a turn in the chat ``row`` runs with: in a worker of a
    key's the saved agent, with the role and tool limits it was started with.
    Instructions a request of the key's brings come after the role, for it and what
    goes on with it. ``payload`` is :func:`worker_payload`'s. Applying it again
    changes nothing. Blocking."""
    if worker_side(row) is not False:
        return profile_id, overrides
    agent = row.get("profile_id") or profile_id
    launch = worker_launch(row)
    if launch is None:
        return agent, overrides
    checkout = launch.get("checkout") or {}
    base, tree = launch.get("system_prompt_append") or "", checkout.get("instructions")
    here = checkout and (checkout["path"], checkout.get("branch")) == (row.get("worktree_path"), row.get("worktree_branch"))
    # A message of the owner's or an agent's is a request that brings none.
    own = "" if payload.get(OWNER_SENT_KEY) or payload.get(PEER_REQUEST_KEY) else (
        (overrides or {}).get("system_prompt_append") or "")
    if own.startswith(base):  # Copied from an earlier turn.
        own = own.removeprefix(base).strip().removeprefix(tree or "").strip()
    run = {name: value for name, value in (overrides or {}).items() if name not in _LAUNCH_SETTINGS}
    run.update({name: launch[name] for name in _LAUNCH_SETTINGS if launch.get(name)})
    text = "\n\n".join(filter(None, (base, here and tree, own)))
    return agent, {**run, "system_prompt_append": text} if text else run


def fork_settings(row: Mapping[str, Any], api_user_id: Optional[str]) -> Mapping[str, Any]:
    """The chat ``row`` with the settings a fork of it by ``api_user_id`` (None is
    the owner) starts from: the forker's own there. A worker of the other side has
    none of theirs, so its copy asks. Blocking."""
    from app.db.sessions import settings_for

    side = worker_side(row)
    if side is not None and side != (not api_user_id):
        return {**row, "permission_mode": "default", "owner_permission_mode": None}
    return settings_for(row, owner=not api_user_id)


def worker_payload(row: Optional[Mapping[str, Any]], source: Optional[str],
                   payload: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """``payload`` as a turn in the chat ``row`` carries it. A worker in a key's
    chat has one requester, so all its turns are that one's, whoever wrote them;
    other chats keep the payload as it is.

    Raises :class:`WorkerRefused` for a key's request to a worker of the owner's.
    Applying it again changes nothing. Blocking."""
    side = worker_side(row)
    if side is None:
        return payload
    out = dict(payload or {})
    asked = owner_asked(out, source)
    if side and not asked and _is_request(out, source) and (out.get("api_user_id") or source == PEER_SOURCE):
        raise WorkerRefused(OWNERS_WORKER)
    if out.get("pending_frames"):
        out["pending_frames"] = [{**frame, OWNER_ASKED_KEY: side} for frame in out["pending_frames"]]
    if side:
        return {**out, OWNER_ASKED_KEY: True}
    out.pop(OWNER_ASKED_KEY, None)
    if _owner_user(out):
        out.pop("user_id")
    out["api_user_id"] = session_api_user_id(row)
    if asked and source in (*REQUEST_SOURCES, PEER_SOURCE):
        out[OWNER_SENT_KEY] = True
    return out


def asked_by(session_id: str) -> Optional[dict]:
    """Who the work now running in ``session_id`` is for, as the stamp of a turn
    that goes on with it. ``None`` in the owner's own chat. Blocking."""
    from app.core.provider import session_admission
    from app.db import database, turns

    row = database.get_session(session_id)
    key = session_api_user_id(row)
    if not key:
        return None
    side = worker_side(row)
    if side is not None:
        return {"api_user_id": key, **({OWNER_ASKED_KEY: True} if side else {})}
    # The run holding the chat decides. A turn that could not record its end
    # still reads as live beside it.
    live = turns.get_live_turn(session_id)
    if live is None or session_admission.keys_run(session_id):
        return {"api_user_id": key}
    payload = live["payload"]
    runs_as = turn_api_user_id(payload, live.get("source"), row)
    if runs_as is None:
        return {"user_id": payload["user_id"]}
    return {"api_user_id": runs_as, **follow_up(live)}


def card_asked_by(session_id: str, payload: Mapping[str, Any]) -> Optional[dict]:
    """:func:`asked_by` for a card. A Task worker's card shows in its parent's
    chat and names the worker (``provider_agent``)."""
    return asked_by((payload.get("provider_agent") or {}).get("worker_session_id") or session_id)


def sender_key(sender: Mapping[str, Any], session_id: str) -> Optional[str]:
    """The key ``sender`` acts as in ``session_id``, or ``None`` for the owner.
    Blocking."""
    from app.db import database

    return requester_of(sender, "user", database.get_session(session_id))


def asking_key(session_id: str) -> Optional[str]:
    """The key the work now running in ``session_id`` is for, or ``None`` when it
    is for the owner. Blocking."""
    asker = asked_by(session_id)
    return asker.get("api_user_id") if asker and not owner_asked(asker, "user") else None


def asking_key_once(session_id: str) -> Callable[[], Optional[str]]:
    """:func:`asking_key`, read on first use and once, for one check of several rules."""
    return cache(lambda: asking_key(session_id))


def card_stamp(session_id: str, payload: Mapping[str, Any]) -> Optional[dict]:
    """Who an answer the app itself gives to a card is for: whoever's turn asked,
    or the chat's key for a card that does not say. ``None`` in the owner's own
    chat. Blocking."""
    from app.db import database

    key = session_api_user_id(database.get_session(session_id))
    return (payload.get(ASKED_BY_KEY) or {"api_user_id": key}) if key else None


def card_follow_up(payload: Mapping[str, Any]) -> dict:
    """:func:`follow_up` of the turn a card came from."""
    return follow_up({"payload": payload.get(ASKED_BY_KEY) or {}, "source": "user"})


def mark_frames(session_id: str, frames: Iterable[Mapping[str, Any]]) -> list:
    """``frames`` of finished background work, each marked with whether the owner
    asked for it, unless its producer already said: the worker turn a frame
    names says, else the record kept when the work, or the Swarm it is a step
    of, started. Work with none of these is the key's. Blocking."""
    from app.core.task_registry import task_registry
    from app.db import background_tasks, database, turns

    frames = [dict(frame) for frame in frames]
    if session_api_user_id(database.get_session(session_id)):
        for frame in frames:
            if OWNER_ASKED_KEY in frame:
                continue
            named = str(frame.get("agent_message_turn_id") or "")
            turn = turns.get_turn(named) if named else None
            if turn is not None:
                frame[OWNER_ASKED_KEY] = bool(follow_up(turn))
                continue
            recorded = None
            for work in (frame.get("task_id"), frame.get("tool_use_id")):
                if work and recorded is None:
                    recorded = task_registry.owner_asked(session_id, str(work))
                    if recorded is None:
                        recorded = background_tasks.owner_asked(session_id, str(work))
            frame[OWNER_ASKED_KEY] = bool(recorded)
    return frames


def message_asked(session_id: str, sender: str) -> dict:
    """What a message ``sender``'s session puts on the turn it queues in
    ``session_id``, a key's chat: whether the owner asked for it. To a worker of
    the key's, only that the owner sent it (:func:`worker_payload`). Blocking."""
    from app.db import database

    target = database.get_session(session_id)
    if not session_api_user_id(target) or not owner_asks(sender, database.get_session(sender)):
        return {}
    return {OWNER_SENT_KEY if worker_side(target) is False else OWNER_ASKED_KEY: True}


def peer_stamp(session_id: str, sender: str) -> dict:
    """:func:`message_asked` for a message of its own, which waits on the key like
    any other request (:func:`start_refused`). What a worker tells the chat that
    started it goes on with that chat's work instead. Blocking."""
    from app.db import database

    if not session_api_user_id(database.get_session(session_id)):
        return {}
    from_worker = database.get_session(sender) or {}
    reports = bool(from_worker.get("is_worker")) and from_worker.get("parent_session_id") == session_id
    return {**message_asked(session_id, sender), **({} if reports else {PEER_REQUEST_KEY: True})}


def message_refusal(session_id: str, sender: str, agent: Callable[[], Optional[str]]) -> Optional[str]:
    """Why ``sender``'s session may not message ``session_id``, a key's chat, or
    None: a worker the owner started takes no message of the key's, and the key
    must still be allowed ``agent``, the one the message runs on. Blocking."""
    from app.db import database

    row = database.get_session(session_id)
    key = session_api_user_id(row)
    asked = peer_stamp(session_id, sender) if key else {}
    if not asked.get(PEER_REQUEST_KEY) or asked.get(OWNER_ASKED_KEY) or asked.get(OWNER_SENT_KEY):
        return None
    if worker_side(row):
        return OWNERS_WORKER
    return worker_refusal(key, (row["is_worker"] and row["profile_id"]) or agent() or row.get("profile_id"))


def held_notes_wait(session_id: str) -> bool:
    """Whether the notes held for a worker of a key's stay held: the key is off, so
    they must not go in with what the owner writes there. Blocking."""
    from app.db import database

    row = database.get_session(session_id)
    return worker_side(row) is False and worker_refusal(session_api_user_id(row), row["profile_id"]) is not None


def call_sender(api_user_id: Optional[str]) -> dict:
    """Who speaks on a voice call: the key it was opened with, else the owner."""
    return {"api_user_id": api_user_id} if api_user_id else {"user_id": "admin"}


def call_stamp(api_user_id: Optional[str], session_row: Optional[Mapping[str, Any]]) -> dict:
    """What a voice call puts on a turn it queues for ``session_row``: the key it
    was opened with, or on the owner's call that the owner asked. In a key's
    chat that one runs as the key too, while the key is in use. Blocking."""
    if api_user_id:
        return {"api_user_id": api_user_id}
    key = session_api_user_id(session_row)
    if not key:
        return {}
    from app.db import database

    active = (database.get_api_user(key) or {}).get("is_active", False)
    return {**call_sender(None), **({"api_user_id": key} if active else {})}


OWNER_ANSWERS = "The owner's request is waiting for this, so only the owner can answer it."


def set_by(sender: Optional[Mapping[str, Any]], row: Optional[Mapping[str, Any]], *,
           message: bool = False) -> Optional[str]:
    """Who sets a permission mode or Away mode, for ``set_session_run_binding``:
    ``None`` is the key of a key's chat, also when nobody is named. Blocking."""
    from app.db.sessions import SENT_BY_OWNER, SET_BY_OWNER

    if requester_of(sender or {}, "user", row) is not None:
        return None
    return SENT_BY_OWNER if message else SET_BY_OWNER


def answer_refusal(sender: Mapping[str, Any], session_id: str, payload: Mapping[str, Any]) -> Optional[str]:
    """Why ``sender`` may not decide this card, or None when they may.

    An answer goes into the work that asked, so it is up to whoever asked for
    that. ``sender`` is the authenticated ``user_id`` and ``api_user_id``; empty,
    it is read as the chat's key. A card from before cards recorded who asked is
    its running turn's."""
    return None if sender_key(sender, session_id) is None else key_answer_refusal(session_id, payload)


def key_answer_refusal(session_id: str, payload: Mapping[str, Any]) -> Optional[str]:
    """:func:`answer_refusal` for a sender already known to be a key. Blocking."""
    asker = payload.get(ASKED_BY_KEY) or card_asked_by(session_id, payload)
    return OWNER_ANSWERS if asker and owner_asked(asker, "user") else None


# What a person or a program sends, as opposed to a turn that goes on with work
# the chat already has: a wake, a worker, a continuation.
REQUEST_SOURCES = ("user", "queue", "worktree", "api", "connector", "resume")
# A message from another chat or agent. It is a request too when it says so: the
# same source carries what goes on with a worker's own earlier work.
PEER_SOURCE = "agent_message"
PEER_REQUEST_KEY = "peer_request"


def _is_request(payload: Mapping[str, Any], source: Optional[str]) -> bool:
    return source in REQUEST_SOURCES or (source == PEER_SOURCE and payload.get(PEER_REQUEST_KEY) is True)


def start_refused(turn: Mapping[str, Any]) -> bool:
    """Whether a queued turn may not start, because the key that asked for it is
    disabled or deleted, may no longer use the turn's agent, or asks it of a
    worker the owner started. Blocking.

    Only a new request waits on its key, which every route a key can use names
    on the turn. The owner's own, one that had started before (a restart put it
    back in the queue), an answer Away mode gave and every follow-up of earlier
    work start whatever the key's state."""
    payload = turn.get("payload") or {}
    source = turn.get("source")
    api_user_id = payload.get("api_user_id")
    if (not _is_request(payload, source) or not (api_user_id or source == PEER_SOURCE)
            or owner_asked(payload, source) or payload.get("accepted_input_order") is not None
            or payload.get("question_answer_human_input") is False):
        return False
    from app.db import database

    row = database.get_session(turn["session_id"]) or {}
    side = worker_side(row)
    if side is not None and (side or payload.get(OWNER_SENT_KEY) is True):
        return side
    return worker_refusal(api_user_id or session_api_user_id(row),
                          turn.get("profile_id") or row.get("profile_id")) is not None


def viewer_api_user_id(session_id: Optional[str]) -> Optional[str]:
    """The API user behind an app session id or its store (``sdk``) id.

    ``None`` when the session is the owner's or has no app row (a store-only
    session, such as a standalone fluid run, is never an API key's).
    """
    if not session_id:
        return None
    from app.db import database

    row = database.get_session(session_id) or database.get_session_by_sdk_id(session_id)
    return session_api_user_id(row)


def visible_store_ids(store_ids: Iterable[str], api_user_id: str) -> Set[str]:
    """The subset of transcript-store ids whose app session ``api_user_id`` owns.

    A store id with no app session row is nobody's key's, so it is never
    visible to one. An app session id is accepted too: recall names a session
    another worker runs by it, since that session has no store id here.
    """
    from app.db import database
    from app.db.base import get_db

    ids = sorted({sid for sid in store_ids if sid})
    if not ids:
        return set()
    placeholders = ", ".join(["%s"] * len(ids))
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, sdk_session_id, api_user_id, is_worker, parent_session_id "
            f"FROM sessions WHERE sdk_session_id IN ({placeholders}) "
            f"OR id IN ({placeholders})",
            ids + ids,
        )
        rows = [dict(r) for r in cur.fetchall()]
    wanted = set(ids)
    visible: Set[str] = set()
    for row in rows:
        owner = row.get("api_user_id")
        if not owner and row.get("is_worker") and row.get("parent_session_id"):
            owner = session_api_user_id(database.get_session(row["parent_session_id"]))
        if owner == api_user_id:
            visible.update(
                key for key in (row.get("sdk_session_id"), row.get("id")) if key in wanted
            )
    return visible


SUBSCRIPTION_MODEL_WARNING = (
    "This API user's model uses your personal subscription, so its runs are "
    "refused. Pick a model on an API-key provider."
)
SUBSCRIPTION_AGENT_WARNING = (
    "Agent “{agent}” runs on your personal subscription, so this API "
    "user's runs on it are refused. Pick a model on an API-key provider here, "
    "or change the agent's model."
)


CONNECTOR_NO_OWNER_WARNING = (
    "{connector} runs on your personal subscription, so its messages are "
    "refused. Add your own account under the connection so your messages can "
    "use it, or pick a model on an API-key provider."
)


def owner_sender_connector(user_id: Optional[str]) -> Optional[Mapping[str, Any]]:
    """The connector bound to API user ``user_id`` that can recognise the
    owner's own account (``connector_service.OWNER_SENDER_TYPES``), or
    ``None``. Messages from the owner's account on it may use the owner's
    subscriptions, so its API user may be set to one. Blocking.
    """
    if not user_id:
        return None
    from app.core import connector_service
    from app.db import database

    for row in database.get_all_connectors() or []:
        if row.get("api_user_id") == user_id and row.get("type") in connector_service.OWNER_SENDER_TYPES:
            return row
    return None


def _subscription_reason(user: Mapping[str, Any]) -> Optional[str]:
    from app.core import credential_gate

    model = user.get("model")
    if model:
        return SUBSCRIPTION_MODEL_WARNING if credential_gate.selection_uses_subscription(model) else None
    from app.db import database

    for profile_id in user.get("profile_ids") or []:
        profile = database.get_profile(profile_id)
        if not profile:
            continue
        config = profile.get("config") or {}
        if (config.get("model") or config.get("provider")) and credential_gate.selection_uses_subscription(
            config.get("model"), config.get("provider")
        ):
            return SUBSCRIPTION_AGENT_WARNING.format(agent=profile.get("name") or profile_id)
    return None


def subscription_warning(user: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Why ``user``'s saved setup would be refused for using the owner's
    subscription sign-in (``credential_gate.requester_refusal``), or ``None``.

    The key's own model decides when it has one. With none ("Agent default")
    each of its assigned agents' saved models is checked. An agent with no
    saved model, or a key open to every agent, is not flagged here: the run
    is still refused at start if it lands on a subscription. A key that runs a
    connector which knows the owner's own account is fine once that account
    is set: only the owner's messages use the subscription. Blocking.
    """
    if not user:
        return None
    try:
        reason = _subscription_reason(user)
        if not reason:
            return None
        connector = owner_sender_connector(user.get("id"))
        if connector is None:
            return reason
        from app.core import connector_service

        if connector_service.owner_sender_ids(connector):
            return None
        return CONNECTOR_NO_OWNER_WARNING.format(connector=connector.get("name") or "This connection")
    except Exception:  # noqa: BLE001 — a warning must never break the settings list
        import logging

        logging.getLogger(__name__).warning("Could not check an API user's model", exc_info=True)
    return None


def owner_asks(session_id: str, row: Optional[Mapping[str, Any]]) -> bool:
    """Whether the turn now running in ``session_id`` is the owner's own request
    or goes on with one. Blocking."""
    from app.core.provider import session_admission
    from app.db import turns

    side = worker_side(row)
    if side is not None:
        return side
    if session_api_user_id(row) and session_admission.keys_run(session_id):
        return False
    live = turns.get_live_turn(session_id)
    return live is not None and requester_of(live["payload"], live.get("source"), row) is None


def worker_refusal(api_user_id: Optional[str], profile_id: str, *, for_owner: bool = False) -> Optional[str]:
    """Why a session running as ``api_user_id`` may not start a worker, or send a
    message to run, on ``profile_id``; ``None`` = allowed.

    The owner is unrestricted. An API key is held to its assigned agents
    (``profile_ids``, empty = any), and a key that was deleted or deactivated
    may not start anything. ``for_owner``: the owner asked for the worker in the
    key's chat, which they may whatever the key's state.
    """
    if not api_user_id:
        return None
    from app.db import database

    user = database.get_api_user(api_user_id)
    if for_owner:
        user = {**(user or {}), "is_active": True}
    if not user or not user.get("is_active", True):
        return "This session's API key is no longer active."
    allowed = user.get("profile_ids") or []
    if allowed and profile_id not in allowed:
        return f"This API key is not allowed to use agent '{profile_id}'."
    return None


def attached_refusal(api_user_id: Optional[str], session: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Why a voice call that ``api_user_id`` attached may no longer act in
    ``session``, its conversation; ``None`` = allowed.

    ``api_user_id`` is the key the call authenticated with (``None`` = the
    owner), not the session's.
    """
    if not api_user_id:
        return None
    from fastapi import HTTPException

    from app.api.sessions_helpers import check_session_access_for_api_user
    from app.db import database

    user = database.get_api_user(api_user_id)
    if not user or not user.get("is_active", True):
        return "this call's API key no longer has access."
    try:
        check_session_access_for_api_user(dict(user), dict(session or {}))
    except HTTPException:
        return "this call's API key may not answer requests or start work in this conversation."
    return worker_refusal_for({"api_user_id": api_user_id}, session)


def call_refusal(
    api_user_id: Optional[str], principal: Optional[Mapping[str, Any]], session_id: str
) -> Optional[str]:
    """Why an open voice call has lost its access; ``None`` = it carries on.

    The one rule that ends a call: the credential it was opened with
    (``principal``) must still be live, which a rotated key is not, and
    :func:`attached_refusal` must allow its conversation. The owner's calls
    are never refused.
    """
    if not api_user_id:
        return None
    from app.core import mobile_tool_identity
    from app.db import database

    try:
        mobile_tool_identity.revalidate(principal)
    except PermissionError as exc:
        return str(exc)
    return attached_refusal(api_user_id, database.get_session(session_id))
