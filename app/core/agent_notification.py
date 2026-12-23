"""The phone notification text for the owner agent's alerts (#2261, phase 3).

The push itself stays empty: the relay forwards only ids
(``push_notification.send_notification``). An Android phone that receives a
needs-you push asks the worker it is bound to,
``GET /api/v1/owner/agent/notification?session_id=&version=``, and shows what
:func:`notice` returns, or its fixed text when the call fails.

Rules:
- Only the active agent's conversation, held by this worker, answers, and
  only for the attention version the phone was pushed (the current one).
  Everything else is the same ``None``, so the answer says nothing about
  other chats, other versions or why.
- The text comes from the ``agent_posts`` row that raised that version (the
  attention state's ``subject``) and its ``proposed_actions`` summaries, never
  from the transcript. Of a release, only the posts that need the owner count:
  a plain post or brief delivered with them raised nothing. It is bounded and
  stripped of control and bidi characters. A version raised by anything else
  (a question, a card, the agent's own NotifyDevices) has no text here: the
  phone shows its fixed text.
- ``kind`` lets the phone choose its own fixed, name-free lock-screen line;
  no text from here is shown on the lock screen.
"""

from __future__ import annotations

import re
from typing import Any

from app.core import agent_poster, owner_agent
from app.db import agent_actions, agent_posts
from app.db.base import get_db, parse_jsonb

