"""The data the morning brief's run gets in its prompt (#2261 S9).

The host gathers it from durable rows when the run starts and puts it in the
run prompt as one JSON object inside ``<brief_data>``, encoded the way
``duty_runs.prompt`` encodes trigger data (every ``<`` escaped, so the data
can never close its tag) and framed as untrusted data, never instructions.

Bounded: the encoded object is at most :data:`BRIEF_DATA_BYTES` bytes, each
text at most a few hundred characters. When it does not fit, whole items are
dropped in this order, oldest first within each, and each section says how
many it left out: the posts of the last 24 hours, then the waiting chats,
then duties (from the end of the list), then the held posts.

A post from a duty that reads Google mail, calendar or Drive comes in as
:data:`GOOGLE_POST_TEXT`, never its text: the brief run's prompt is stored
with the brief duty, which the 30-day sweep of Google duties does not
select, so a copy here would outlive the sweep. The brief still says that
the duty posted, and when.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core import watch_values as values

#: The encoded object's size limit, in UTF-8 bytes (a trigger payload's size).
BRIEF_DATA_BYTES = 12000
HELD_TEXT_CHARS = 400
LINE_TEXT_CHARS = 160
#: Rows read per section before fitting; the counts still cover every one.
READ_LIMIT = 50
#: What the brief gets for a post from a duty that reads Google data.
GOOGLE_POST_TEXT = "A post from a duty that reads Google mail, calendar or Drive; open it in the conversation to read it."


def _text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _when(value: Any) -> str | None:
    moment = values.at(value) if value else None
    return moment.isoformat(timespec="minutes") if moment else None


def _posts(
    agent_id: str, now: datetime, titles: dict[str, str],
) -> tuple[list[dict], list[dict], int, int]:
    """``(held, last_24h, held_total, last_24h_total)``: held posts (the brief's
    own row is not one) oldest first; delivered posts of the last 24 hours
    oldest first, one line each; the totals count what :data:`READ_LIMIT`
    left unread."""
    from app.core.google_workspace.retention import google_duties
    from app.db import agent_posts
    from app.db.base import get_db

    google = set(google_duties())

    def text(post: dict[str, Any], limit: int) -> str:
        return GOOGLE_POST_TEXT if post.get("watch_id") in google else _text(post.get("text"), limit)

    held = [
        {"at": _when(p.get("created_at")), "duty": titles.get(p.get("watch_id") or ""),
         "text": text(p, HELD_TEXT_CHARS)}
        for p in agent_posts.undelivered(agent_id, agent_posts.HELD, limit=READ_LIMIT)
        if p.get("kind") != agent_posts.KIND_BRIEF
    ]
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT watch_id,text,posted_at FROM agent_posts WHERE agent_id=%s AND status='posted'"
            " AND posted_at>=%s ORDER BY posted_at DESC LIMIT %s",
            (agent_id, now - timedelta(hours=24), READ_LIMIT),
        )
        recent = [
            {"at": _when(r.get("posted_at")), "duty": titles.get(r.get("watch_id") or ""),
             "line": text(r, LINE_TEXT_CHARS)}
            for r in reversed(c.fetchall())
        ]
        c.execute(
            "SELECT COUNT(*) FILTER (WHERE status='held' AND kind<>%s) AS held,"
            " COUNT(*) FILTER (WHERE status='posted' AND posted_at>=%s) AS recent"
            " FROM agent_posts WHERE agent_id=%s",
            (agent_posts.KIND_BRIEF, now - timedelta(hours=24), agent_id),
        )
        totals = c.fetchone()
    return held, recent, int(totals["held"]), int(totals["recent"])


_NEEDS = {"interaction": "a question or approval card", "prose": "a question in the chat",
          "explicit": "asked for your attention", "access": "an access request"}


def _waiting_chats(agent: dict[str, Any], now: datetime) -> list[dict]:
    """The owner's chats on this worker that wait on him (the "Needs you"
    state the attention dispatcher keeps, for the chats it owns), oldest wait
    first."""
    from app.db.base import get_db, parse_jsonb
    from app.services.attention_dispatcher import AttentionDispatcher

    conversation = agent.get("conversation_session_id")
    device = AttentionDispatcher.worker_id()
    if not device:
        return []
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id,title,push_attention_state FROM sessions WHERE owner_device_id=%s"
            " AND api_user_id IS NULL AND parent_session_id IS NULL AND COALESCE(hidden,FALSE)=FALSE"
            " AND id<>%s ORDER BY updated_at DESC LIMIT 200",
            (device, conversation),
        )
        rows = c.fetchall()
    chats = []
    for row in rows:
        state = parse_jsonb(row.get("push_attention_state")) or {}
        needs = state.get("needs") if isinstance(state, dict) else None
        if not needs:
            continue
        kinds = sorted({_NEEDS.get(str(n).split(":", 1)[0], "something") for n in needs})
        since = state.get("enqueued_at")
        minutes = None
        if isinstance(since, (int, float)):
            minutes = max(0, int((now.timestamp() - since) // 60))
        chats.append({"chat": _text(row.get("title") or "Untitled chat", 80), "waits_on": kinds,
                      "waiting_minutes": minutes})
    chats.sort(key=lambda chat: -(chat["waiting_minutes"] or 0))
    return chats[:READ_LIMIT]


def _duties(agent: dict[str, Any]) -> list[dict]:
    from app.core import watch_sources
    from app.core.agent_state import agent_watches

    rows = []
    for watch, duty in agent_watches(agent):
        if not duty:
            continue
        try:
            due = watch_sources.next_due(watch) if watch.get("status") == "active" else None
        except Exception:  # noqa: BLE001 - an odd older source still lists
            due = None
        rows.append({
            "duty": _text(watch.get("description"), 80),
            # A task's hidden duty is listed once, as the task it runs.
            "kind": "task" if duty.get("task_id") else (duty.get("kind") or "ordinary"),
            "status": watch.get("status"),
            "reason": _text(watch.get("reason"), 120) or None,
            "failures_in_a_row": int(watch.get("failures") or 0),
            "last_ran": _when(watch.get("last_fired_at")),
            "next": _when(due),
        })
    return rows


def context(agent: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """The brief's data, already within :data:`BRIEF_DATA_BYTES` once encoded. Blocking."""
    from app.core.agent_settings import spend_report
    from app.core.duty_runs import daily_cap
    from app.core.spending_limits import day_window
    from app.db import watches as watch_store

    now = now or datetime.now(UTC)
    titles = {row["id"]: row.get("description") or "" for row in watch_store.list_watches()}
    held, recent, held_total, recent_total = _posts(agent["id"], now, titles)
    spend = spend_report(agent, now)
    _day, start, _resets, _zone = day_window(now)
    data: dict[str, Any] = {
        "now": now.isoformat(timespec="minutes"),
        "held_posts": {"items": held, "left_out": max(0, held_total - len(held))},
        "posts_last_24h": {"items": recent, "left_out": max(0, recent_total - len(recent))},
        "chats_waiting_on_owner": {"items": _waiting_chats(agent, now), "left_out": 0},
        "spend_today": {
            "total_usd": spend["total_usd"], "daily_cap_usd": daily_cap(agent),
            "runs_held_by_cap": watch_store.agent_cap_held(agent["id"], daily_cap(agent), start),
        },
        "duties": {"items": _duties(agent), "left_out": 0},
    }
    return fit(data)


def encode(data: dict[str, Any]) -> str:
    """As ``duty_runs`` encodes trigger data: JSON with every ``<`` escaped."""
    return values.encode(data).replace("<", "\\u003c")


def fit(data: dict[str, Any], limit: int = BRIEF_DATA_BYTES) -> dict[str, Any]:
    """Drop whole items until the encoded object fits ``limit`` bytes."""
    data = json.loads(json.dumps(data, default=str))  # A copy we may trim.
    # Oldest first within each: these lists are oldest first, except duties,
    # which drop from the end of the list.
    order = [("posts_last_24h", 0), ("chats_waiting_on_owner", 0), ("duties", -1),
             ("held_posts", 0)]
    for key, index in order:
        section = data[key]
        while section["items"] and len(encode(data).encode()) > limit:
            section["items"].pop(index)
            section["left_out"] += 1
    return data


def context_json(agent_id: str, now: datetime | None = None) -> str:
    """The encoded brief data for agent ``agent_id`` ("{}" when it is gone). Blocking."""
    from app.db import owner_agents

    agent = owner_agents.get(agent_id)
    if not agent or agent.get("set_aside_at"):
        return "{}"
    return encode(context(agent, now))
