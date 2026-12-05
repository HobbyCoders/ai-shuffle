"""Per-provider usage-snapshot database operations.

Non-Claude provider paths (ChatGPT/Codex routed through the loopback translator
gateway, OpenRouter on the direct base-URL path) surface plan-usage/limit data
that does not fit the per-account, per-install ``usage_snapshots`` model. Each
enabled provider instead persists a single row here, keyed by ``provider_id``,
and the usage endpoint serves every provider's snapshot as a ``providers[]``
array (readers land in later chunks).

``windows``/``credits``/``raw`` are stored as JSON blobs (JSONB in Postgres,
TEXT via the test shim); reads parse them defensively — accepting a str or an
already-decoded value — mirroring ``app.db.usage_snapshots._parse_windows``.
``raw`` only ever holds allowlisted header names/values or a whitelisted subset
of a key-endpoint JSON — never an ``auth_token`` or Bearer value (enforced by
the normalizers that call this module).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.db.base import get_db, rows_to_list

logger = logging.getLogger(__name__)

# Recover after a wall-clock correction without relaxing normal write ordering.
MAX_FUTURE_SKEW_MS = 5 * 60 * 1000


def delete_shared_observations(conn, provider_id: str, *, source_id: str | None = None) -> None:
    """Remove obsolete readings atomically; publish their tombstones after commit."""
    from app.db.base import after_commit

    cursor = conn.cursor()
    prefix = "provider_observation:"
    cursor.execute("SELECT key FROM system_settings WHERE key LIKE %s", (prefix + "%",))
    keys = []
    for row in cursor.fetchall():
        source, _, provider = row["key"][len(prefix):].partition(":")
        if provider == provider_id and (source_id is None or source == source_id):
            keys.append(row["key"])
    for key in keys:
        cursor.execute("DELETE FROM system_settings WHERE key = %s", (key,))
    if keys:
        def publish():
            from app.db.settings import invalidate_system_setting_memo
            from app.network import engine
            for key in keys:
                invalidate_system_setting_memo(key)
                engine.record_after_commit("system_settings", key)
        after_commit(conn, publish)


def _parse_json_list(raw: Any) -> List[Dict[str, Any]]:
    """Parse a JSON list field, handling both str and list (JSONB)."""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []
    return raw if isinstance(raw, list) else []


def _parse_json_dict(raw: Any) -> Optional[Dict[str, Any]]:
    """Parse a nullable JSON dict field, handling str, dict (JSONB) and None."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return raw if isinstance(raw, dict) else None


def upsert_provider_usage_snapshot(
    provider_id: str,
    provider_type: str,
    plan_type: Optional[str],
    windows: List[Dict[str, Any]],
    credits: Optional[Dict[str, Any]],
    raw: Optional[Dict[str, Any]],
    fetched_at: Optional[int],
    expected_credential_generation: Optional[str] = None,
    expected_provider_revision: Optional[tuple[str, str]] = None,
) -> bool:
    """Insert or replace a snapshot, rejecting observations of an old binding."""
    windows = _guard_reset_windows(provider_id, windows or [])
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cursor = conn.cursor()
        if expected_provider_revision is not None:
            provider_id_guard, revision = expected_provider_revision
            cursor.execute("SELECT revision, enabled FROM model_providers WHERE id = %s FOR UPDATE",
                           (provider_id_guard,))
            current_provider = cursor.fetchone() or {}
            if current_provider.get("revision") != revision or not current_provider.get("enabled"):
                return False
        if provider_type in {"fal", "openrouter_account"}:
            if not _lock_usage_generation(cursor, provider_id, provider_type, expected_credential_generation):
                return False
            raw = {**(raw or {}), "credential_generation": expected_credential_generation}
        cursor.execute(
            """
            INSERT INTO provider_usage_snapshots
                (provider_id, provider_type, plan_type, windows, credits, raw,
                 fetched_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(provider_id) DO UPDATE SET
                provider_type = EXCLUDED.provider_type,
                plan_type = EXCLUDED.plan_type,
                windows = EXCLUDED.windows,
                credits = COALESCE(EXCLUDED.credits, provider_usage_snapshots.credits),
                raw = EXCLUDED.raw,
                fetched_at = EXCLUDED.fetched_at,
                updated_at = EXCLUDED.updated_at
            WHERE provider_usage_snapshots.provider_type <> EXCLUDED.provider_type
               OR provider_usage_snapshots.fetched_at IS NULL
               OR provider_usage_snapshots.fetched_at > %s
               OR (EXCLUDED.fetched_at IS NOT NULL
                   AND EXCLUDED.fetched_at >= provider_usage_snapshots.fetched_at)
            """,
            (
                provider_id,
                provider_type,
                plan_type,
                json.dumps(windows or []),
                json.dumps(credits) if credits is not None else None,
                json.dumps(raw) if raw is not None else None,
                fetched_at,
                now,
                int(datetime.now(timezone.utc).timestamp() * 1000) + MAX_FUTURE_SKEW_MS,
            ),
        )
        return cursor.rowcount > 0


