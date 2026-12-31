"""Plain-code watch source adapters. No inference occurs during polling."""

from __future__ import annotations
from typing import Any

import asyncio
import hashlib
import json
import math
import re
import unicodedata
from datetime import datetime, time, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db import database, session_event_store, watches as store
from app.db.async_database import run_sync
from app.core import watch_values as values
from app.db.base import get_db

KINDS = ("connector", "github", "session", "usage", "schedule", "google_mail")
# Exact-match filter keys; `contains` is a case-folded substring of the payload.
EXACT_FILTERS = ("event_type", "state", "number", "branch", "conclusion")
DAILY_AT = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
FILTER_TEXT_MAX = 200


def printable(text: str, *, newlines: bool = False) -> bool:
    """No control, format (bidirectional, zero-width) or line-separator characters.

    Approval text quotes these values; a right-to-left override or a hidden
    character there could make the sentence read differently from what is stored.
    """
    return not any(
        not (newlines and c in "\n\t")
        and unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co")
        for c in text
    )


def validate_filter(source: dict[str, Any], filter: dict[str, Any]) -> dict[str, Any]:
    """Types, and only the filters the source's events can ever satisfy. Pure."""
    if set(filter) - {"contains", *EXACT_FILTERS}:
        raise ValueError(
            "Unsupported filter; use contains, event_type, state, number, branch or conclusion"
        )
    kind = source.get("kind")
    if kind == "schedule" and filter:
        raise ValueError("A schedule has no events to filter; leave filter out")
    if kind == "google_mail" and filter:
        raise ValueError("A google_mail source is filtered by its query; leave filter out")
    ci = kind == "github" and source.get("resource") == "ci"
    if not ci and {"branch", "conclusion"} & set(filter):
        raise ValueError("branch and conclusion filters are only for GitHub CI watches")
    for key, value in filter.items():
        if key == "number":
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("filter number must be a whole number")
        elif (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > FILTER_TEXT_MAX
            or not printable(value)
        ):
            raise ValueError(
                f"filter {key} must be 1-{FILTER_TEXT_MAX} printable characters of text"
            )
    return filter


def daily_time(source: dict[str, Any]) -> tuple[time, ZoneInfo]:
    """The wall-clock time and zone of a ``daily_at`` schedule."""
    match = DAILY_AT.fullmatch(str(source.get("daily_at", "")))
    if not match:
        raise ValueError("daily_at must be a 24-hour time such as 07:00")
    try:
        zone = ZoneInfo(str(source.get("timezone", "")))
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("timezone must be an IANA zone such as America/New_York") from None
    return time(int(match[1]), int(match[2])), zone


def next_daily(source: dict[str, Any], after: datetime) -> datetime:
    """The first occurrence of the wall-clock time strictly after ``after``, in UTC.

    Built from the local date each time, so it stays at the same wall-clock time
    across daylight-saving changes. A time that does not exist on a spring-forward
    day fires once, an hour later; a repeated fall-back time fires once, the first time.
    """
    at_time, zone = daily_time(source)
    day = values.at(after).astimezone(zone).date()
    while True:
        # Compare in UTC: aware datetimes sharing a tzinfo compare as naive.
        candidate = datetime.combine(day, at_time, tzinfo=zone).astimezone(timezone.utc)
        if candidate > values.at(after):
            return candidate
        day += timedelta(days=1)


def next_due(watch: dict[str, Any]) -> datetime | None:
    """When a schedule watch fires next; None for event sources (polled continuously)."""
    source = watch["source"]
    if source.get("kind") != "schedule":
        return None
    if watch.get("cursor", {}).get("next_at"):
        return values.at(watch["cursor"]["next_at"])
    if source.get("daily_at"):
        return next_daily(source, values.at(source.get("starts_at") or watch["created_at"]))
    return values.at(source.get("starts_at") or watch["created_at"])


