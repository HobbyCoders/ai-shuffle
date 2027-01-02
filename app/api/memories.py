"""Owner-only management of everything agents remember (not AGENTS.md).

One list: what the owner said, what agents saved and what the learner picked
up, behaviour rules ("When X: do Y") included. A rule is a fact under a
``behavior.<family>.<digest>`` key and is told to every chat in its scope; any
other memory is found by when it applies. What was learned in the last days is
``new`` and can be undone. The learner's own setup is app.api.learner."""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from app.api.auth import require_admin
from app.core.fluid_memory import store_for_owner
from app.db.async_database import run_sync
from app.core.project_resolver import origin_for_legacy_project
from app.db.projects import get_all_projects, get_projects_by_ids
from app.db.projects_v2 import get_projects_v2_by_ids
from fluid.codemode import behavior, facts, standing, triggers
from fluid.codemode.skills import MAX_MEMORY_CHARS
from fluid.codemode.transactions import file_transaction

logger = logging.getLogger(__name__)
_UNAVAILABLE = "Memories are unavailable on this worker. Please try again later."
_OWN_WORDS = ("This is your own message, kept word for word, so agents can act on it. "
              "Delete it, or tell an agent in a chat what you want instead.")
_NOT_FOUND = "This memory could not be found on this worker."
_CHANGED = "This memory changed since you opened it. Refresh it and try again."
# What was learned counts as new, and can be undone, for this long.
NEW_FOR_SECONDS = 3 * 86400
_RULE_WHEN = "When working with the owner (behaviour rule)"


class MemoryRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def plain_validation(request):
            try:
                return await handler(request)
            except RequestValidationError:
                # Do not echo rejected input (which might itself be a secret).
                raise HTTPException(422, "Provide memory text, a when line or null, and the version of the memory you opened.") from None

        return plain_validation


router = APIRouter(prefix="/api/v1/memories", tags=["memories"], route_class=MemoryRoute,
                   dependencies=[Depends(require_admin)])


_VERSION_CHARS = 16


class MemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: StrictStr
    when: StrictStr | None
    # An act-time rule's index line; omitted or null keeps it, "" clears it.
    summary: StrictStr | None = None
    # Which models a rule is for; omitted or null keeps it.
    applies_to: StrictStr | None = None
    expected_revision: int = Field(ge=1, strict=True)
    expected_metadata_version: StrictStr = Field(min_length=1, max_length=_VERSION_CHARS)


class MemoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: StrictStr
    # Without one every chat is told: a behaviour rule.
    when: StrictStr | None = None
    applies_to: StrictStr = behavior.ALL


class MemoryVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    expected_metadata_version: StrictStr = Field(min_length=1, max_length=_VERSION_CHARS)


def _visible(entry, store_id):
    # memory.coexist.* rows are internal pair answers, not saved memories.
    return (not str(entry.get("key") or "").startswith("memory.coexist.")
            and facts.visible_on(entry, store_id))


def _is_rule(entry):
    return behavior.is_rule_key(entry.get("key"))


def _metadata_version(entry):
    # The store's revision is too coarse for an owner's open form. These are
    # what a replica merge or link repair can change while it stands still, and
    # a save replaces or clears all of them, so a form must have seen them first.
    # Older copies carry no stamps, so a merge can change a when-line with no
    # stamp moving: the values themselves count, exactly as stored. Clock counts
    # only rise, so they reveal any change; their actor names can't be used,
    # because a store that predates store_id gets a new random one on each read.
    # Usage counters are left out: a Recall must not make a form stale.
    state = [entry.get("when") or "", entry.get("when_basis"), bool(entry.get("always")),
             entry.get("summary") or "",
             [facts.metadata_stamp(entry, field) for field in facts.METADATA_FIELDS],
             sorted((entry.get("clock") or {}).values()), entry.get("superseded_by"),
             bool(entry.get("supersession_confirmed"))]
    return hashlib.sha256(repr(state).encode()).hexdigest()[:_VERSION_CHARS]


