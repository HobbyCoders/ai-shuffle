"""Which chats' display logs a maintenance pass packs, in which order, how long.

``app.db.session_event_store`` owns the tables and every statement on them. A
pass goes round the idle chats by id, starting where the last one was cut off,
so chats late in the order get their turn. A chat it is done with is left out
until something in it changes, so a pass with nothing to do reads two small
tables and ``sessions``, never the events or their sync versions.
"""
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional, Union

from app.db import retention, session_event_store as store
from app.db.event_blocks import Pace, log_packed, nothing_packed

logger = logging.getLogger(__name__)

IDLE_DAYS = 7
#: The last chat the previous pass finished, while it had not come round. Local
#: to this worker, like the gate's record (``migration:`` in app/network/policy.py).
POSITION = "migration:session_event_packing_position"
_CHATS = 200


def _position(cur: Any) -> str:
    cur.execute("SELECT value FROM system_settings WHERE key = %s", (POSITION,))
    row = cur.fetchone()
    return row["value"] if row else ""


def _keep_position(position: str, before: str) -> None:
    from app.db.database import _set_marker

    if position != before:
        with retention.get_db() as conn:
            _set_marker(conn.cursor(), POSITION, position)


def run_pass(*, stop=None) -> Union[dict[str, int], str]:
    """Pack for at most ``Pace.PASS_SECONDS``. The pass's counts, or why it did
    not begin."""
    pace = Pace(stop)
    with retention.get_db() as conn:
        cur = conn.cursor()
        retention.set_timeout(cur)
        if not store.gate.open(cur):
            return store.gate.describe(cur)
        if not store.ready_to_pack(cur):
            return "not ready: the protection of packed ranges is not installed"
        start = _position(cur)
    packed = nothing_packed()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=IDLE_DAYS)).isoformat()
    done = start
    # From the start position to the end, then from the beginning up to it.
    came_round = _walk(cutoff, start, None, pace, packed)
    if came_round is None and start:
        done = ""
        came_round = _walk(cutoff, "", start, pace, packed)
    _keep_position("" if came_round is None else (came_round or done), start)
    log_packed("session_events", packed)
    return packed


def _walk(cutoff: str, after: str, through: Optional[str], pace: Pace, packed: dict[str, int]) -> Optional[str]:
    """None when every chat in the range had its turn, else the last that did
    ("" for none)."""
    done = ""
    position: Optional[str] = after
    while position is not None:
        if pace.over():
            return done
        with retention.get_db() as conn:
            cur = conn.cursor()
            retention.set_timeout(cur)
            chats, position = store.unfinished(cur, cutoff, position, through, _CHATS)
        for session_id in chats:
            if not store.pack_chat(session_id, cutoff, pace, packed):
                return done
            done = session_id
    return None