TITLE_MAX = 60
BODY_MAX = 160
ELLIPSIS = chr(0x2026)
#: The most undecided actions looked at for one alert's text.
OPEN_LIMIT = 200
KIND_POST = "post"
KIND_BRIEF = "brief"
KIND_ACTION = "action"
#: The ids the push itself carries (``AttentionCommand.validId`` on Android).
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
#: A post id, the ``focus`` the tap opens: a task's progress line is
#: ``task-progress:<task id>`` and task ids may hold ``.`` and ``:``. Still
#: nothing a URL query or markup gives meaning to. The same rule is
#: ``AgentNotice.validFocus`` on Android and ``validPostId`` on the web.
_POST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
#: Kinds whose card ends in a send; the rest are "waiting for your OK".
_SEND_KINDS = frozenset({"mail.send", "mail.reply", "mail.forward", "chat.post", "calendar.invite"})
#: Control characters, and the bidi/zero-width marks that can make a line read
#: as something it is not.
_UNSAFE = re.compile("[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in (
    (0x00, 0x1F), (0x7F, 0x9F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2066, 0x2069), (0xFEFF, 0xFEFF),
)) + "]")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_LEAD = re.compile(r"^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+")
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|`+|~~)")


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def valid_post_id(value: Any) -> bool:
    return isinstance(value, str) and _POST_ID.fullmatch(value) is not None


def clip(text: Any, limit: int) -> str:
    """One display line: unsafe characters out, spaces folded, at most ``limit`` chars."""
    line = " ".join(_UNSAFE.sub(" ", str(text or "")).split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + ELLIPSIS


def first_line(text: Any) -> str:
    """The first line of a post that says something, with Markdown marks removed.

    Unsafe characters go first, so a line of nothing but a BOM or zero-width
    marks (quoted mail) is skipped like a blank one. Code blocks, rules and
    tables are skipped whole; they are judged before backticks are removed.
    """
    fenced = False
    for raw in str(agent_poster.visible_text(text) or "").splitlines():
        bare = " ".join(_UNSAFE.sub(" ", raw).split())
        if bare.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or bare.startswith(("---", "|")):
            continue
        line = " ".join(_EMPHASIS.sub("", _LEAD.sub("", _LINK.sub(r"\1", bare))).split())
        if line:
            return line
    return ""


def _waiting(post: dict[str, Any], open_ids: set[str]) -> list[dict[str, Any]]:
    """The post's proposed actions the owner has not dealt with."""
    value = post.get("proposed_actions")
    if isinstance(value, str):
        value = parse_jsonb(value)
    return [a for a in value if isinstance(a, dict) and a.get("action_id") in open_ids] \
        if isinstance(value, list) else []


def _actions(post: dict[str, Any], open_ids: set[str]) -> list[dict[str, Any]]:
    """Those of them that have a summary left to show."""
    return [a for a in _waiting(post, open_ids) if clip(a.get("summary"), BODY_MAX)]


def _action_line(actions: list[dict[str, Any]]) -> str:
    first = actions[0]
    ending = " is ready to send" if first.get("kind") in _SEND_KINDS else " is waiting for your OK"
    more = f" (+{len(actions) - 1} more)" if len(actions) > 1 else ""
    # The summary is clipped first, so the ending and count always show.
    room = BODY_MAX - len(ending) - len(more)
    return clip(first.get("summary"), room) + ending + more


def _shown_release_posts(release_id: str, session_id: str) -> list[dict[str, Any]]:
    """A release's posts that put a card in this conversation, brief first."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT p.* FROM agent_posts p JOIN session_events e ON e.id=p.event_id"
            " WHERE p.release_id=%s AND p.status='posted' AND p.session_id=%s"
            f" ORDER BY {agent_posts.DELIVERY_ORDER} LIMIT 50",
            (release_id, session_id),
        )
        return [agent_posts.parse(row) for row in c.fetchall()]


def _subject_posts(subject: Any, agent_id: str, session_id: str) -> list[dict[str, Any]]:
    if not isinstance(subject, str):
        return []
    if subject.startswith(agent_poster.RELEASE_ALERT_PREFIX):
        posts = _shown_release_posts(subject[len(agent_poster.RELEASE_ALERT_PREFIX):], session_id)
    elif subject.startswith(agent_posts.EVENT_ID_PREFIX):
        post = agent_posts.get(subject[len(agent_posts.EVENT_ID_PREFIX):])
        posts = [post] if post and post.get("status") == agent_posts.POSTED \
            and post.get("session_id") == session_id else []
    else:
        return []
    return [p for p in posts if p.get("agent_id") == agent_id]


def _session_here(session_id: str) -> bool:
    from app.core.api_user_scope import session_api_user_id
    from app.db import database

    session = database.get_session(session_id)
    return bool(session) and owner_agent._owned_here(session) and session_api_user_id(session) is None


def _attention(session_id: str) -> dict[str, Any]:
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT push_attention_state FROM sessions WHERE id=%s", (session_id,))
        row = c.fetchone()
    return dict(parse_jsonb(row["push_attention_state"]) or {}) if row else {}


def notice(session_id: Any, version: Any) -> dict[str, str] | None:
    """``{title, body, focus, kind}`` for this alert, or None. Blocking.

    None for anything but the active agent's conversation on this worker at
    its current, showing attention version raised by one of its posts.
    ``focus`` is the id of the post the body's text came from, whose card the
    tap scrolls to (an action's card is drawn inside its post's card).
    """
    if not valid_id(session_id) or not isinstance(version, int) or version <= 0:
        return None
    agent = owner_agent.local_active()
    if not agent or agent.get("conversation_session_id") != session_id or not _session_here(session_id):
        return None
    state = _attention(session_id)
    if state.get("version") != version or state.get("action") not in ("alert", "update"):
        return None
    open_ids = {row["id"] for row in agent_actions.list_for_agent(
        agent["id"], statuses=agent_actions.NEEDS_OWNER, limit=OPEN_LIMIT)}
    posts = [p for p in _subject_posts(state.get("subject"), agent["id"], session_id)
             if p.get("needs_reply") or _waiting(p, open_ids)]
    lead = next((p for p in posts if first_line(p.get("text")) or _actions(p, open_ids)), None)
    if lead is None:
        return None
    title = clip(agent.get("name"), TITLE_MAX) or "Your agent"
    actions = [a for p in posts for a in _actions(p, open_ids)]
    if lead.get("kind") == agent_posts.KIND_BRIEF:
        kind, body, source = KIND_BRIEF, first_line(lead.get("text")) or "Your morning brief is ready", lead
    elif actions:
        # The line names the first action, so the tap goes to the post holding it.
        kind, body = KIND_ACTION, _action_line(actions)
        source = next(p for p in posts if _actions(p, open_ids))
    else:
        kind, body, source = KIND_POST, first_line(lead.get("text")), lead
    if not valid_post_id(source.get("id")):
        return None
    others = len(posts) - 1
    if others > 0 and kind != KIND_ACTION:
        more = f" (+{others} more)"
        body = clip(body, BODY_MAX - len(more)) + more
    body = clip(body, BODY_MAX)
    if not body:
        return None  # Nothing left to show: the phone shows its fixed text.
    return {"title": title, "body": body, "focus": source["id"], "kind": kind}