def _require_metadata_version(entry, expected):
    if _metadata_version(entry) != expected:
        raise HTTPException(409, _CHANGED)


def _project_names(entries):
    # Undo may bring a rule back to the project it was learned in.
    scopes = {scope for entry in entries for scope in
              (entry.get("scope"), (entry.get("history") or [{}])[-1].get("scope"))}
    ids = {scope[8:] for scope in scopes if scope and scope.startswith("project:")}
    # A chat's memories are keyed by its project_v2 id, older ones by its first.
    # A rename changes only this worker's own project, so its name comes first.
    shared = get_projects_v2_by_ids(ids)
    mine = {origin_for_legacy_project(p): p["name"] for p in get_all_projects()} if shared else {}
    names = {pid: row["name"] for pid, row in get_projects_by_ids(ids).items()}
    names.update((pid, mine.get(row["origin"]) or row["name"]) for pid, row in shared.items())
    return {pid: name for pid, name in names.items() if name}


def _tier(entry):
    if entry.get("protected"):
        return "user"
    learned = _is_rule(entry) or not entry.get("durable") or entry.get("saved_by") == "learner"
    return "learned" if learned else "agent"


def _scope_label(scope, project_names):
    if scope == "global":
        return "All projects"
    return (project_names.get(scope[8:]) if scope.startswith("project:") else None) or "Other project"


def _news(entry):
    """What was learned in the last days and can be undone, or None."""
    change = facts.learned_change(entry)
    return change if change and time.time() - change["at"] < NEW_FOR_SECONDS else None


def _only_moved(entry, past):
    """Whether only where ``entry`` counts changed since ``past``."""
    return bool(past) and past["text"] == entry["text"] and past.get("key", entry.get("key")) == entry.get("key") and (
        past.get("scope") not in (None, entry.get("scope", "global")))


def _previous_text(entry, past, project_names):
    """What Undo brings back, None when it deletes: where it counted and a
    rule's earlier models are named when they changed."""
    if not past:
        return None
    text = past["text"]
    if past.get("scope") not in (None, entry.get("scope", "global")):
        text = f"{_scope_label(past['scope'], project_names)}: {text}"
    was = behavior.rule_family(past.get("key")) if _is_rule(entry) else None
    if was and was != behavior.rule_family(entry["key"]):
        text = f"{behavior.FAMILY_LABELS.get(was, was)}: {text}"
    return text


def _rule_fields(entry):
    if not _is_rule(entry):
        return None
    family = behavior.rule_family(entry["key"]) or behavior.ALL
    return {"applies_to": family, "applies_label": behavior.FAMILY_LABELS.get(family, family)}


def _item(entry, status, project_names):
    scope = entry.get("scope", "global")
    protected = bool(entry.get("protected"))
    rule = _rule_fields(entry)
    news = _news(entry) if status == "active" else None
    moved = bool(news) and _only_moved(entry, news["before"])
    return {
        "id": entry["id"],
        "revision": entry.get("revision", 1),
        "metadata_version": _metadata_version(entry),
        "text": entry["text"],
        # A rule is told to every chat, so it has no when-line to edit.
        "when": None if rule else facts.written_when(entry),
        "status": status,
        "tier": _tier(entry),
        "rule": rule,
        # A lasting permission in the owner's own words: listed and deleted, never edited.
        "permission": standing.is_key(entry["id"]),
        "new": bool(news),
        "previous_text": None if moved or not news else _previous_text(entry, news["before"], project_names),
        "moved_from": _scope_label(news["before"]["scope"], project_names) if moved else None,
        "source": entry.get("provenance", "session"),
        "scope": scope,
        "scope_label": _scope_label(scope, project_names),
        "always": facts.always_applies(entry),
        **(_act_fields(entry) if rule is None else {"act_time": False, "summary": None, "derived_summary": None}),
        "this_worker_only": bool(entry.get("worker")),
        "created_at": entry.get("created_at") or None,
        "updated_at": entry.get("updated_at") or None,
        "last_recalled_at": entry.get("last_recalled_at") or None,
        "expires_at": None if protected else entry.get("expires_at") or None,
        "uses": int(entry.get("uses") or 0),
    }