def record_provider_usage_failure(
    provider_id: str, provider_type: str, error_kind: str,
    expected_credential_generation: Optional[str] = None,
    denied_fingerprint: str | None = None,
    expected_provider_revision: Optional[tuple[str, str]] = None,
) -> bool:
    """Record a failed observation, keeping the last successful reading.

    Returns whether it was written (False when a guard dropped it).

    ``denied_fingerprint`` (a digest, never a credential) marks the capability
    as refused for that credential revision so pollers skip re-probing it.
    ``expected_provider_revision`` drops a failure that outlived the row's key
    (replaced, disabled or deleted while the request was in flight).
    """
    if error_kind not in {
        "billing_access_denied", "missing_credentials", "timeout", "unavailable", "unsupported",
    }:
        error_kind = "unavailable"
    now = datetime.now(timezone.utc)
    with get_db() as conn:
        cursor = conn.cursor()
        if expected_provider_revision is not None:
            guard_id, revision = expected_provider_revision
            cursor.execute("SELECT revision, enabled FROM model_providers WHERE id = %s FOR UPDATE", (guard_id,))
            current_provider = cursor.fetchone() or {}
            if current_provider.get("revision") != revision or not current_provider.get("enabled"):
                return False
        if provider_type in {"fal", "openrouter_account"} and not _lock_usage_generation(cursor, provider_id, provider_type, expected_credential_generation):
            return False
        cursor.execute(
            "SELECT raw, credits, fetched_at FROM provider_usage_snapshots WHERE provider_id = %s",
            (provider_id,),
        )
        rows = rows_to_list(cursor.fetchall())
        previous = rows[0] if rows else {}
        previous_raw = _parse_json_dict(previous.get("raw")) or {}
        if provider_type in {"fal", "openrouter_account"} and previous_raw.get("credential_generation") != expected_credential_generation:
            cursor.execute("DELETE FROM provider_usage_snapshots WHERE provider_id = %s", (provider_id,))
            previous = {}
            previous_raw = {}
        raw = json.dumps({
            **({"credential_generation": expected_credential_generation} if provider_type in {"fal", "openrouter_account"} else {}),
            "usage_error": error_kind,
            "usage_attempted_at": int(now.timestamp() * 1000),
            **({"denied_fingerprint": denied_fingerprint} if denied_fingerprint else {}),
        })
        cursor.execute(
            """
            INSERT INTO provider_usage_snapshots
                (provider_id, provider_type, windows, raw, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT(provider_id) DO UPDATE SET
                raw = EXCLUDED.raw,
                updated_at = EXCLUDED.updated_at
            """,
            (provider_id, provider_type, "[]", raw, now.isoformat()),
        )
    return True


