"""Durable, conservative generation reservations against the existing daily cap.

Reservations survive process crashes and unknown provider outcomes. They remain
charged until the day rolls over; generation errors must not authorize retries
that could spend the same budget twice. Only a request that never left gives its
reservation back (:func:`release`). Networked callers reserve on the founder.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json

from app.db.base import get_db
from fluid.tools.mcp.bundled_server import client_gone

PREFIX = "network_generation_spend:"


class NotSent(asyncio.CancelledError):
    """The call ended before its paid request left: nothing was bought."""


def ensure_wanted():
    """The last look before a paid request leaves. Every step before it can take
    long enough for "Send now" or Stop to end the call that wanted it."""
    if client_gone():
        raise NotSent


def reserved(cursor, day):
    cursor.execute("SELECT value FROM system_settings WHERE key=%s", (PREFIX + day,))
    row = cursor.fetchone()
    return Decimal(json.loads(row["value"])["reserved"]) if row else Decimal(0)


def reserve(amount):
    return _record(amount, enforce_limit=True)


def record_overrun(amount):
    """Record already-incurred cost above a reservation, even beyond the cap.

    Admission must still use reserve(); this never authorizes a submission.
    """
    return _record(amount, enforce_limit=False)


def release(amount, since):
    """Give back what a request that was never sent reserved at ``since`` (epoch)."""
    from app.core import spending_limits

    amount = _amount(amount)
    key = PREFIX + spending_limits.day_window(datetime.fromtimestamp(since, timezone.utc))[0]
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM system_settings WHERE key=%s FOR UPDATE", (key,))
        row = cursor.fetchone()
        if row:
            left = max(Decimal(0), Decimal(json.loads(row["value"])["reserved"]) - amount)
            cursor.execute("UPDATE system_settings SET value=%s WHERE key=%s", (json.dumps({"reserved": str(left)}), key))


def refusal(estimate=None):
    """What to tell the agent when ``reserve`` refused a run. ``estimate`` is
    its price in USD, None when the total is not known in advance."""
    from zoneinfo import ZoneInfo

    from app.core import spending_limits
    from app.core.generation_resolver import money_text

    state = spending_limits.status()
    reset = datetime.fromisoformat(state["resets_at"]).astimezone(ZoneInfo(state["timezone"]))
    cost = "'s total is not known in advance" if estimate is None else f" is estimated at ${money_text(estimate)}"
    return (f"Not started: the daily spending cap was reached. This run{cost}, and ${state['spent_today_usd']:,.2f} of today's "
            f"${state['daily_spend_limit_usd']:,.2f} limit is already spent or reserved. Nothing was submitted or charged. "
            f"Tell the user they can wait for the reset at {reset:%Y-%m-%d %H:%M} ({state['timezone']}), or change "
            "Limit per day in Settings > Usage > Spending. Do not call again before then unless they say the limit was changed.")


def _amount(amount):
    try:
        amount = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid generation reservation.") from None
    if not amount.is_finite() or amount < 0:
        raise ValueError("Invalid generation reservation.")
    return amount


def _record(amount, *, enforce_limit):
    from app.core import spending_limits

    amount = _amount(amount)
    day = spending_limits.day_window()[0]
    key = PREFIX + day
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO system_settings (key,value) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                       (key, '{"reserved":"0"}'))
        cursor.execute("SELECT value FROM system_settings WHERE key=%s FOR UPDATE", (key,))
        current = Decimal(json.loads(cursor.fetchone()["value"])["reserved"])
        # The locked row serializes generation admission; status sees committed
        # reservations through its own connection and includes ordinary AI usage.
        state = spending_limits.status()
        spent = Decimal(str(spending_limits._measure()["spent"]))
        if enforce_limit and state["spend_limit_enabled"] and spent + amount > Decimal(str(state["daily_spend_limit_usd"])):
            return False
        cursor.execute("UPDATE system_settings SET value=%s WHERE key=%s",
                       (json.dumps({"reserved": str(current + amount)}), key))
    return True