def _act_fields(entry):
    # An act-time rule (a command, path or tool trigger) is listed in the
    # # Memory index with its summary: the written one, else one derived from
    # the text, which the form shows as its placeholder.
    act_time = triggers.is_act_time(entry)
    summary = entry.get("summary") or None
    return {"act_time": act_time, "summary": summary,
            "derived_summary": facts.derived_summary(entry.get("text")) if act_time and not summary else None}


def _list():
    store = store_for_owner("local", initialize=False)
    doc = store._facts.snapshot(read_only=True)
    rows = [(entry, status) for bucket, status in ((doc["entries"], "active"), (facts.listed_archive(doc), "archived"))
            for entry in bucket if _visible(entry, doc["store_id"])
            and not (status == "active" and _is_rule(entry) and facts.is_superseded(entry))]
    rows += [(entry, "active") for entry in _permissions(store)]
    names = _project_names([entry for entry, _ in rows])
    items = [_item(entry, status, names) for entry, status in rows]
    items.sort(key=lambda item: item["updated_at"] or 0, reverse=True)
    return {"items": items, "limits": {"text_chars": MAX_MEMORY_CHARS, "when_chars": facts.MAX_WHEN_CHARS,
                                       "summary_chars": facts.MAX_SUMMARY_CHARS,
                                       "rule_chars": behavior.MAX_RULE_CHARS},
            "applies_to": [{"value": v, "label": behavior.FAMILY_LABELS.get(v, v)} for v in behavior.APPLIES_TO]}


def _permissions(store):
    """The owner's own standing messages (fluid.codemode.standing): listed with
    the memories, deleted like them, never edited. What he wants to be asked
    about only counts against them, so it is nothing for him to look after."""
    return [standing.as_entry(grant) for grant in standing.everywhere(store._facts)]


def _find(store, memory_id):
    if standing.is_key(memory_id):
        found = next((e for e in _permissions(store) if e["id"] == memory_id), None)
        if found is None:
            raise HTTPException(404, _NOT_FOUND)
        return found
    doc = store._facts.snapshot(read_only=True)
    for entry in doc["entries"] + doc["archived"]:
        if entry["id"] == memory_id and _visible(entry, doc["store_id"]):
            return entry
    raise HTTPException(404, _NOT_FOUND)


def _update(memory_id, body):
    store = store_for_owner("local")
    # Check visibility/control keys and write in one reentrant transaction, so
    # a concurrent replica cannot turn an ordinary fact into a hidden target.
    with file_transaction(store._facts.lock):
        entry = _find(store, memory_id)
        _require_metadata_version(entry, body.expected_metadata_version)
        if standing.is_key(entry["id"]):
            raise HTTPException(409, _OWN_WORDS)
        if _is_rule(entry):
            # Saved by the owner it is his: the learner reads it, never
            # rewrites it, and it no longer fades.
            text = _rule_text(body.text)
            applies = _applies(body.applies_to or behavior.rule_family(entry["key"]) or behavior.ALL)
            key = f"{behavior.KEY_PREFIX}{applies}.{str(entry['key']).rsplit('.', 1)[-1]}"
            _require_free_key(store, entry, key)
            fields = {"key": key, "when": _RULE_WHEN}
        else:
            text, fields = body.text, {"when": body.when}
            if body.summary is not None:
                fields["summary"] = body.summary
        saved = store.save_memory(text, memory_id=memory_id, expected_revision=body.expected_revision,
                                  protected=True, provenance="user", **fields)
        return _saved(store, saved.id)


def _saved(store, memory_id):
    # The stored row, not the returned MemoryEntry, carries the metadata stamps.
    entry = _find(store, memory_id)
    live = any(e["id"] == memory_id for e in store._facts.snapshot(read_only=True)["entries"])
    return _item(entry, "active" if live else "archived", _project_names([entry]))


def _applies(raw):
    applies = behavior.normalize_applies_to(raw)
    if applies is None:
        raise HTTPException(422, "Choose which models this is for.")
    return applies