def _lock_usage_generation(cursor, provider_id, provider_type, expected: Optional[str]) -> bool:
    setting = "fal_api_key"
    if provider_type == "openrouter_account":
        from app.core.openrouter_usage import SETTING_PREFIX, SNAPSHOT_PREFIX, supported

        if not provider_id.startswith(SNAPSHOT_PREFIX):
            return False
        parent_id = provider_id.removeprefix(SNAPSHOT_PREFIX)
        cursor.execute("SELECT * FROM model_providers WHERE id = %s FOR UPDATE", (parent_id,))
        parent = cursor.fetchone()
        if not parent or not supported(parent) or not parent.get("enabled", True):
            return False
        setting = SETTING_PREFIX + parent_id
        if expected and expected.startswith("model:"):
            from app.core.openrouter_usage import model_key_generation

            # The model row remains locked through this observation's commit.
            # Also lock the legacy setting if present, so adding it cannot race.
            cursor.execute("SELECT revision FROM system_settings WHERE key = %s FOR UPDATE", (setting,))
            return cursor.fetchone() is None and model_key_generation(parent) == expected
    # Lock the credential row until the usage write commits. Credential writes
    # and deletion take this same lock before invalidating the cached balance.
    cursor.execute("SELECT revision FROM system_settings WHERE key = %s FOR UPDATE", (setting,))
    row = cursor.fetchone()
    if provider_type == "fal" and row is None and expected:
        # No stored key: the poller read FAL_KEY/FAL_API_KEY from the environment.
        from app.core.provider_usage import fal_env_key_generation

        return expected == fal_env_key_generation()
    return bool(expected and row and row["revision"] == expected)


#: How long after a banked reset a reading may still carry the window it
#: refilled: a response already in flight, or the provider repeating the old
#: window for a moment. Long enough to cover a poll interval.
RESET_GUARD_SECONDS = 15 * 60
#: Reset times derived from reset-after headers drift by request latency.
_RESET_MATCH_SECONDS = 120
_reset_guards: Dict[str, tuple[float, List[tuple[Any, Optional[float]]]]] = {}
_reset_guards_lock = threading.Lock()


def _exhausted(window: Any) -> bool:
    return (isinstance(window, dict) and isinstance(window.get("utilization"), (int, float))
            and not isinstance(window.get("utilization"), bool) and window["utilization"] >= 100)


def _epoch_seconds(value: Any) -> Optional[float]:
    """``resets_at`` as epoch seconds (accepts epoch s/ms numbers or strings, or ISO)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return number / 1000 if number > 1e12 else number


def _refilled(window: Dict[str, Any]) -> Dict[str, Any]:
    # The new window's reset time is unknown until the provider reports it.
    return {**window, "utilization": 0, "resets_at": None}


def _guard_reset_windows(provider_id: str, windows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Answer a reading that still carries a just-reset window with the refill."""
    with _reset_guards_lock:
        guard = _reset_guards.get(provider_id)
        if guard and guard[0] <= time.monotonic():
            _reset_guards.pop(provider_id, None)
            guard = None
    if not guard:
        return windows

    def was_reset(window: Dict[str, Any]) -> bool:
        resets_at = _epoch_seconds(window.get("resets_at"))
        return _exhausted(window) and any(
            window.get("type") == kind and (
                resets_at == reset if resets_at is None or reset is None
                else abs(resets_at - reset) <= _RESET_MATCH_SECONDS)
            for kind, reset in guard[1])

    return [_refilled(w) if was_reset(w) else w for w in windows]