def validate(
    source: dict[str, Any], filter: dict[str, Any], *, existing: bool = False,
) -> dict[str, Any]:
    """``existing``: a move or import keeps the filter the row was created with."""
    kind = source.get("kind")
    if kind not in KINDS:
        raise ValueError("Unsupported watch source")
    if not existing:
        validate_filter(source, filter)
    if kind == "connector":
        connector = database.get_connector(source.get("connector_id"))
        if not connector:
            raise ValueError("Connector does not exist")
        from app.core.connectors.registry import get_connector_class

        cls = get_connector_class(connector["type"])
        if not cls.TRIGGERS:
            raise ValueError("Unsupported: this connector exposes no events")
        if connector["type"] not in ("gmail", "slack", "discord", "telegram"):
            raise ValueError("Unsupported: this connector exposes no replayable watch source")
        if connector["type"] != "gmail" and not str(source.get("channel_id", "")).strip():
            raise ValueError("Connector watches require an explicit channel_id")
    elif kind == "github":
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source.get("repo", "")):
            raise ValueError("GitHub repo must be owner/repo")
        if source.get("resource") not in ("issues", "pulls", "ci"):
            raise ValueError("GitHub resource must be issues, pulls or ci")
    elif kind == "session":
        if source.get("state") not in ("stuck", "waiting_on_owner", "finished"):
            raise ValueError("Session state must be stuck, waiting_on_owner or finished")
        seconds = source.get("stuck_seconds", 900)
        if not isinstance(seconds, int) or not 60 <= seconds <= 86400:
            raise ValueError("stuck_seconds must be 60-86400")
    elif kind == "usage":
        if source.get("metric") not in ("utilization", "credit_remaining"):
            raise ValueError("Usage metric must be utilization or credit_remaining")
        value = source.get("threshold")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError("Threshold must be a finite positive number")
        if source.get("metric") == "credit_remaining" and not source.get("provider_id"):
            raise ValueError("Credit threshold requires provider_id")
    elif kind == "google_mail":
        from app.core.google_workspace import mail_source

        mail_source.validate(source)
    elif kind == "schedule":
        if "daily_at" in source:
            if "interval_seconds" in source:
                raise ValueError("A schedule takes either interval_seconds or daily_at, not both")
            daily_time(source)
        else:
            interval = source.get("interval_seconds")
            if (
                isinstance(interval, bool)
                or not isinstance(interval, int)
                or not 60 <= interval <= 31536000
            ):
                raise ValueError("Schedule interval_seconds must be 60-31536000")
        if source.get("starts_at"):
            values.at(source["starts_at"])
    return source


def matches(filter: dict[str, Any], payload: dict[str, Any]) -> bool:
    for key in EXACT_FILTERS:
        if key in filter and payload.get(key) != filter[key]:
            return False
    return str(filter.get("contains", "")).casefold() in values.encode(payload).casefold()


def connector_allowed(
    watch: dict[str, Any], *, allow_stopped: bool = False,
) -> dict[str, Any]:
    from app.core.owner_services import assistant_id
    from app.db.owner_state import connector_grant_available

    source = watch["source"]
    connector = database.get_connector(source["connector_id"])
    with get_db() as conn:
        allowed = (
            connector
            and (connector.get("is_active") or allow_stopped)
            and connector.get("runner_id") == watch["worker_id"]
            and watch["worker_id"] == assistant_id()
            and connector_grant_available(conn, connector, watch["agent_id"])
        )
    if not allowed:
        raise PermissionError("Connector grant was revoked or is not owned on this worker")
    return connector