def _rule_text(raw):
    text = " ".join(raw.split())
    if behavior.grants_permission(text):
        raise HTTPException(422, "This would let agents act without asking, which a saved line can't do. "
                                 "Tell an agent in a chat instead: your own message counts.")
    if len(text) > behavior.MAX_RULE_CHARS:
        raise HTTPException(422, f"Every chat is told this, so keep it under {behavior.MAX_RULE_CHARS} characters, "
                                 "or say when it applies.")
    try:
        return behavior.validate_rule(text)
    except ValueError:
        raise HTTPException(422, "Write what agents should do, in plain words.") from None


def _require_free_key(store, old, key, scope=None):
    """Refuse to move a rule onto a key another rule already holds in its
    scope: of two rows sharing one key only one stands. (The fact store
    refuses it too; this gives the owner a clear message.)"""
    held = old.get("scope", "global")
    scope = scope or held
    if old.get("key") == key and scope == held:
        return
    doc = store._facts.snapshot(read_only=True)
    if any(e["id"] != old["id"] and e.get("key") == key and e.get("scope", "global") == scope
           and _visible(e, doc["store_id"]) for e in doc["entries"]):
        raise HTTPException(409, "Another memory already says this for those models. Edit or delete that one instead.")


def _create(body):
    store = store_for_owner("local")
    if (body.when or "").strip():
        saved = store.save_memory(body.text, scope="global", provenance="user", protected=True, when=body.when)
    else:
        text = _rule_text(body.text)
        saved = store.save_memory(text, scope="global", provenance="user", protected=True,
                                  key=behavior.rule_key(_applies(body.applies_to), text), when=_RULE_WHEN)
    return _saved(store, saved.id)


def _undo(memory_id, body):
    """Undo the learner's last change: bring back the words it replaced, or
    delete what it added (with a deletion barrier, so it is not learned again).
    What the owner said himself has nothing to undo."""
    store = store_for_owner("local")
    with file_transaction(store._facts.lock):
        old = _find(store, memory_id)
        _require_metadata_version(old, body.expected_metadata_version)
        news = _news(old)
        if news is None:
            raise HTTPException(409, "Undo is only for what was learned in the last three days. Edit or delete it instead.")
        past = news["before"]
        if past is None:
            if not _forget_learned(store, memory_id, body.expected_revision):
                raise HTTPException(404, _NOT_FOUND)
            return {"deleted": memory_id}
        # Where it counted and its evidence come back with it, and for a rule its models.
        scope = past.get("scope")
        if _only_moved(old, past) and all(past.get(k) == old.get(k) for k in ("provenance", "saved_by")):
            # Only where it counts changed: the words, and whose they are, stay.
            if not store.move_memory(memory_id, scope, expected_revision=body.expected_revision, undo=True):
                raise HTTPException(409, "Another memory already has its place there. Edit or delete that one instead.")
            _make_room(store, old, scope, memory_id)
            return {"restored": _saved(store, memory_id)}
        fields = {"when": past.get("when") or old.get("when")}
        if _is_rule(old):
            key = past.get("key") or old["key"]
            _require_free_key(store, old, key, scope)
            fields = {"key": key, "when": old.get("when") or _RULE_WHEN}
        store.save_memory(past["text"], memory_id=memory_id, expected_revision=body.expected_revision, scope=scope,
                          provenance=past.get("provenance") or old.get("provenance"), durable=bool(old.get("durable")), automatic=True, undo=past,
                          **fields)
        _make_room(store, old, scope, memory_id)
        return {"restored": _saved(store, memory_id)}


def _make_room(store, old, scope, memory_id):
    """A learned rule that went back to another place is one more there."""
    if _is_rule(old) and scope and scope != old.get("scope", "global"):
        from fluid.codemode.continual import make_room_for_rules

        make_room_for_rules(store, scope, {memory_id})


