"""What is shared, what stays on this worker, and how each record is shaped.

This module is the authority the design document defers to for the
shared-versus-local decision. Every synced collection is described once:
its table, key columns, the columns that travel, the columns whose values
are secrets encrypted at rest with the local data key, and the sharing mode.

Modes
    shared          last writer wins on (Lamport clock, device id)
    owner_ordered   only the owner device appends; mirrors are read-only

Collections that are not listed here never leave the worker.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from app.core.owner_compat import OWNER_COLLECTION

MODE_SHARED = "shared"
MODE_OWNER_ORDERED = "owner_ordered"

# Columns never compared when deciding whether a row changed locally. They
# still travel so a mirror can show them.
VOLATILE_COLUMNS = frozenset({"updated_at", "created_at", "last_used_at", "last_triggered_at",
                              "last_synced_at", "revision"})

OWNER_PLACEHOLDER = "@owner"


@dataclass(frozen=True)
class Collection:
    name: str
    table: str
    keys: Tuple[str, ...]
    fields: Tuple[str, ...]
    mode: str = MODE_SHARED
    schema_version: int = 1
    encrypted: Tuple[str, ...] = ()
    json_fields: Tuple[str, ...] = ()
    resource: Optional[str] = None
    priority: int = 100
    # Optional per-row filter deciding whether a row is shared at all.
    shared_row: Optional[Callable[[Mapping[str, Any]], bool]] = None
    # Columns that name another device's local path or are otherwise
    # device-specific; they are dropped on serialize and never overwritten.
    local_fields: Tuple[str, ...] = ()
    # Local columns the collection scan leaves in the database. A whole-table
    # pass reads every row to compare hashes, so a large column nothing in the
    # record uses is pure transfer. Must be a subset of ``local_fields``.
    scan_skip: Tuple[str, ...] = ()
    # Values for NOT NULL local columns a mirror has to fill on insert.
    mirror_defaults: Mapping[str, Any] = field(default_factory=dict)
    # Optional hooks so a collection can adapt identity-bearing values.
    serialize_hook: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None
    materialize_hook: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None
    # Map schema-defined secret leaves, returning their containing columns.
    # Those columns are redacted as secrets, but not encrypted as outer blobs.
    map_secrets: Optional[Callable[[Dict[str, Any], Callable[[str], str]], Tuple[str, ...]]] = None
    # Optional fields added after the collection shipped. While one is None it
    # is left out of the content hash (and the serialize hook leaves it out of
    # the record), so rows that never use it keep the hash an older build
    # stored and an upgrade does not re-sign every row. Older builds ignore
    # record keys outside their ``fields``; the materialize hook decides what
    # a record without the field means.
    late_fields: Tuple[str, ...] = ()
    notes: str = ""

    def record_id(self, row: Mapping[str, Any]) -> str:
        return "|".join(str(row[k]) for k in self.keys)

    def key_values(self, record_id: str) -> Tuple[str, ...]:
        parts = record_id.split("|", len(self.keys) - 1)
        if len(parts) != len(self.keys):
            raise ValueError("Record id does not match collection keys")
        return tuple(parts)

    @property
    def hash_fields(self) -> Tuple[str, ...]:
        return tuple(f for f in self.fields if f not in VOLATILE_COLUMNS)


# ---------------------------------------------------------------------------
# system_settings key policy
# ---------------------------------------------------------------------------

# Exact keys that used to sync. Their signed history cannot be edited in-place;
# a peer behind those entries must catch up with a snapshot instead.
RETIRED_SHARED_SETTING_KEYS = ("behavioral_review_budget_v1",)

_LOCAL_SETTING_PATTERNS = [
    re.compile(p) for p in (
        r"^workspace_path(:|$)",
        r"^cluster_",
        r"^mobile_",
        r"^credential_key_state",
        # Vault sign-ins a worker saved before they synced. Startup moves them
        # to vault_entry:*, which is shared; a row left here stays local.
        r"^chat_connection:",
        r"^plugin_oauth:",
        r"^claude_cli_relogin_notice(:|$)",
        r"^claude_auth_mode(:|$)",
        # Saved Claude subscription sign-ins: each worker keeps its own CLI login.
        r"^claude_cli_logins(:|$)",
        # keep_installed and startup_check_at are no longer written; rows an
        # older version left behind stay on their worker all the same.
        r"^claude_cli_(keep_installed|installed_by_app|startup_check_at|update_check)(:|$)",
        r"^antigravity_cli_(startup_check_at|update_check)(:|$)",
        # The Claude "Cloud provider or gateway" method and its secrets belong
        # to this worker. The legacy per-worker auth-mode setting above is
        # local too; the explicit claude_auth_selection follows the owner.
        r"^claude_cloud_(config|secrets)$",
        r"^encryption_salt$",
        r"^fcm_service_account$",  # Retired publisher key; reject older peers too.
        r"^owner_preference_identity$",
        r"^owner_auth_",
        r"^schema_migrations_fingerprint$",
        r"^migration:",
        r"^installation_configured$",
        r"^network_",
        r"^sync_",
        r"^instance_",
        r"^device_",
        r"^port$|^host$|^advertise_url",
        r"^tunnel_",
        r"^openai_billing_",
        r"^openrouter_billing_key:",
        r"^oauth_state",
    )
]


def is_shared_setting_key(key: str) -> bool:
    """Shared unless it names something bound to this worker or its host."""
    if not isinstance(key, str) or not key or key in RETIRED_SHARED_SETTING_KEYS:
        return False
    if ":" in key and key.rsplit(":", 1)[1] and _looks_like_instance_suffix(key):
        return False
    return not any(p.search(key) for p in _LOCAL_SETTING_PATTERNS)


def _looks_like_instance_suffix(key: str) -> bool:
    prefix = key.split(":", 1)[0]
    return prefix in {"workspace_path", "cluster_advertise_url",
                      "mobile_account_hub_secret", "mobile_managed_pending", "mobile_managed_credential"}


# ---------------------------------------------------------------------------
# Identity-bearing value hooks
# ---------------------------------------------------------------------------

def _owner_identity() -> str:
    from app.core import owner_auth
    return owner_auth.preference_identity()


def _serialize_preference(record: Dict[str, Any]) -> Dict[str, Any]:
    if record.get("user_type") == "admin" and record.get("user_id") == _owner_identity():
        record["user_id"] = OWNER_PLACEHOLDER
    return record


def _materialize_preference(record: Dict[str, Any]) -> Dict[str, Any]:
    if record.get("user_type") == "admin" and record.get("user_id") == OWNER_PLACEHOLDER:
        record["user_id"] = _owner_identity()
    return record


def _shared_setting_row(row: Mapping[str, Any]) -> bool:
    return is_shared_setting_key(str(row.get("key", "")))


def _map_secret_keys(config, names, transform):
    if not isinstance(config, dict):
        return config
    return {key: transform(value) if key in names and isinstance(value, str) and value else value
            for key, value in config.items()}


def _connector_secrets(record, transform):
    from app.core.connector_service import get_sensitive_fields
    if "config" not in record:
        return ()
    record["config"] = _map_secret_keys(record["config"], get_sensitive_fields(record.get("type")), transform)
    return ("config",)


def _automation_secrets(record, transform):
    columns = []
    if record.get("trigger_type") == "webhook" and "trigger_config" in record:
        record["trigger_config"] = _map_secret_keys(record.get("trigger_config"), ("secret",), transform)
        columns.append("trigger_config")
    triggers = record.get("triggers")
    # Older peers sent this TEXT column as JSON text rather than a wire array.
    if isinstance(triggers, str):
        triggers = json.loads(triggers)
    if isinstance(triggers, list):
        record["triggers"] = [
            {**trigger, "config": _map_secret_keys(trigger.get("config"), ("secret",), transform)}
            if isinstance(trigger, dict) and trigger.get("type") == "webhook" else trigger
            for trigger in triggers]
        columns.append("triggers")
    return tuple(columns)


def _setting_secrets(record, transform):
    # Other settings (especially worker-local OAuth state) are not JSON secrets.
    if record.get("key") not in ("connector_google_oauth", "connector_plaid_app",
                                 "google_workspace_grant") or not record.get("value"):
        return ()
    config = json.loads(record["value"])
    record["value"] = json.dumps(_map_secret_keys(config, ("client_secret", "refresh_token"), transform),
                               separators=(",", ":"), ensure_ascii=False)
    return ("value",)


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

COLLECTIONS: Dict[str, Collection] = {}


def _register(collection: Collection) -> Collection:
    unread = set(collection.scan_skip) - set(collection.local_fields)
    if unread or set(collection.scan_skip) & set(collection.fields):
        raise ValueError(f"{collection.name}: scan_skip may only name local columns")
    COLLECTIONS[collection.name] = collection
    return collection


_register(Collection(
    name="membership", table="network_membership_records", keys=("id",),
    fields=("id", "record", "created_at"), json_fields=("record",), priority=0,
    notes="Certificates, revocations and key rotations. Applied through membership.apply_record."))

_register(Collection(
    name="presence", table="network_presence", keys=("device_id",),
    fields=("device_id", "endpoints", "capabilities", "version", "source_revision", "platform", "incarnation", "instance_id",
            "updated_at"),
    json_fields=("endpoints", "capabilities"), priority=1,
    notes="Each device publishes its own reachability, capabilities and install id; last writer wins per device."))

_register(Collection(
    name="member_names", table="network_member_names", keys=("device_id",),
    fields=("device_id", "name", "updated_at"), resource="network", priority=2,
    notes="Display names editable from any worker; last writer wins without changing membership certificates."))

_register(Collection(
    name="user_preferences", table="user_preferences", keys=("user_type", "user_id", "key"),
    fields=("user_type", "user_id", "key", "value", "updated_at"), json_fields=("value",),
    resource="preferences", priority=10,
    serialize_hook=_serialize_preference, materialize_hook=_materialize_preference,
    notes="UI state and preferences. The admin identity is normalized to the network owner."))

_register(Collection(
    name="system_settings", table="system_settings", keys=("key",),
    fields=("key", "value", "updated_at"), encrypted=("value",), resource="settings", priority=10,
    shared_row=_shared_setting_row, map_secrets=_setting_secrets,
    notes="Only keys is_shared_setting_key() accepts. Values that are enc: ciphertext travel decrypted."))

# avatar_color is a retired column (the avatar feature was removed) that this
# build never reads or writes. It still travels unchanged: dropping it would
# change every agent's content hash (a fleet-wide republish at fresh clocks on
# upgrade) and the shape of the records that retired-starter fingerprints match.
_register(Collection(
    name="agents", table="agents", keys=("id",),
    fields=("id", "name", "description", "is_builtin", "config", "mcp_tools", "avatar_color",
            "created_at", "updated_at"),
    json_fields=("config", "mcp_tools"), resource="agents", priority=20,
    notes="Profiles and their MCP definitions."))

_register(Collection(
    name=OWNER_COLLECTION, table="assistant_account", keys=("id",),
    fields=("id", "agent_id", "enabled", "paused", "sources", "introduction", "home_session_id",
            "home_device_id", "home_created_at", "assistant_name", "avatar_id", "created_at", "updated_at"),
    json_fields=("sources", "introduction"), resource=OWNER_COLLECTION, priority=21,
    notes="Owner introduction/account compatibility. Historical name, avatar, home and source "
          "fields stay for old peers only; they never create a home or research runner."))

_register(Collection(
    name="model_providers", table="model_providers", keys=("id",),
    fields=("id", "name", "provider_type", "base_url", "api_dialect", "auth_token", "models_json",
            "default_model", "small_fast_model", "extra_env_json", "context_window", "max_output_tokens",
            "enabled", "auth_mode", "codex_access_token", "codex_refresh_token", "codex_account_id",
            "codex_id_token_expires_at", "codex_last_refresh", "needs_reauth", "created_at", "updated_at",
            "balance_key"),
    encrypted=("auth_token", "codex_access_token", "codex_refresh_token", "balance_key"),
    local_fields=("codex_refresh_lease_owner", "codex_refresh_lease_expires_at",
                  "balance_instance_id", "balance_snapshot"),
    resource="settings", priority=30,
    notes="API keys travel encrypted under the network key. Subscription bundles merge by codex_last_refresh; "
          "other fields use row LWW. Slotted enabled flags project the shared model_provider_slot:* selection. "
          "Billing keys sync; install trust markers, snapshots and refresh leases stay local."))

_register(Collection(
    name="api_users", table="api_users", keys=("id",),
    fields=("id", "name", "username", "password_hash", "api_key_hash", "project_id", "profile_id",
            "is_active", "web_login_allowed", "description", "model", "effort", "created_at", "updated_at",
            "removed_at"),
    resource="api_users", priority=40, late_fields=("removed_at",),
    local_fields=("last_used_at",),
    notes="A deleted key keeps its row, switched off, with removed_at set. No record without removed_at "
          "(an older peer's, or an edit made before the deletion arrived) undoes that."))

_register(Collection(
    name="api_user_credentials", table="api_user_credentials", keys=("id",),
    fields=("id", "api_user_id", "credential_type", "encrypted_value", "created_at", "updated_at"),
    encrypted=("encrypted_value",), resource="api_users", priority=41))

_register(Collection(
    name="api_user_profiles", table="api_user_profiles", keys=("api_user_id", "profile_id"),
    fields=("api_user_id", "profile_id", "created_at"), resource="api_users", priority=42))

_register(Collection(
    name="credential_policies", table="credential_policies", keys=("id",),
    fields=("id", "policy", "description", "updated_at"), resource="api_users", priority=43))

_register(Collection(
    name="user_credential_policies", table="user_credential_policies", keys=("id",),
    fields=("id", "api_user_id", "credential_type", "policy", "created_at", "updated_at"),
    resource="api_users", priority=44))

_register(Collection(
    name="templates", table="templates", keys=("id",),
    fields=("id", "name", "description", "prompt", "profile_id", "icon", "category", "is_builtin",
            "created_at", "updated_at"),
    resource="templates", priority=50))

_register(Collection(
    name="tags", table="tags", keys=("id",),
    fields=("id", "name", "color", "created_at", "updated_at"), resource="tags", priority=50))

_register(Collection(
    name="permission_rules", table="permission_rules", keys=("id",),
    fields=("id", "profile_id", "tool_name", "tool_pattern", "decision", "created_at"),
    resource="settings", priority=51))

_register(Collection(
    name="project_hooks", table="project_hooks", keys=("id",),
    fields=("id", "project_id", "name", "event", "hook_type", "command", "timeout", "url", "secret",
            "enabled", "tool_matcher", "created_at", "updated_at"),
    local_fields=("last_triggered_at", "failure_count"), resource="hooks", priority=52))

_register(Collection(
    name="projects_v2", table="projects_v2", keys=("id",),
    fields=("id", "origin", "name", "settings", "created_at", "updated_at"), json_fields=("settings",),
    resource="projects", priority=60,
    notes="Network project identity. Local paths live in checkouts, which never sync."))

_register(Collection(
    name="notes", table="notes", keys=("id",),
    fields=("id", "title", "content", "tags", "is_pinned", "api_user_id", "created_at", "updated_at"),
    json_fields=("tags",), local_fields=("file_path",), resource="notes", priority=70,
    notes="api_user_id travels (like sessions/connectors): a key's note stays that key's on every device."))

_register(Collection(
    name="note_attachments", table="note_attachments", keys=("id",),
    fields=("id", "note_id", "filename", "content_type", "size_bytes", "blob_hash", "created_at"),
    local_fields=("file_path", "data"), mirror_defaults={"file_path": ""}, resource="notes", priority=71,
    notes="Bytes are content-addressed blobs fetched on demand."))

_register(Collection(
    name="automations", table="automations", keys=("id",),
    fields=("id", "name", "description", "trigger_type", "trigger_config", "prompt", "profile_id",
            "project_id", "output_config", "max_turns", "timeout_seconds", "max_cost_per_run",
            "max_cost_per_day", "max_cost_total", "max_runs_per_day", "is_enabled", "requires_approval",
            "action_steps", "triggers", "owner_device_id", "model", "provider_id", "permission_mode",
            "created_at", "updated_at"),
    json_fields=("trigger_config", "output_config", "triggers"), encrypted=("triggers", "trigger_config"),
    map_secrets=_automation_secrets,
    local_fields=("status", "last_run_at", "last_error", "run_count", "failure_count", "total_cost_used"),
    resource="automations", priority=80,
    notes="Definition only. Runs, fires and approvals stay on the owner device."))

_register(Collection(
    name="connectors", table="connectors", keys=("id",),
    fields=("id", "type", "name", "api_user_id", "config", "events", "is_active", "owner_device_id",
            "created_at", "updated_at"),
    json_fields=("config", "events"), encrypted=("config",), map_secrets=_connector_secrets,
    local_fields=("status", "status_message", "last_connected_at", "last_error", "last_event_at",
                  "failure_count", "runner_id"),
    resource="connectors", priority=80,
    notes="Definition only. Connector sessions stay on the owner device."))

_register(Collection(
    name="plugins_desired", table="network_plugins_desired", keys=("id",),
    fields=("id", "version", "enabled", "config", "updated_at"), json_fields=("config",),
    resource="plugins", priority=85,
    notes="Desired plugin state; each worker installs it."))

_register(Collection(
    name="memory", table="network_memory_records", keys=("id",),
    fields=("id", "kind", "scope", "content", "content_hash", "deleted", "updated_at"),
    resource="memory", priority=86,
    notes="Fact snapshots (memory-v2:), code-mode skills (skill:<name>, <data_dir>/fluid/skills/*.py), "
          "prose skill folders (prose-skill:<name>, ~/.fluid/skills/<name>/SKILL.md) and each worker's "
          "reflection proposals (memory-proposal:, never applied as facts). The journal stays local."))

_register(Collection(
    name="working_record", table="owner_working_items", keys=("id",),
    fields=("id", "owner_key", "kind", "content", "source_session_id",
            "source_turn_id", "created_at", "updated_at", "report_frame"), json_fields=("report_frame",),
    resource="working_record", priority=87,
    shared_row=lambda row: row.get("owner_key") == OWNER_PLACEHOLDER,
    notes="Owner working items and reports. Acknowledgements replicate separately from editable content."))

_register(Collection(
    name="working_record_acknowledgements", table="owner_working_acknowledgements", keys=("item_id",),
    fields=("item_id", "owner_key", "acknowledged_at"),
    resource="working_record", priority=88,
    shared_row=lambda row: row.get("owner_key") == OWNER_PLACEHOLDER,
    notes="Monotonic owner acknowledgements: receipt existence resolves an item, including a later richer report."))


def _serialize_session_active(record: Dict[str, Any]) -> Dict[str, Any]:
    # PostgreSQL returns bool; the SQLite test/import adapter returns 0/1.
    # Keep signed membership canonical without coercing malformed values.
    value = record.get("is_active")
    if isinstance(value, int) and value in (0, 1):
        record["is_active"] = bool(value)
    if record.get("is_active") is True or record.get("snoozed_until") is None:
        # Active is never snoozed. An unsnoozed record omits the late field,
        # exactly as an older build signs it.
        record.pop("snoozed_until", None)
    return record


def _materialize_session_active(record: Dict[str, Any]) -> Dict[str, Any]:
    # ``snoozed_until`` was added after ``is_active``. A peer on an older build
    # signs records without it, and every such write is a plain settle or
    # activate, which ends any snooze. Materialize skips fields a record does
    # not carry, so make the absence an explicit clear rather than keeping a
    # stale local snooze. Older peers ignore the field they do not know.
    record = dict(record)
    if record.get("is_active") is not False:
        record["snoozed_until"] = None
    else:
        record.setdefault("snoozed_until", None)
    return record


_register(Collection(
    name="session_active", table="network_session_active", keys=("session_id",),
    fields=("session_id", "is_active", "updated_at", "snoozed_until"), resource="sessions", priority=89,
    serialize_hook=_serialize_session_active,
    materialize_hook=_materialize_session_active,
    late_fields=("snoozed_until",),
    notes="Active/Settled/Snoozed membership editable on any worker, including while the execution owner is "
          "offline. Last writer wins; projected onto the session catalog without changing execution ownership. "
          "snoozed_until (ISO-8601 UTC, settled rows only) is optional: an older peer's record omits it, "
          "which clears the snooze."))

def _materialize_session_questions(record: Dict[str, Any]) -> Dict[str, Any]:
    # An older owner's full catalog row cannot retain a newer peer's stale mark.
    # The same holds for ``speed``: an owner that only knows ``fast`` runs the
    # chat on Fast, so its row clears a tier it never published. A row that
    # names a tier is stored as an agreeing pair (model_speed.stored_pair);
    # an owner of this build already publishes one, so its hash is unchanged.
    record = {"last_assistant_question_seq": None, "last_assistant_question_epoch": None, "speed": None,
              "work_baseline_ms": None, **record}
    # Nor may it keep a ``work_baseline_ms``: such an owner moves ``work_ms`` on
    # without it, and the chat's timer would count from an old message.
    # The Google fence's fact is never cleared: a record without it (an older
    # owner, or one that never held Google's tools) leaves a stored one alone.
    if record.get("google_data_at") is None:
        record.pop("google_data_at", None)
    if record.get("speed") is not None:
        from app.core.model_speed import stored_pair

        record.update(stored_pair(prior=record))
    return record


_register(Collection(
    name="sessions", table="sessions", keys=("id",),
    fields=("id", "project_id", "profile_id", "api_user_id", "title", "status", "is_active",
            "total_cost_usd", "total_tokens_in", "total_tokens_out", "total_cache_read_tokens",
            "total_cache_creation_tokens", "turn_count", "total_model_calls", "created_at", "updated_at",
            "parent_session_id", "fork_point_message_index", "owner_device_id", "launched_model",
            "first_model", "project_v2_id", "branch", "placement", "provider_id", "model", "effort",
            "permission_mode", "permission_ceiling", "context_window", "workspace_project_ids", "fast",
            "mode", "hidden", "is_worker", "pr_number", "pr_url", "pr_state", "pull_requests", "work_ms",
            "work_started_at", "last_user_message_at", "last_user_message_seq", "last_user_message_epoch",
            "last_assistant_question_seq", "last_assistant_question_epoch", "away_mode", "provenance_owner", "fast_pinned",
            "push_attention_state", "speed", "google_data_at", "work_baseline_ms",
            "owner_permission_mode", "owner_away_mode", "owner_worker", "worker_launch"),
    json_fields=("placement", "workspace_project_ids", "pull_requests", "push_attention_state", "worker_launch"),
    mode=MODE_OWNER_ORDERED, resource="sessions", priority=90,
    materialize_hook=_materialize_session_questions,
    # ``speed`` (Standard/Fast/Ultrafast) refines ``fast``; older builds read
    # only ``fast``, which is on for Ultrafast too, so they run it on Fast.
    # ``google_data_at`` (the Google fence's fact) travels so that a copy made
    # from a mirror ("Fork here") is fenced too.
    late_fields=("speed", "google_data_at", "work_baseline_ms", "owner_permission_mode", "owner_away_mode",
                 "owner_worker", "worker_launch"),
    local_fields=("instance_id", "sdk_session_id", "worktree_id", "worktree_branch", "worktree_path",
                  "cloud_branch", "working_set_ref", "context_usage_json", "v2_stream",
                  "workspace_facts"),
    scan_skip=("context_usage_json", "workspace_facts"),
    notes="Session catalog. Owner-ordered: only the owner device publishes. speed (standard|fast|ultrafast) "
          "is optional and refines fast; an older owner's row omits it, which clears it. google_data_at "
          "(set once the chat has held Google's tools) is optional and never cleared by a record without it. "
          "work_baseline_ms (the chat timer's start) is optional; an older owner's row omits it, which clears it. "
          "owner_permission_mode and owner_away_mode (the owner's own settings in an API key's chat) are "
          "optional; a row without them leaves them as they are here, and the owner also keeps an older "
          "owner's permission_mode where it is stricter. owner_worker (a worker the owner started in an API "
          "key's chat) and worker_launch (what one of the key's was started with) are optional too, and set "
          "only when the worker is created."))

def _serialize_session_runtime(record: Dict[str, Any]) -> Dict[str, Any]:
    # Without a wake the record is exactly what an older build signs.
    if record.get("next_wake_at") is None:
        record.pop("next_wake_at", None)
    return record


def _materialize_session_runtime(record: Dict[str, Any]) -> Dict[str, Any]:
    # Materialize skips fields a record does not carry, so an absent wake time
    # is an explicit clear: the wake fired, was cancelled, or its owner is older.
    return {"next_wake_at": None, **record}


_register(Collection(
    name="session_runtime", table="network_session_runtime", keys=("session_id",),
    fields=("session_id", "owner_device_id", "state", "updated_at", "next_wake_at"),
    mode=MODE_OWNER_ORDERED, resource="sessions", priority=92,
    serialize_hook=_serialize_session_runtime,
    materialize_hook=_materialize_session_runtime,
    late_fields=("next_wake_at",),
    notes="Read-only owner runtime summary; never materialized into execution tables. next_wake_at (ISO-8601 UTC) "
          "is optional: set while a parked chat waits only on a scheduled wake-up; a record without it clears it."))

_register(Collection(
    name="session_tags", table="session_tags", keys=("session_id", "tag_id"),
    fields=("session_id", "tag_id", "created_at"), mode=MODE_OWNER_ORDERED, resource="sessions", priority=91))

_register(Collection(
    name="session_events", table="session_events", keys=("session_id", "seq"),
    fields=("id", "session_id", "seq", "run_id", "turn_id", "event_type", "payload", "command_id", "created_at"),
    json_fields=("payload",), mode=MODE_OWNER_ORDERED, resource="sessions", priority=95,
    notes="Transcript mirror. Hydrated on demand; mirrors are read-only."))

_register(Collection(
    name="pending_interactions", table="pending_interactions", keys=("id",),
    fields=("id", "session_id", "run_id", "kind", "payload", "state", "answer", "answered_by_device",
            "created_at", "expires_at", "answered_at"),
    json_fields=("payload", "answer"), mode=MODE_OWNER_ORDERED, resource="sessions", priority=96,
    notes="Read view of the owner's prompts. Answers travel to the owner through the runner API."))

_register(Collection(
    name="artifacts", table="artifacts", keys=("hash",),
    fields=("hash", "size", "mime", "filename", "created_by_session", "owner_device_id", "created_at"),
    local_fields=("runner_id",), resource="artifacts", priority=96,
    notes="Content-addressed; bytes fetched from any holder."))


def _materialize_usage_snapshot(record: Dict[str, Any]) -> Dict[str, Any]:
    """A row from a publisher on an older build carries no ``account_key``.

    Its absence means "no key", so it clears a key the row held before (a
    device that went back to an older build) instead of leaving it in place.
    """
    if "account_key" in record:
        return record
    return {**record, "account_key": None}


_register(Collection(
    name="usage_snapshots", table="usage_snapshots", keys=("instance_id",),
    fields=("instance_id", "windows", "available", "generation", "fetched_at", "account_key",
            "updated_at"),
    json_fields=("windows",), priority=97, materialize_hook=_materialize_usage_snapshot,
    notes="Each device's Claude subscription windows, as its own CLI reported them. Only that device "
          "writes its row, so a peer can show the usage of the device that owns a session. "
          "account_key is an opaque hash of the Claude account (never an email, org id or token) "
          "so devices on one account share the freshest reading."))

#: Collections a peer transfer may lack: a publisher on an older build does
#: not serve them, and they refill from the next local report.
SNAPSHOT_OPTIONAL_COLLECTIONS = frozenset({"usage_snapshots"})


#: Collections this build no longer syncs but peers on older builds may still
#: publish. Their ops are consumed without being stored or forwarded, their
#: snapshot pages are skipped, and a publisher still serves an empty page for
#: each so a joiner on an older build (which expects every collection it
#: knows) completes its copy. ``claude_accounts`` held the retired in-app
#: Claude sign-in's credentials; ``session_task_chips`` the retired suggested
#: tasks (its table stays, unread, so a rollback keeps working).
RETIRED_COLLECTIONS = frozenset({"claude_accounts", "session_task_chips"})


def collection(name: str) -> Collection:
    try:
        return COLLECTIONS[name]
    except KeyError:
        raise KeyError("Unknown collection: " + name) from None


def ordered_collections() -> List[Collection]:
    return sorted(COLLECTIONS.values(), key=lambda c: (c.priority, c.name))


def collections_for_resource(resource: str) -> List[Collection]:
    return [c for c in COLLECTIONS.values() if c.resource == resource]


# Collections whose scanner is only meaningful once the owner-ordered
# machinery (milestone 4) runs: they are published by explicit calls.
SCANNED_COLLECTIONS: Tuple[str, ...] = tuple(
    c.name for c in ordered_collections()
    if c.mode == MODE_SHARED and c.name not in ("membership", "plugins_desired", "memory"))

# These collections share one publisher: a session wake must reconcile its
# catalog, runtime, children and transcript together.
CATALOG_COLLECTIONS: tuple[str, ...] = tuple(
    c.name for c in ordered_collections()
    if c.mode == MODE_OWNER_ORDERED and c.resource == "sessions")


def settings_policy_table() -> List[Dict[str, Any]]:
    """Human-readable dump of the settings policy for the docs and the API."""
    return (
        [{"pattern": f"^{re.escape(key)}$", "sharing": "local"} for key in RETIRED_SHARED_SETTING_KEYS]
        + [{"pattern": p.pattern, "sharing": "local"} for p in _LOCAL_SETTING_PATTERNS]
        + [{"pattern": "(everything else)", "sharing": "shared"}]
    )


def inventory() -> List[Dict[str, Any]]:
    return [{
        "collection": c.name, "table": c.table, "mode": c.mode, "keys": list(c.keys),
        "fields": list(c.fields), "encrypted": list(c.encrypted), "local_fields": list(c.local_fields),
        "schema_version": c.schema_version, "notes": c.notes,
    } for c in ordered_collections()]