async def gh_api(endpoint: str) -> Any:
    # No shell, no model, no source-supplied executable/flags, and no credentials in logs.
    from fluid.tools.child_env import scrub_child_env
    from app.core.platform import get_gh_executable

    executable = get_gh_executable()
    if not executable:
        raise ValueError(
            "GitHub watches require the GitHub CLI; install or reconnect GitHub on this worker"
        )
    process = await asyncio.create_subprocess_exec(
        executable,
        "api",
        endpoint,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=scrub_child_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise ValueError("GitHub API request failed; check gh authentication and repository access")
    return json.loads(stdout)


async def github_poll(
    watch: dict[str, Any],
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    source, cursor = watch["source"], watch["cursor"]
    resource = source["resource"]
    # Issues endpoint includes PRs and supports updated-since. Filter the kind
    # locally. CI uses created>= plus overlapping updated snapshots.
    endpoint = f"repos/{source['repo']}/" + ("actions/runs" if resource == "ci" else "issues")
    since = values.at(cursor.get("since", watch["created_at"])).isoformat()
    page = int(cursor.get("page", 1))
    query = {"per_page": 100, "page": page}
    if resource != "ci":
        query.update(state="all", sort="updated", direction="asc", since=str(since))
    else:
        query["created"] = ">=" + str(since)
    response = await gh_api(endpoint + "?" + urlencode(query))
    rows = response.get("workflow_runs", []) if resource == "ci" else response
    events = []
    for row in rows:
        if resource == "pulls" and not row.get("pull_request"):
            continue
        if resource == "issues" and row.get("pull_request"):
            continue
        stamp = row.get("updated_at", row.get("created_at", ""))
        key = f"{row['id']}:{stamp}:{row.get('status','')}:{row.get('conclusion','')}"
        events.append(
            (
                key,
                dict(
                    event_type="github_" + resource,
                    id=row["id"],
                    number=row.get("number"),
                    title=row.get("title", row.get("name", "")),
                    state=row.get("state", row.get("status")),
                    conclusion=row.get("conclusion"),
                    branch=row.get("head_branch"),
                    url=row.get("html_url"),
                    updated_at=stamp,
                ),
            )
        )
    # Keep the scan lower bound stable through all pages. Never jump to now:
    # CI can change an older run; retain the creation bound until it is terminal.
    if len(rows) == 100:
        return events, {
            "since": str(since),
            "page": page + 1,
            "high": cursor.get("high", str(values.now())),
        }
    if resource == "ci":
        return events, {"since": str(since)}
    high = cursor.get("high", str(values.now()))
    return events, {"since": (values.at(high) - timedelta(seconds=60)).isoformat()}


def own_delivery(turn: dict | None, watch_id: str) -> bool:
    if not turn or turn.get("source") != "watch":
        return False
    payload = turn.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    meta = payload.get("_assistant_proactive")
    return isinstance(meta, dict) and meta.get("watch_id") == watch_id


def session_poll(watch: dict[str, Any]) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    source = watch["source"]
    cursor = dict(watch["cursor"])
    with get_db() as conn:
        c = conn.cursor()
        c.execute(
            "SELECT id, title, updated_at FROM sessions WHERE api_user_id IS NULL AND parent_session_id IS NULL AND"
            " instance_id=%s",
            (watch["worker_id"],),
        )
        rows = [dict(r) for r in c.fetchall()]
        events = {}
        for session in rows:
            sid, state = session["id"], source["state"]
            if source.get("session_id") and sid != source["session_id"]:
                continue

            def add(identity: str | None) -> None:
                key = f"{sid}:{identity}:{state}"
                events[key] = dict(
                    event_type="session_state",
                    state=state,
                    session_id=sid,
                    title=session.get("title"),
                )

            # Replay durable transitions, even if the chat has already moved
            # on to another turn while this worker was down.
            try:
                missed = session_event_store.read(
                    c, sid, ("id", "seq", "turn_id", "event_type", "payload"), after=int(cursor.get(sid, 0)),
                    types=("turn.completed", "turn.aborted", "interaction.requested"), limit=100,
                    match=session_event_store.written_since(watch["created_at"]), packed_since=watch["created_at"],
                )
            except session_event_store.DamagedBlockError as exc:
                session_event_store.leave_out(sid, "Watching chats", exc)
                missed = []
            for event in missed:
                cursor[sid] = event["seq"]
                payload = event["payload"]
                if state == "finished" and event["event_type"] in (
                    "turn.completed",
                    "turn.aborted",
                ):
                    c.execute(
                        "SELECT source,payload FROM turns WHERE id=%s AND session_id=%s",
                        (event["turn_id"], sid),
                    )
                    completed = c.fetchone()
                    if not own_delivery(dict(completed) if completed else None, watch["id"]):
                        add(event["turn_id"])
                elif state == "waiting_on_owner" and event["event_type"] == "interaction.requested":
                    add(payload.get("interaction_id", event["id"]))
            # A progress note moved to the held store (#960) is not a turn the
            # session finished; a parked session holding one is still parked.
            c.execute(
                "SELECT * FROM turns WHERE session_id=%s "
                "AND NOT (state='aborted' AND COALESCE(stop_reason, '')='held_progress') "
                "ORDER BY position DESC LIMIT 1",
                (sid,),
            )
            turn = c.fetchone()
            if not turn:
                continue
            c.execute(
                "SELECT id FROM pending_interactions WHERE session_id=%s AND state='pending'",
                (sid,),
            )
            waiting = c.fetchall()
            if state == "waiting_on_owner":
                for interaction in waiting:
                    add(interaction["id"])
            elif (
                state == "finished"
                and turn["state"] in ("completed", "aborted")
                and not own_delivery(dict(turn), watch["id"])
            ):
                add(turn["id"])
            elif (
                state == "stuck"
                and turn["state"] in ("running", "draining", "interrupting")
                and values.at(session["updated_at"])
                < values.now() - timedelta(seconds=source.get("stuck_seconds", 900))
            ):
                add(turn["id"])
    return list(events.items()), cursor


async def usage_poll(
    watch: dict[str, Any],
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    from app.api.usage import get_cached_usage_payload

    snapshot = await get_cached_usage_payload()
    source = watch["source"]
    rows = [snapshot]
    if source.get("provider_id"):
        rows = [
            r
            for r in snapshot.get("providers") or []
            if r["provider_id"] == source["provider_id"] and r.get("status") == "fresh"
        ]
    values = []
    for row in rows:
        if source["metric"] == "utilization":
            values.extend(
                float(w["utilization"])
                for w in row.get("windows", [])
                if not source.get("window") or w["type"] == source["window"]
            )
        else:
            credits = row.get("credits") or {}
            value = credits.get(source.get("credit_field", "balance_remaining"))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(value)
    if not values:
        return [], watch["cursor"]  # Unknown/stale is not a threshold crossing.
    value = max(values) if source["metric"] == "utilization" else min(values)
    hit = (
        value >= source["threshold"]
        if source["metric"] == "utilization"
        else value <= source["threshold"]
    )
    cursor = dict(watch["cursor"])
    generation = int(cursor.get("generation", 0))
    events = []
    if hit and not cursor.get("hit"):
        generation += 1
        events = [
            (
                str(generation),
                dict(
                    event_type="usage_threshold",
                    metric=source["metric"],
                    value=value,
                    threshold=source["threshold"],
                ),
            )
        ]
    return events, dict(hit=hit, generation=generation)


async def poll(watch: dict[str, Any]) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    source, cursor = watch["source"], watch["cursor"]
    kind = source["kind"]
    if kind == "connector":
        connector = await run_sync(connector_allowed, watch)
        from app.core.connectors.manager import connector_manager

        instance = await connector_manager.get_running_connector(connector["id"])
        if instance is None:
            raise ValueError("Connector is offline")
        from app.core.watch_connector_sources import poll as connector_poll

        return await connector_poll(connector["type"], instance, source, cursor)
    if kind == "github":
        return await github_poll(watch)
    if kind == "session":
        return await run_sync(session_poll, watch)
    if kind == "usage":
        return await usage_poll(watch)
    if kind == "google_mail":
        from app.core.google_workspace import mail_source

        return await mail_source.poll(watch)
    if source.get("daily_at"):
        # Fire once for the latest missed occurrence; a worker that was down for
        # three days does not catch up with three morning runs.
        due = next_due(watch)
        if due > values.now():
            return [], dict(next_at=due.isoformat())
        while (following := next_daily(source, due)) <= values.now():
            due = following
        event = dict(event_type="schedule", scheduled_at=due.isoformat())
        return [(due.isoformat(), event)], dict(next_at=following.isoformat())
    # An interval fires once for its latest missed slot too, however many were
    # missed (a worker that was off, or held by the owner's spending limit):
    # the slots in between are not separate work. The next tick stays on the
    # schedule's own grid.
    due = values.at(cursor.get("next_at") or source.get("starts_at") or watch["created_at"])
    stamp = values.now()
    if due > stamp:
        return [], dict(next_at=due.isoformat())
    step = int(source["interval_seconds"])
    due += timedelta(seconds=step * int((stamp - due).total_seconds() // step))
    event = {"event_type": "schedule", "scheduled_at": due.isoformat()}
    return [(due.isoformat(), event)], {"next_at": (due + timedelta(seconds=step)).isoformat()}


def record_connector(connector_id: str, event_type: str, payload: dict[str, Any]) -> None:
    from app.core.owner_services import assistant_id

    connector = database.get_connector(connector_id)
    if not connector:
        return
    # Gmail connector startup emits old unread messages, so callbacks only wake
    # the replayable history poll. Never admit those pre-opt-in messages.
    if connector["type"] in ("gmail", "slack", "discord"):
        return
    from app.core.connectors.registry import get_connector_class

    if event_type not in {t.id for t in get_connector_class(connector["type"]).TRIGGERS}:
        return
    external_id = payload.get("message_id") or payload.get("event_id") or payload.get("id")
    key = (
        event_type
        + ":"
        + str(external_id or hashlib.sha256(values.encode(payload).encode()).hexdigest())
    )
    if connector["type"] == "telegram":
        store.record_connector_event(connector_id, key, dict(payload, event_type=event_type))
        return
    event = dict(payload, event_type=event_type)
    # Limit untrusted input without breaking a JSON envelope.
    if len(values.encode(event)) > 16000:
        event = dict(event_type=event_type, data=values.encode(payload)[:12000], truncated=True)
    for watch in store.list_watches(worker_id=assistant_id()):
        if watch["status"] != "active" or watch["source"] != dict(
            kind="connector", connector_id=connector_id
        ):
            continue
        connector_allowed(watch)
        if matches(watch["filter"], event):
            store.append_events(watch, [(key, event)])