def _forget_learned(store, memory_id, expected_revision):
    """Delete on every worker and stop it being learned again, without
    purging the learner's unread chat evidence (a memory Forget does that)."""
    return store.delete_memory(memory_id, explicit=True, expected_revision=expected_revision, purge_evidence=False)


def _delete(memory_id, expected_revision, expected_metadata_version):
    store = store_for_owner("local")
    with file_transaction(store._facts.lock):
        entry = _find(store, memory_id)
        _require_metadata_version(entry, expected_metadata_version)
        forget = _forget_learned if _is_rule(entry) else (
            lambda s, i, revision: s.delete_memory(i, explicit=True, expected_revision=revision))
        if not forget(store, memory_id, expected_revision):
            raise HTTPException(404, _NOT_FOUND)


def _store_error(exc):
    message = str(exc)
    if message.startswith("Unknown memory ID;"):
        return HTTPException(404, _NOT_FOUND)
    if message.startswith("Memory changed since it was read;"):
        return HTTPException(409, _CHANGED)
    if "says this, an older version of" in message:
        return HTTPException(409, "This is an older wording of a memory that has changed since. Edit that memory instead.")
    if (message.startswith(("Recall the existing fact and supply its revision", "another rule already holds"))
            or " exists as [" in message):
        return HTTPException(409, "Another memory already says this. Edit that one instead.")
    if message in (
        "This fact matches a deletion barrier; an explicit restore request is required",
        "This fact was forgotten; an explicit restore request is required",
    ):
        return HTTPException(409, "This memory matches a previously deleted fact and cannot be saved here.")
    validation = {
        f"Memory must contain 1–{MAX_MEMORY_CHARS} characters": f"Memory text must contain 1–{MAX_MEMORY_CHARS} characters.",
        "Memory contains a credential; save its location, not its value": "Memory text looks like a secret. Save its location, not its value.",
        "when contains a credential": "The when line looks like a secret. Save its location, not its value.",
        "when matches an injection pattern": "The when line contains unsafe instructions. Describe when the memory applies instead.",
        "summary contains a credential": "The summary looks like a secret. Save its location, not its value.",
        "summary matches an injection pattern": "The summary contains unsafe instructions. State the rule instead.",
        "summary must be one line": "The summary must be one line.",
    }
    if message in validation:
        return HTTPException(422, validation[message])
    if message.startswith(f"when must contain 1–{facts.MAX_WHEN_CHARS} characters:"):
        return HTTPException(422, f"The when line must contain 1–{facts.MAX_WHEN_CHARS} characters.")
    if message.startswith(f"summary must be at most {facts.MAX_SUMMARY_CHARS} characters"):
        return HTTPException(422, f"The summary must be at most {facts.MAX_SUMMARY_CHARS} characters.")
    if message.startswith("Memory has too many concurrent writers;"):
        return HTTPException(409, "This memory has conflicting changes. Refresh it and try again.")
    # Never include exception text/tracebacks: a storage decoder or validator
    # may carry a fact's value. Unknown failures are availability errors.
    logger.warning("Memory storage operation failed (%s)", type(exc).__name__)
    return HTTPException(503, _UNAVAILABLE)


async def _run(operation, *args):
    try:
        return await run_sync(operation, *args)
    except HTTPException:
        raise
    except Exception as exc:
        raise _store_error(exc) from None


@router.get("")
async def list_memories():
    return await _run(_list)


@router.post("", status_code=201)
async def create_memory(body: MemoryCreate):
    return await _run(_create, body)


@router.post("/{memory_id}/undo")
async def undo_memory(memory_id: str, body: MemoryVersion):
    return await _run(_undo, memory_id, body)


@router.put("/{memory_id}")
async def update_memory(memory_id: str, body: MemoryUpdate):
    return await _run(_update, memory_id, body)


@router.delete("/{memory_id}", status_code=204)
async def delete_memory(memory_id: str, expected_revision: Annotated[int, Query(ge=1)],
                        expected_metadata_version: Annotated[str, Query(min_length=1, max_length=_VERSION_CHARS)]):
    await _run(_delete, memory_id, expected_revision, expected_metadata_version)
    return Response(status_code=204)