def refill_exhausted_provider_windows(provider_id: str) -> int:
    """Mark windows at 100% used as refilled after a banked reset.

    They read 0% used with no reset time until the provider reports the new
    window. The row is dated now so an older reading cannot overwrite it, and
    for ``RESET_GUARD_SECONDS`` a newer reading that still carries one of these
    exhausted windows is stored with the refill instead. The refill is this
    worker's own reading (peer provenance is dropped). Returns how many
    windows were refilled.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT windows, raw, fetched_at FROM provider_usage_snapshots "
            "WHERE provider_id = %s FOR UPDATE",
            (provider_id,),
        )
        rows = rows_to_list(cursor.fetchall())
        if not rows:
            return 0
        windows = _parse_json_list(rows[0].get("windows"))
        reset = [(w.get("type"), _epoch_seconds(w.get("resets_at"))) for w in windows if _exhausted(w)]
        if not reset:
            return 0
        raw = {k: v for k, v in (_parse_json_dict(rows[0].get("raw")) or {}).items()
               if k not in {"source_worker", "observed_at"}}
        fetched_at = max(int(time.time() * 1000), (rows[0].get("fetched_at") or 0) + 1)
        cursor.execute(
            "UPDATE provider_usage_snapshots SET windows = %s, raw = %s, fetched_at = %s, "
            "updated_at = %s WHERE provider_id = %s",
            (json.dumps([_refilled(w) if _exhausted(w) else w for w in windows]), json.dumps(raw),
             fetched_at, datetime.now(timezone.utc).isoformat(), provider_id),
        )
        with _reset_guards_lock:
            _reset_guards[provider_id] = (time.monotonic() + RESET_GUARD_SECONDS, reset)
        return len(reset)


def get_provider_usage_raw(provider_id: str) -> dict[str, Any] | None:
    """The stored ``raw`` metadata for one snapshot (no credential fields)."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT raw FROM provider_usage_snapshots WHERE provider_id = %s", (provider_id,))
        rows = rows_to_list(cursor.fetchall())
    return _parse_json_dict(rows[0].get("raw")) if rows else None


def get_all_provider_usage_snapshots() -> List[Dict[str, Any]]:
    """List all persisted provider usage snapshots.

    ``windows`` is parsed to a list; ``credits``/``raw`` to a dict or None.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT p.provider_id, p.provider_type, p.plan_type, p.windows, p.credits, "
            "p.raw, p.fetched_at, s.revision AS credential_generation "
            "FROM provider_usage_snapshots p LEFT JOIN system_settings s ON s.key = CASE "
            "WHEN p.provider_type = 'fal' THEN 'fal_api_key' "
            "WHEN p.provider_type = 'openrouter_account' THEN 'openrouter_billing_key:' || SUBSTR(p.provider_id, 20) END"
        )
        rows = rows_to_list(cursor.fetchall())
    # Read encrypted credentials only to validate opaque generations; never
    # return them with snapshots. Replacing/removing a model key hides old credit.
    from app.core.openrouter_usage import SNAPSHOT_PREFIX, model_key_generation, supported
    from app.db.model_providers import get_all_model_providers

    parents = {p["id"]: p for p in get_all_model_providers(include_token=True)} if any(
        r["provider_type"] == "openrouter_account" for r in rows
    ) else {}
    valid_rows = []
    for row in rows:
        row["windows"] = _parse_json_list(row.get("windows"))
        row["credits"] = _parse_json_dict(row.get("credits"))
        row["raw"] = _parse_json_dict(row.get("raw"))
        generation = row.pop("credential_generation", None)
        if row["provider_type"] == "fal" and generation is None:
            # No stored key: valid only for the current environment key.
            from app.core.provider_usage import fal_env_key_generation

            generation = fal_env_key_generation()
        observed = (row["raw"] or {}).get("credential_generation")
        if row["provider_type"] == "openrouter_account" and isinstance(observed, str) and observed.startswith("model:"):
            parent = parents.get(row["provider_id"].removeprefix(SNAPSHOT_PREFIX))
            if generation or not parent or not supported(parent) or not parent.get("enabled", True):
                continue
            generation = model_key_generation(parent)
        if row["provider_type"] not in {"fal", "openrouter_account"} or (generation and
                (row["raw"] or {}).get("credential_generation") == generation):
            valid_rows.append(row)
    return valid_rows


def delete_provider_usage_snapshot(provider_id: str) -> bool:
    """Delete a provider's usage snapshot row."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM provider_usage_snapshots WHERE provider_id = %s",
            (provider_id,),
        )
        return cursor.rowcount > 0
