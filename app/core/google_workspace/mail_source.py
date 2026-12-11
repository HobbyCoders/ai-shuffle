"""The ``google_mail`` watch source: new Gmail threads through Google's own servers.

    {"kind": "google_mail", "query": "in:inbox"}

Polled by the watch manager like every other source, with no model: one
``search_threads`` call per page through Google's ``/mcp/v1self`` endpoint,
bounded by time (``after:<epoch seconds>``, which Gmail's search accepts per
its filtering guide, :data:`OVERLAP_SECONDS` before the last poll so mail
Google indexes late is not missed).

What a poll stores is ids and counts only, never a subject, a sender or a
body: one batched event per poll, ``{event_type, thread_ids, withheld_count}``
with at most :data:`BATCH_LIMIT` thread ids. The run that event wakes reads
the threads itself with the duty's own tools.

The cursor (``watches.cursor``) holds the time bound (``since``), when the
next poll may run (``poll_after``), the recent threads it already reported
(``seen``: thread id -> ``[marker, first seen]``, where the marker is the
thread's newest message id, so a new message in a known thread wakes the
duty again), when it last reported withheld mail (``withheld_at``) and,
while a search spans more polls than one, where it stands (``scan``: the
query's time bound, the page token to read next and when the scan began).

A search that matches more than one poll can take (more than
:data:`BATCH_LIMIT` new threads, or more than :data:`MAX_PAGES` pages) goes
on where the last poll stopped: the page token is kept in the cursor, which
the watch manager stores in the same transaction as that poll's event, so a
poll that stops half way records nothing and the next one reads the same
pages again. When the last page is read, the time bound moves to when the
scan began; mail that arrived meanwhile is newer than that and comes in the
next scan. Gmail lists newest first, so a thread arriving mid-scan can only
push older ones down a page (read twice, reported once), never skip one.

Withheld mail is never reported as no mail. A poll that finds only withheld
threads still makes an event (``thread_ids`` empty, ``withheld_count`` > 0)
so the agent can say so, but at most once in :data:`WITHHELD_EVERY` seconds:
the same withheld threads come back on every poll and must not wake a run
each time.

A thread whose newest message the owner sent (Gmail label ``SENT`` or
``DRAFT``, when Google's result carries labels) is recorded but does not wake
the duty: the app's own send of an approved reply would otherwise start a run
about that reply.
"""
from __future__ import annotations

import hashlib
import time
from typing import Any

from app.core.watch_sources import printable

KIND = "google_mail"
DEFAULT_QUERY = "in:inbox"
QUERY_MAX = 500
#: Seconds the time bound reaches back before the last poll.
OVERLAP_SECONDS = 120
#: Seconds between two polls of one duty (the watch loop itself runs every 15 s).
POLL_SECONDS = 90
#: Thread ids one event carries; the rest wait for the next poll.
BATCH_LIMIT = 20
#: An event with only withheld mail is made at most this often.
WITHHELD_EVERY = 86400
PAGE_SIZE = 50
MAX_PAGES = 4
#: A safety cap on the reported threads the cursor remembers. A thread is
#: forgotten only by age (see :func:`poll`), never to make room: a poll that
#: would pass the cap reports nothing and records nothing, and says so.
SEEN_MAX = 5000
#: Labels of a message the owner wrote.
OWN_LABELS = frozenset({"SENT", "DRAFT"})


def validate(source: dict[str, Any]) -> dict[str, Any]:
    """``{"kind", "query"?}``; ``query`` is Gmail search syntax, ``in:inbox`` by default. Pure."""
    if set(source) - {"kind", "query"}:
        raise ValueError("A google_mail source takes only query")
    query = source.get("query", DEFAULT_QUERY)
    if (not isinstance(query, str) or not query.strip() or len(query) > QUERY_MAX
            or "\n" in query or not printable(query)):
        raise ValueError(f"google_mail query must be 1-{QUERY_MAX} printable characters of Gmail search")
    source["query"] = query.strip()
    return source


def _epoch(value: Any) -> float:
    from app.core import watch_values

    return watch_values.at(value).timestamp()


def _marker(thread: dict[str, Any]) -> tuple[str, bool]:
    """``(marker, own)``: the newest message's id (or the message count), and
    whether the owner wrote that message."""
    messages = [m for m in thread.get("messages") or [] if isinstance(m, dict)]
    if messages:
        newest = messages[-1]
        labels = newest.get("labelIds") if isinstance(newest.get("labelIds"), list) else []
        return str(newest.get("id") or len(messages))[:256], bool(OWN_LABELS & set(labels))
    return str(thread.get("messageCount") or "")[:32], False


async def _page(query: str, token: str | None) -> tuple[list[dict[str, Any]], int, str | None]:
    """One page of threads, how many Google withheld on it, and the next page's token."""
    from app.core import google_workspace as gw

    args: dict[str, Any] = {"query": query, "pageSize": PAGE_SIZE, "view": "THREAD_VIEW_MINIMAL"}
    if token:
        args["pageToken"] = token
    try:
        page = await gw.call("gmail", "search_threads", args)
    except gw.GoogleWithheld as exc:
        return [], exc.count, None  # Nothing readable and no token: the scan ends here.
    count, _reasons = gw.withheld(page)
    threads = [t for t in page.get("threads") or [] if isinstance(t, dict) and t.get("id")]
    following = page.get("nextPageToken")
    return threads, count, following if isinstance(following, str) and following else None


async def poll(watch: dict[str, Any], now: float | None = None) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    """``(events, cursor)`` for one poll of a ``google_mail`` watch."""
    from app.core.google_workspace import GoogleError, GoogleToolError

    now = time.time() if now is None else now
    cursor = dict(watch.get("cursor") or {})
    if float(cursor.get("poll_after") or 0) > now:
        return [], watch.get("cursor") or {}
    since = float(cursor.get("since") or _epoch(watch["created_at"]))
    scan = cursor.get("scan") if isinstance(cursor.get("scan"), dict) else None
    if scan is None:
        scan = {"after": int(since - OVERLAP_SECONDS), "token": None, "began": now}
    query = f"({watch['source'].get('query') or DEFAULT_QUERY}) after:{int(scan['after'])}"
    # Forgotten only once no search can return it again: a thread recorded at
    # T has its newest message from T or before, and every later search is
    # bounded at or after this one's ``after:`` (``since`` only moves on). One
    # more overlap of slack covers a clock that differs from Google's.
    floor = int(scan["after"]) - OVERLAP_SECONDS
    seen = {tid: entry for tid, entry in (cursor.get("seen") or {}).items()
            if isinstance(entry, list) and len(entry) == 2 and float(entry[1]) >= floor}
    fresh: list[tuple[str, str]] = []
    withheld = 0
    token = scan.get("token") if isinstance(scan.get("token"), str) else None
    resume: str | None = token
    done = False
    for _ in range(MAX_PAGES):
        try:
            threads, count, following = await _page(query, token)
        except GoogleToolError:
            if token is None or token != scan.get("token"):
                raise ValueError("Google could not search this mailbox just now.") from None
            # A kept page token Google no longer takes: start the scan again from
            # its bound (what was reported stays in ``seen``) instead of failing forever.
            cursor.pop("scan", None)
            return [], {**cursor, "poll_after": now + POLL_SECONDS}
        except GoogleError as exc:
            # Fixed wording (never Google's text): the watch panel shows it.
            raise ValueError(str(exc)) from None
        withheld += count
        for thread in threads:
            tid = str(thread["id"])[:256]
            marker, own = _marker(thread)
            if tid in seen and seen[tid][0] == marker:
                continue
            if own:
                seen[tid] = [marker, now]  # The owner's own message: noted, never a wake.
                continue
            if (tid, marker) not in fresh:
                fresh.append((tid, marker))
        if len(fresh) > BATCH_LIMIT:
            resume = token  # This page still holds unreported threads: read it again.
            break
        resume, token = following, following
        if following is None:
            done = True
            break
        if len(fresh) == BATCH_LIMIT:
            break
    batch = fresh[:BATCH_LIMIT]
    for tid, marker in batch:
        seen[tid] = [marker, now]
    if len(seen) > SEEN_MAX:
        # Forgetting one could report it twice: stop instead, with nothing recorded.
        raise ValueError(f"More than {SEEN_MAX} Gmail threads matched this duty since its last full "
                         "check. To narrow its query, replace the duty with a narrower one; threads "
                         "from before the new duty starts will not be reported.")
    events: list[tuple[str, dict[str, Any]]] = []
    withheld_at = float(cursor.get("withheld_at") or 0)
    if batch:
        digest = hashlib.sha256("\n".join(f"{t}:{m}" for t, m in sorted(batch)).encode()).hexdigest()[:32]
        events.append((f"threads:{digest}", {"event_type": KIND, "thread_ids": [t for t, _ in batch],
                                              "withheld_count": withheld}))
        if withheld:
            withheld_at = now  # The agent hears about it in this run.
    elif withheld and now - withheld_at >= WITHHELD_EVERY:
        events.append((f"withheld:{int(now)}", {"event_type": KIND, "thread_ids": [],
                                                 "withheld_count": withheld}))
        withheld_at = now
    state: dict[str, Any] = {
        # The bound moves only when the scan has read its last page; until then
        # the next poll goes on from ``scan``.
        "since": float(scan["began"]) if done else since,
        "poll_after": now + POLL_SECONDS,
        "seen": seen,
        "withheld_at": withheld_at,
    }
    if not done:
        state["scan"] = {"after": int(scan["after"]), "token": resume, "began": float(scan["began"])}
    return events, state
